import argparse
import json
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from dt_shell import dtslogger

from utils.duckietown_viewer_options import ViewerOptions, add_viewer_options
from utils.host_runner import (
    HOST_RUNNER_ACTIVE_ENV,
    HostRunnerError,
    delegate_command_to_host,
    host_runner_delegated_cwd,
    should_delegate_to_host,
)

from ._runtime import _SIMULATION_JOBS, run_native
from .smoke._probe import SUPPORTED_DEVICES


def add_verbose(parser: argparse.ArgumentParser, *, viewer_available: bool = False) -> None:
    help_text = (
        "Show ML runtime details and Viewer diagnostics with --viewer."
        if viewer_available else "Show ML runtime details."
    )
    parser.add_argument("-vv", "--verbose", action="store_true", help=help_text)


def _algorithm_identifier(value: str) -> str:
    if re.fullmatch(r"[a-z][a-z0-9_]*", value) is None:
        raise argparse.ArgumentTypeError(
            "expected an algorithm name with lowercase letters, digits or underscores"
        )
    return value


def _simulation_args(parsed: argparse.Namespace) -> list[str]:
    argv = ["--run", parsed.run]
    for flag, value in (
        ("--steps", parsed.steps), ("--seed", parsed.seed),
        ("--observation-delay-steps", parsed.observation_delay_steps),
    ):
        if value is not None:
            argv.extend([flag, str(value)])
    for port in parsed.port or ():
        argv.extend(["--port", str(port)])
    for pose in parsed.reset_pose or ():
        argv.extend(["--reset-pose", *pose])
    if parsed.lane_starts:
        argv.append("--lane-starts")
    for flag in (
        "exposure_ev_range", "observation_delay_range",
        "sun_azimuth_deg_range", "sun_elevation_deg_range",
    ):
        bounds = getattr(parsed, flag)
        if bounds is not None:
            argv.extend([f"--{flag.replace('_', '-')}", *map(str, bounds)])
    if parsed.frame_delivery is not None:
        argv.extend(["--frame-delivery", *parsed.frame_delivery])
    for profile in parsed.camera_effects or ():
        argv.extend(["--camera-effects", str(profile.absolute())])
    for profile in parsed.vehicle_dynamics or ():
        argv.extend(["--vehicle-dynamics", *map(str, profile)])
    for profile in parsed.vehicle_dynamics_profile or ():
        argv.extend(["--vehicle-dynamics-profile", str(profile.absolute())])
    if parsed.domain_randomization_record is not None:
        argv.extend(["--domain-randomization-record", str(parsed.domain_randomization_record.absolute())])
    for wheel_action in getattr(parsed, "wheel_action", None) or ():
        argv.extend(["--wheel-action", *wheel_action])
    for flag in ("forward_only", "wheel_calibration"):
        values = getattr(parsed, flag, None)
        if values is not None:
            argv.extend([f"--{flag.replace('_', '-')}", *values])
    if getattr(parsed, "expert", None) is not None:
        argv.extend(["--expert", parsed.expert])
    if getattr(parsed, "realtime", None) is not None:
        argv.extend(["--realtime", parsed.realtime])
        if getattr(parsed, "record", None) is not None:
            argv.extend(["--record", str(Path(parsed.record).absolute())])
    return argv


def _benchmark_args(parser: argparse.ArgumentParser, parsed: argparse.Namespace) -> list[str]:
    mode = parsed.compare or parsed.multi_seed or parsed.duckiematrix
    if mode and parsed.algorithm is not None:
        parser.error("--compare, --multi-seed and --duckiematrix run all learners.")
    if parsed.compare and parsed.device == "cpu":
        parser.error("--compare requires --device cuda, mps, or xpu.")
    if (parsed.multi_seed or parsed.duckiematrix) and parsed.device != "cpu":
        parser.error("--multi-seed and --duckiematrix run on CPU.")
    if parsed.output == "":
        parser.error("--output needs a path or '-'.")
    if parsed.port is not None:
        if not parsed.duckiematrix:
            parser.error("Benchmark --port requires --duckiematrix.")
        if not 1 <= parsed.port <= 65535:
            parser.error("--port must be between 1 and 65535.")
    if parsed.compare:
        return ["--compare"]
    if parsed.multi_seed:
        return ["--multi-seed"]
    if parsed.duckiematrix:
        return ["--duckiematrix"] if parsed.port is None else ["--duckiematrix", "--port", str(parsed.port)]
    return []


class _BenchmarkOutput:
    """Separate the snapshot from the host runner's combined output."""

    def __init__(self) -> None:
        self.pending = ""
        self.snapshot: dict | None = None
        self.duplicate = False

    def _line(self, line: str) -> None:
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                value = None
            if (
                isinstance(value, dict)
                and value.get("schema_version") in (1, 2)
                and ("results" in value or "pairs" in value)
            ):
                self.duplicate = self.snapshot is not None
                self.snapshot = value
                return
        sys.stderr.write(line)
        sys.stderr.flush()

    def write(self, text: str) -> None:
        self.pending += text
        while "\n" in self.pending:
            line, newline, self.pending = self.pending.partition("\n")
            self._line(line + newline)

    def save(self, output: str, status: int) -> None:
        if self.pending:
            self._line(self.pending)
        if self.duplicate or (self.snapshot is None and status == 0):
            raise HostRunnerError("Expected one complete ML benchmark snapshot from the host runner.")
        if self.snapshot is None:
            return  # The failing workload already reported its error.
        if output == "-":
            print(json.dumps(self.snapshot, allow_nan=False))
        else:
            path = Path(output)
            payload = json.dumps(self.snapshot, indent=2, allow_nan=False)
            path.write_text(payload + "\n", encoding="utf-8")
            dtslogger.info(f"Benchmark results saved to {path}.")


def _delegate_workflow(
    job: str, parsed: argparse.Namespace, workload_args: list[str],
    *, output: str | None,
) -> int:
    argv = [parsed.algorithm] if parsed.algorithm is not None else []
    argv.extend([*workload_args, "--device", parsed.device])
    if parsed.verbose:
        argv.append("--verbose")
    cwd = host_runner_delegated_cwd()
    dtslogger.info(f"Running dts ml {job} on the host with device {parsed.device}...")
    if output is None:
        return delegate_command_to_host(["ml", job], argv, cwd=cwd, emit_client_context=parsed.verbose)
    # A delegated workload may send JSON, never a caller-supplied host path.
    argv.extend(["--output", "-"])
    result = _BenchmarkOutput()
    status = delegate_command_to_host(["ml", job], argv, cwd=cwd, write_output=result.write)
    result.save(output, status)
    return status


def _run_workload(
    job: str, parsed: argparse.Namespace, workload_args: list[str],
    *, output: str | None, viewer_output: bool = False,
) -> int:
    simulation = job in _SIMULATION_JOBS or "--duckiematrix" in workload_args
    if (
        not simulation
        and parsed.device != "cpu"
        and os.environ.get(HOST_RUNNER_ACTIVE_ENV) != "1"
        and should_delegate_to_host()
    ):
        return _delegate_workflow(job, parsed, workload_args, output=output)
    if output is not None:
        target = "-" if output == "-" else str(Path(output).absolute())
        workload_args = [*workload_args, "--output", target]
    options = {"stdout": sys.stderr} if viewer_output else {}
    return run_native(
        job, parsed.device, algorithm=parsed.algorithm,
        workload_args=workload_args, verbose=parsed.verbose, **options,
    )


def _capture_args(parsed: argparse.Namespace) -> list[str]:
    args = []
    if parsed.viewer_rate is not None:
        args.extend(["--inspector-rate", str(parsed.viewer_rate)])
    if parsed.viewer_history_mib is not None:
        args.extend(["--inspector-history-mib", str(parsed.viewer_history_mib)])
    if parsed.viewer_detail:
        args.append("--inspector-detail")
    return args


def _run_with_viewer(job: str, parsed: argparse.Namespace, workload_args: list[str], options: ViewerOptions) -> int:
    from ._viewer import _VIEW_ERRORS, show_artifact, show_live

    with TemporaryDirectory(prefix="duckietown-ml-view-") as directory:
        path = Path(directory)
        if job != "benchmark":
            with show_live(path, options) as live:
                if live:
                    workload_args = [*workload_args, "--inspector-dir", directory, *_capture_args(parsed)]
                return _run_workload(job, parsed, workload_args, output=None)
        report = path / "benchmark.json"
        status = _run_workload(job, parsed, workload_args, output=str(report), viewer_output=True)
        if not report.is_file():
            if status == 0:
                raise HostRunnerError("The benchmark did not produce a snapshot.")
            return status
        if parsed.output == "-":
            print(json.dumps(json.loads(report.read_text(encoding="utf-8")), allow_nan=False), flush=True)
        elif parsed.output is not None:
            target = Path(parsed.output)
            target.write_bytes(report.read_bytes())
            dtslogger.info(f"Benchmark results saved to {target}.")
        try:
            with redirect_stdout(sys.stderr):
                show_artifact(report, options)
        except KeyboardInterrupt:
            dtslogger.info("Closing the benchmark viewer.")
        except _VIEW_ERRORS as error:
            dtslogger.warning(f"Could not open the benchmark report: {error}")
        return status


def run_workflow(job: str, description: str, args: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog=f"dts ml {job}",
        description=description,
        epilog="Dependencies are installed automatically into an isolated environment on first use.",
        allow_abbrev=False,
    )
    if job != "smoke":
        parser.add_argument(
            "algorithm",
            type=_algorithm_identifier,
            nargs="?" if job in ("test", "benchmark") else None,
            metavar="ALGORITHM",
            help="ML algorithm (omit to select all for test or benchmark).",
        )
    else:
        parser.set_defaults(algorithm=None)
    parser.add_argument("--device", choices=SUPPORTED_DEVICES, default="cpu",
                        help="PyTorch device (default: cpu).")
    viewer_available = job == "benchmark" or job in _SIMULATION_JOBS
    add_verbose(parser, viewer_available=viewer_available)
    if viewer_available:
        parser.add_argument("--viewer", action="store_true", help="Open the Machine Learning Viewer.")
        add_viewer_options(parser, requires_viewer=True)
    if job == "benchmark":
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--compare", action="store_true",
            help="Compare CPU with the selected accelerator on one host.",
        )
        mode.add_argument(
            "--multi-seed", action="store_true",
            help="Repeat all Gymnasium recipes on CPU.",
        )
        mode.add_argument(
            "--duckiematrix", action="store_true",
            help="Benchmark the loop map with four environments.",
        )
        parser.add_argument("--port", type=int, help="Local Engine port for --duckiematrix (Gym mode).")
        parser.add_argument("--output", metavar="FILE", help="Save benchmark JSON to FILE, or '-' for stdout.")
    if job in _SIMULATION_JOBS:
        parser.add_argument("--viewer-rate", metavar="HZ", type=int, choices=range(1, 17),
                            help="Gym sample rate limit across all environments (1-16 Hz, default: 4). Requires --viewer.")
        parser.add_argument("--viewer-history-mib", type=int, choices=(0, 32, 128, 256, 512, 1024),
                            help="Rolling Gym sample budget in MiB (default: 128; 0 disables rewind). Requires --viewer.")
        parser.add_argument("--viewer-detail", action="store_true",
                            help="Capture larger activation and weight previews. Requires --viewer.")
        parser.add_argument("--run", required=True, help="Checkpoint name.")
        parser.add_argument("--port", type=int, action="append",
                            help="Local Engine port (repeatable in Gym).")
        parser.add_argument(
            "--steps", type=int,
            help=(
                "Minimum collected action transitions across all environments."
                if job == "train"
                else "Maximum Gym transitions per environment or Realtime decisions."
            ),
        )
        parser.add_argument("--seed", type=int)
        start = parser.add_mutually_exclusive_group()
        start.add_argument("--reset-pose", nargs=3, action="append",
                           metavar=("X", "Y", "YAW"),
                           help="Start in the Engine's frame (radians; repeat to sample).")
        start.add_argument("--lane-starts", action="store_true",
                           help="Sample authored lane starts on each Engine in Gym mode.")
        parser.add_argument("--observation-delay-steps", type=int, metavar="N",
                            help="Delay policy images by N Gym steps (default: 0).")
        parser.add_argument("--exposure-ev-range", type=float, nargs=2, metavar=("MIN", "MAX"),
                            help="Sample an RGB exposure offset in stops per Gym episode.")
        parser.add_argument("--observation-delay-range", type=int, nargs=2, metavar=("MIN", "MAX"),
                            help="Sample an inclusive image delay in steps per Gym episode.")
        for axis in ("azimuth", "elevation"):
            parser.add_argument(f"--sun-{axis}-deg-range", type=float, nargs=2,
                                metavar=("MIN", "MAX"),
                                help=f"Sample sun {axis} in degrees per Gym episode.")
        parser.add_argument("--frame-delivery", nargs=4,
                            metavar=("PERIOD", "JITTER", "DROP_PROBABILITY", "MAX_DROPS"),
                            help="Thin and delay policy images in Gym steps.")
        parser.add_argument("--camera-effects", action="append", type=Path,
                            metavar="JSON", help="Sample a policy-image effects profile (repeatable).")
        parser.add_argument("--vehicle-dynamics", action="append", nargs=4, type=float,
                            metavar=("LEFT", "RIGHT", "TRIM", "DELAY_S"),
                            help="Sample a measured motor profile per Gym episode (repeatable).")
        parser.add_argument("--vehicle-dynamics-profile", action="append", type=Path,
                            metavar="JSON", help="Sample a measured motor profile file.")
        parser.add_argument("--domain-randomization-record", type=Path, metavar="NEW_FILE",
                            help="Save realized Gym episode settings and poses as JSON Lines.")
        parser.add_argument("--wheel-calibration", nargs=3, metavar=("TRACK_M", "LEFT_MPS", "RIGHT_MPS"),
                            help="Track width and wheel speeds at unit command.")
        parser.add_argument("--realtime", metavar="ENTITY",
                            help="Select a Duckiebot on one local Realtime Engine.")
    if job == "execute":
        parser.add_argument("--record", metavar="FILE",
                            help="Save a Realtime camera and policy request archive.")
    if job == "train":
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--wheel-action", nargs=2, action="append", metavar=("LEFT", "RIGHT"),
                             help="Normalized wheel pair for a discrete-only learner (repeatable).")
        actions.add_argument("--forward-only", nargs=2, metavar=("MAX_MPS", "MAX_RADPS"),
                             help="Forward/yaw limits; requires --wheel-calibration.")
        parser.add_argument("--expert", choices=("lane",),
                            help="Opt in to the simulator lane expert for imitation training.")
    parsed = parser.parse_args(args)
    use_viewer = getattr(parsed, "viewer", False)
    viewer_options = (
        ViewerOptions.from_parsed(parser, parsed, requires_viewer=True) if viewer_available else None
    )
    delay = getattr(parsed, "observation_delay_steps", None)
    if delay is not None and delay < 0:
        parser.error("--observation-delay-steps must be nonnegative.")
    profile = False
    if job in _SIMULATION_JOBS:
        if not use_viewer and _capture_args(parsed):
            parser.error("Gym capture options require --viewer.")
        sample_delay = parsed.observation_delay_range is not None
        sample_sun = parsed.sun_azimuth_deg_range is not None
        if sample_sun != (parsed.sun_elevation_deg_range is not None):
            parser.error("Specify both sun angle ranges together.")
        profile = (
            sample_delay or sample_sun or parsed.exposure_ev_range is not None
            or parsed.lane_starts or parsed.frame_delivery is not None
            or parsed.camera_effects is not None or parsed.vehicle_dynamics is not None
            or parsed.vehicle_dynamics_profile is not None
        )
        if sample_delay and delay is not None:
            parser.error("--observation-delay-range conflicts with --observation-delay-steps.")
        if profile != (parsed.domain_randomization_record is not None):
            parser.error(
                "Specify --domain-randomization-record with a randomization option."
            )
    if getattr(parsed, "realtime", None) is not None:
        if use_viewer:
            parser.error("--viewer live inspection requires Gym mode. Open Realtime recordings with dts ml view.")
        if delay is not None:
            parser.error("--observation-delay-steps requires Gym mode.")
        if profile:
            parser.error("Domain randomization requires Gym mode.")
        if re.fullmatch(r"[\w-]+(?:/[\w-]+)*", parsed.realtime, flags=re.ASCII) is None:
            parser.error("--realtime requires an Engine entity key such as map_0/vehicle_0.")
        if len(parsed.port or ()) > 1:
            parser.error("Realtime mode takes one Engine port.")
    if job == "train" and (parsed.forward_only is None) != (parsed.wheel_calibration is None):
        parser.error("--forward-only and --wheel-calibration must be used together.")
    if job == "execute":
        if parsed.record is not None and parsed.realtime is None:
            parser.error("--record requires --realtime ENTITY.")
        if parsed.realtime is not None:
            if parsed.reset_pose or parsed.seed is not None:
                parser.error("Realtime execution does not reset or seed.")
            if parsed.wheel_calibration is None:
                parser.error("--realtime execution requires --wheel-calibration.")
            if parsed.record == "":
                parser.error("--record needs a file path.")
    if job == "benchmark":
        workload_args = _benchmark_args(parser, parsed)
    elif job in _SIMULATION_JOBS:
        workload_args = _simulation_args(parsed)
    else:
        workload_args = []
    try:
        if use_viewer and viewer_options is not None:
            status = _run_with_viewer(job, parsed, workload_args, viewer_options)
        else:
            status = _run_workload(
                job, parsed, workload_args, output=getattr(parsed, "output", None),
            )
    except (OSError, HostRunnerError) as error:
        dtslogger.error(f"dts ml {job} could not run: {error}")
        raise SystemExit(1) from error
    if status != 0:
        raise SystemExit(status)
