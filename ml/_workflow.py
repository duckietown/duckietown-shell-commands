import argparse
import os
import re

from dt_shell import dtslogger

from utils.host_runner import (
    HOST_RUNNER_ACTIVE_ENV,
    HostRunnerError,
    delegate_command_to_host,
    host_runner_delegated_cwd,
    should_delegate_to_host,
)

from ._runtime import _SIMULATION_JOBS, run_native
from .smoke._probe import SUPPORTED_DEVICES


def _algorithm_identifier(value: str) -> str:
    if re.fullmatch(r"[a-z][a-z0-9_]*", value) is None:
        raise argparse.ArgumentTypeError(
            "expected an algorithm name with lowercase letters, digits or underscores"
        )
    return value


def _simulation_args(parsed: argparse.Namespace) -> list[str]:
    argv = ["--run", parsed.run]
    for flag, value in (("--steps", parsed.steps), ("--seed", parsed.seed)):
        if value is not None:
            argv.extend([flag, str(value)])
    for port in parsed.port or ():
        argv.extend(["--port", str(port)])
    for pose in parsed.reset_pose or ():
        argv.extend(["--reset-pose", *pose])
    for wheel_action in getattr(parsed, "wheel_action", None) or ():
        argv.extend(["--wheel-action", *wheel_action])
    if getattr(parsed, "expert", None) is not None:
        argv.extend(["--expert", parsed.expert])
    return argv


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
            metavar="ALGORITHM",
            help="Algorithm supported by the installed Duckietown ML package.",
        )
    else:
        parser.set_defaults(algorithm=None)
    parser.add_argument("--device", choices=SUPPORTED_DEVICES, required=True)
    if job in _SIMULATION_JOBS:
        parser.add_argument("--run", required=True, help="Checkpoint name.")
        parser.add_argument("--port", type=int, action="append",
                            help="Local Gym Engine DTPS port (repeatable).")
        parser.add_argument("--steps", type=int,
                            help="Minimum total transitions for training or maximum per replica for execution.")
        parser.add_argument("--seed", type=int)
        parser.add_argument("--reset-pose", nargs=3, action="append", metavar=("X", "Y", "YAW"),
                            help="Start in the Engine's frame (radians; repeat to sample).")
    if job == "train":
        parser.add_argument("--wheel-action", nargs=2, action="append", metavar=("LEFT", "RIGHT"),
                            help="Normalized wheel action for DQN (repeatable).")
        parser.add_argument("--expert", choices=("lane",),
                            help="Opt in to the simulator lane expert for BC or DAgger.")
    parsed = parser.parse_args(args)
    algorithm: str | None = parsed.algorithm

    try:
        if job in _SIMULATION_JOBS:
            status = run_native(
                job, parsed.device, algorithm=algorithm, workload_args=_simulation_args(parsed),
            )
        elif (
            parsed.device != "cpu"
            and os.environ.get(HOST_RUNNER_ACTIVE_ENV) != "1"
            and should_delegate_to_host()
        ):
            dtslogger.info(f"Running dts ml {job} on the host with device {parsed.device}...")
            argv = ["--device", parsed.device]
            if algorithm is not None:
                argv.insert(0, algorithm)
            status = delegate_command_to_host(["ml", job], argv, cwd=host_runner_delegated_cwd())
        else:
            status = run_native(job, parsed.device, algorithm=algorithm)
    except (OSError, HostRunnerError) as error:
        dtslogger.error(f"dts ml {job} could not run: {error}")
        raise SystemExit(1) from error
    if status != 0:
        raise SystemExit(status)
