import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from dt_shell import dtslogger

from utils.host_runner import (
    HostRunnerError,
    delegate_command_to_host,
    should_delegate_to_host,
)

PROJECT_VERSION = Path("ProjectSettings/ProjectVersion.txt")
UNITY_DEVEL_SCRIPT = Path("Tools/unity_devel.py")
ARCHITECTURES = {
    "linux": ("x86_64",),
    "macos": ("universal", "arm64", "x86_64"),
    "windows": ("x86_64", "x86"),
    "webgl": (),
}


def unity_development_parser(operation: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"dts matrix devel {operation}", allow_abbrev=False)
    parser.add_argument("--local", action="store_true", help="Run Unity here instead of using a configured host runner")
    if operation == "build":
        parser.add_argument("--target", choices=ARCHITECTURES, required=True)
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


def _delegate_unity(operation: str, args: list[str], project: Path) -> int:
    git_root = Path(_git(project, "rev-parse", "--show-toplevel")).resolve()
    if git_root != project:
        raise HostRunnerError("Run this command from the root of the Duckiematrix checkout.")
    commit = _git(project, "rev-parse", "HEAD")
    logs = project / "Logs"
    logs.mkdir(exist_ok=True)
    if logs.is_symlink():
        raise HostRunnerError(f"{logs} must be a directory in the shared checkout, not a symlink.")
    with TemporaryDirectory(prefix="dts-unity-", dir=logs) as probe:
        request_args = ["--expected-commit", commit, "--workspace-probe", Path(probe).name, *args]
        dtslogger.info(f"Delegating Unity {operation} at {commit} to the host...")
        return delegate_command_to_host(("matrix", "devel", operation), request_args, cwd=str(project))


def run_unity_development(operation: str, args: list[str]) -> None:
    parser = unity_development_parser(operation)
    options = parser.parse_args(args)
    if operation == "build":
        _validate_build_options(parser, options)
    try:
        project = Path.cwd().resolve()
        if not (project / PROJECT_VERSION).is_file():
            raise HostRunnerError("Run this command from the root of the Duckiematrix checkout.")
        script = project / UNITY_DEVEL_SCRIPT
        if not script.is_file():
            raise HostRunnerError(f"This Duckiematrix checkout is missing {UNITY_DEVEL_SCRIPT}; update it and retry.")
        if not options.local and should_delegate_to_host():
            code = _delegate_unity(operation, args, project)
        else:
            unity_args = [arg for arg in args if arg != "--local"]
            code = subprocess.run(
                [sys.executable, "-I", str(script), operation, *unity_args], cwd=project, check=False,
            ).returncode
    except subprocess.CalledProcessError as error:
        dtslogger.error(f"Could not verify the Duckiematrix checkout: {error.stderr.strip()}")
        raise SystemExit(1) from error
    except (HostRunnerError, OSError) as error:
        dtslogger.error(str(error))
        raise SystemExit(1) from error
    if code:
        raise SystemExit(code if code > 0 else 128 - code)
