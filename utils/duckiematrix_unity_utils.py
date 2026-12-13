import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from dt_shell import dtslogger

from utils.cli_utils import ask_confirmation
from utils.duckiematrix_unity_launcher import ARCHITECTURES, PROJECT_VERSION
from utils.host_runner import (
    HOST_RUNNER_ACTIVE_ENV,
    HostRunnerError,
    delegate_command_to_host,
    should_delegate_to_host,
)

UNITY_DEVEL_SCRIPT = Path(__file__).resolve().with_name("duckiematrix_unity_launcher.py")


def unity_development_parser(operation: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"dts matrix devel {operation}", allow_abbrev=False)
    parser.add_argument("--local", action="store_true", help="Run Unity here instead of using a configured host runner")
    if operation == "build":
        parser.add_argument("--target", choices=ARCHITECTURES, required=True)
        destination = parser.add_mutually_exclusive_group()
        destination.add_argument(
            "--output", type=Path, metavar="DIR",
            help="Put the complete build in DIR on the calling machine (the dev container if delegated)",
        )
        destination.add_argument(
            "--host-output", metavar="ABSOLUTE_DIR",
            help="Keep a delegated build on the host and ask before replacing an existing build; "
                 "the host Duckiematrix releases directory needs no setup",
        )
        parser.add_argument(
            "--architecture", choices=("universal", "arm64", "x86_64", "x86"),
            help="Linux: x86_64; macOS: universal (default), arm64, or x86_64; Windows: x86_64 (default) or x86",
        )
        parser.add_argument("--preview", action="store_true", help="Build into Builds/ instead of Release/")
        parser.add_argument("--development", action="store_true", help="Build a development player into Builds/")
        parser.add_argument("--autoconnect-profiler", action="store_true", help="Connect the Unity Profiler on launch")
        parser.add_argument("--deep-profiling", action="store_true", help="Enable deep profiling instrumentation")
        parser.add_argument("--script-debugging", action="store_true", help="Enable script debugging (desktop only)")
        parser.add_argument(
            "--wait-for-managed-debugger", action="store_true", help="Wait for a debugger before running player scripts",
        )
        parser.add_argument("--xcode-project", action="store_true", help="Export a macOS Xcode project into Builds/")
        parser.add_argument("--copy-pdb-files", action="store_true", help="Include Windows player debug symbols")
        parser.add_argument("--compression", choices=("none", "lz4", "lz4hc"), help="Desktop player data compression")
        parser.add_argument(
            "--webgl-texture-compression", choices=("player", "dxt", "etc2", "astc"),
            help="WebGL build texture format (default: use Player Settings)",
        )
        parser.add_argument(
            "--webgl-code-optimization",
            choices=("build-time", "runtime-speed", "runtime-speed-lto", "disk-size", "disk-size-lto"),
            help="WebGL code optimization mode (default: use Unity's current setting)",
        )
        parser.add_argument(
            "--max-texture-size", type=int, choices=(0, 64, 128, 256, 512, 1024, 2048),
            help="Asset import texture size cap for preview builds (0: no cap)",
        )
        parser.add_argument(
            "--texture-import-compression", choices=("none", "fast", "uncompressed"),
            help="Texture compression override for asset imports in preview builds (default: none)",
        )
    return parser


def _validate_build_options(parser: argparse.ArgumentParser, options: argparse.Namespace) -> None:
    if options.host_output == "":
        parser.error("--host-output requires an absolute host directory")
    if options.architecture and options.architecture not in ARCHITECTURES[options.target]:
        parser.error(f"--architecture {options.architecture} is not supported for {options.target}")
    if options.xcode_project and options.target != "macos":
        parser.error("--xcode-project requires --target macos")
    if options.copy_pdb_files and options.target != "windows":
        parser.error("--copy-pdb-files requires --target windows")
    if options.target == "webgl" and (options.compression or options.script_debugging):
        parser.error("--compression and --script-debugging are desktop options")
    if options.target != "webgl" and (options.webgl_texture_compression or options.webgl_code_optimization):
        parser.error("WebGL options require --target webgl")
    if not options.development and (options.autoconnect_profiler or options.deep_profiling or options.script_debugging):
        parser.error("--autoconnect-profiler, --deep-profiling, and --script-debugging require --development")
    if options.wait_for_managed_debugger and not options.script_debugging:
        parser.error("--wait-for-managed-debugger requires --script-debugging")


def _git(project: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=project, capture_output=True, text=True, check=True
    ).stdout.removesuffix("\n")


def _unity_args(args: list[str]) -> list[str]:
    forwarded = []
    tokens = iter(args)
    for arg in tokens:
        name, separator, _ = arg.partition("=")
        if name in ("--output", "--host-output"):
            if not separator:
                next(tokens)
        elif arg != "--local":
            forwarded.append(arg)
    return forwarded


def _output_state(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _confirm_build_replacement(output: Path | str, option: str) -> None:
    if not sys.stdin.isatty():
        raise HostRunnerError(f"Replacement of {output} requires confirmation in a terminal. Choose a new {option} directory.")
    try:
        confirmed = ask_confirmation(f"Replace the existing directory and all its contents at {output}")
    except EOFError as error:
        raise HostRunnerError(f"No confirmation received; kept {output}.") from error
    if not confirmed:
        raise HostRunnerError(f"Build canceled; kept {output}.")


def _prepare_build_output(project: Path, path: Path) -> tuple[Path, os.stat_result | None]:
    try:
        output = path.expanduser().absolute()
        if not output.is_symlink():
            output = output.resolve()
    except RuntimeError as error:
        raise HostRunnerError(f"Could not resolve build destination {path}: {error}") from error
    if output == output.parent or project.is_relative_to(output) or output.is_relative_to(project / ".git"):
        raise HostRunnerError(f"Refusing to use {output} as a build destination.")
    previous = _output_state(output)
    if previous is not None:
        metadata = output / "Duckiematrix.json"
        if (
            not stat.S_ISDIR(previous.st_mode)
            or os.path.lexists(output / ".git")
            or (any(output.iterdir()) and (metadata.is_symlink() or not metadata.is_file()))
        ):
            raise HostRunnerError(f"Refusing to replace {output}: choose an empty or existing Duckiematrix build directory.")
        _confirm_build_replacement(output, "--output")
    output.parent.mkdir(parents=True, exist_ok=True)
    return output, previous


def _publish_build(probe: Path, target: str, output: Path, previous: os.stat_result | None) -> None:
    sources = []
    for root in ("Release", "Builds"):
        candidate = probe / root / target
        metadata = candidate / "Duckiematrix.json"
        if metadata.is_file() and metadata.resolve() == metadata:
            sources.append(candidate)
    if len(sources) != 1:
        raise HostRunnerError(f"Unity did not return exactly one complete {target} build for {output}.")

    with TemporaryDirectory(prefix=".dts-unity-output-", dir=output.parent) as temporary:
        staged = Path(temporary) / "build"
        shutil.move(sources[0], staged)
        current = _output_state(output)
        unchanged = current is None if previous is None else (
            current is not None
            and os.path.samestat(previous, current)
            and current.st_mtime_ns == previous.st_mtime_ns
            and current.st_ctime_ns == previous.st_ctime_ns
        )
        if not unchanged:
            raise HostRunnerError(f"Build destination changed during the build; kept {output} unchanged.")
        if previous is None:
            staged.rename(output)
        else:
            backup = output.with_name(f".dts-previous-{uuid4().hex}")
            output.rename(backup)
            try:
                staged.rename(output)
            except (OSError, KeyboardInterrupt):
                try:
                    backup.rename(output)
                except OSError as error:
                    raise HostRunnerError(f"Could not restore the previous build from {backup}: {error}") from error
                raise
            shutil.rmtree(backup)
    dtslogger.info(f"Build ready at {output}. Not uploaded.")


def _run_local_unity(operation: str, args: list[str], project: Path) -> int:
    return subprocess.run(
        [sys.executable, "-I", str(UNITY_DEVEL_SCRIPT), operation, *args], cwd=project, check=False,
    ).returncode


def _delegate_unity(
    operation: str, args: list[str], project: Path, probe: Path, *, build_to_probe: bool,
    host_output: str | None,
) -> int:
    git_root = Path(_git(project, "rev-parse", "--show-toplevel")).resolve()
    if git_root != project:
        raise HostRunnerError("Run this command from the root of the Duckiematrix checkout.")
    commit = _git(project, "rev-parse", "HEAD")
    command = ("matrix", "devel", operation)
    request_args = ["--expected-commit", commit, "--workspace-probe", probe.name]
    if build_to_probe:
        request_args.append("--build-to-probe")
    elif host_output is not None:
        reply: list[str] = []
        code = delegate_command_to_host(
            command, [*request_args, f"--probe-host-output={host_output}"],
            cwd=str(project), write_output=reply.append,
        )
        state = "".join(reply).strip()
        if code:
            detail = state or f"Host runner exited with code {code}."
            dtslogger.error(f"Could not check the host build destination: {detail}")
            return code
        request_args.append(f"--host-output={host_output}")
        if state != "new":
            if re.fullmatch(r"[a-f0-9]{64}", state) is None:
                raise HostRunnerError("Invalid host build destination response. Update the Workspace host runner and retry.")
            _confirm_build_replacement(host_output, "--host-output")
            request_args.append(f"--replace-host-output={state}")
    dtslogger.info(f"Delegating Unity {operation} at {commit} to the host...")
    return delegate_command_to_host(command, [*request_args, *args], cwd=str(project))


def run_unity_development(operation: str, args: list[str]) -> None:
    parser = unity_development_parser(operation)
    options = parser.parse_args(args)
    if operation == "build":
        _validate_build_options(parser, options)
    host_output: str | None = options.host_output if operation == "build" else None
    try:
        delegated = not options.local and should_delegate_to_host()
        if host_output is not None and not delegated:
            parser.error("--host-output requires a delegated build; use --output when running Unity locally")
        project = Path.cwd().resolve()
        if not (project / PROJECT_VERSION).is_file():
            raise HostRunnerError("Run this command from the root of the Duckiematrix checkout.")
        output, previous = None, None
        if operation == "build" and options.output is not None:
            if os.environ.get(HOST_RUNNER_ACTIVE_ENV) == "1":
                raise HostRunnerError("--output must be set on the caller, not on the host runner.")
            output, previous = _prepare_build_output(project, options.output)
        unity_args = _unity_args(args)
        if not delegated and output is None:
            code = _run_local_unity(operation, unity_args, project)
        else:
            logs = project / "Logs"
            logs.mkdir(exist_ok=True)
            if logs.is_symlink():
                raise HostRunnerError(f"{logs} must be a directory in the checkout, not a symlink.")
            with TemporaryDirectory(prefix="dts-unity-", dir=logs) as temporary:
                probe = Path(temporary)
                if delegated:
                    code = _delegate_unity(
                        operation, unity_args, project, probe,
                        build_to_probe=output is not None, host_output=host_output,
                    )
                else:
                    code = _run_local_unity(
                        operation, [*unity_args, "--build-output-root", str(probe)], project,
                    )
                if code == 0 and output is not None:
                    _publish_build(probe, options.target, output, previous)
    except subprocess.CalledProcessError as error:
        dtslogger.error(f"Could not verify the Duckiematrix checkout: {error.stderr.strip()}")
        raise SystemExit(1) from error
    except (HostRunnerError, OSError) as error:
        dtslogger.error(str(error))
        raise SystemExit(1) from error
    if code:
        raise SystemExit(code if code > 0 else 128 - code)
