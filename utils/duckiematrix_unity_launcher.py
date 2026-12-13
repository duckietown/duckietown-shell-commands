"""Check and build the current Duckiematrix checkout with its pinned Unity Editor."""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn
from xml.etree import ElementTree as ET

PROJECT_VERSION = Path("ProjectSettings/ProjectVersion.txt")
BUILD_TARGETS = {
    "linux": ("Linux64", "StandaloneLinux64", "duckiematrix.x86_64"),
    "macos": ("OSXUniversal", "StandaloneOSX", "duckiematrix.app/Contents/Info.plist"),
    "windows": ("Win64", "StandaloneWindows64", "Duckiematrix.exe"),
    "webgl": ("WebGL", "WebGL", "duckiematrix/index.html"),
}
ARCHITECTURES = {
    "linux": ("x86_64",),
    "macos": ("universal", "arm64", "x86_64"),
    "windows": ("x86_64", "x86"),
    "webgl": (),
}
UNITY_ARCHITECTURES = {
    "universal": "x64arm64",
    "arm64": "arm64",
    "x86_64": "x64",
    "x86": "x86",
}
TEXTURE_IMPORT_COMPRESSION = {
    "none": "NoOverride",
    "fast": "ForceFastCompressor",
    "uncompressed": "ForceUncompressed",
}
WEBGL_TEXTURE_COMPRESSION = {
    "player": "Generic",
    "dxt": "DXT",
    "etc2": "ETC2",
    "astc": "ASTC",
}
WEBGL_CODE_OPTIMIZATION = {
    "build-time": "BuildTimes",
    "runtime-speed": "RuntimeSpeed",
    "runtime-speed-lto": "RuntimeSpeedLTO",
    "disk-size": "DiskSize",
    "disk-size-lto": "DiskSizeLTO",
}
BUILD_METHOD = "Assets.Editor.AppBatchBuild.Build"
UNITY_EDITOR_ENV = "DTS_UNITY_EDITOR"
RELEASE_PYTHON_ENV = "DTS_UNITY_RELEASE_PYTHON"
RELEASE_LAUNCHER_ENV = "DTS_UNITY_RELEASE_LAUNCHER"
LFS_POINTER = re.compile(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n")


class UnityDevelopmentError(RuntimeError):
    """Unity could not run or did not produce the expected output."""


class UnityArgumentParser(argparse.ArgumentParser):
    """Report invalid options as Unity development errors."""

    def error(self, message: str) -> NoReturn:
        """Return an error to the requesting caller."""
        raise UnityDevelopmentError(message)


def parse_unity_arguments(operation: str, argv: list[str]) -> argparse.Namespace:
    """Accept only the supported Unity check and build options."""
    if operation not in ("check", "build"):
        message = "Expected Unity operation check or build."
        raise UnityDevelopmentError(message)
    parser = UnityArgumentParser(
        prog=f"dts matrix devel {operation}", allow_abbrev=False,
    )
    if operation == "check":
        parser.set_defaults(target=None, preview=False)
        return parser.parse_args(argv)

    parser.add_argument("--target", choices=BUILD_TARGETS, required=True)
    parser.add_argument("--build-output-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--architecture", choices=UNITY_ARCHITECTURES)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--development", action="store_true")
    parser.add_argument("--autoconnect-profiler", action="store_true")
    parser.add_argument("--deep-profiling", action="store_true")
    parser.add_argument("--script-debugging", action="store_true")
    parser.add_argument("--wait-for-managed-debugger", action="store_true")
    parser.add_argument("--xcode-project", action="store_true")
    parser.add_argument("--copy-pdb-files", action="store_true")
    parser.add_argument("--compression", choices=("none", "lz4", "lz4hc"))
    parser.add_argument("--webgl-texture-compression", choices=WEBGL_TEXTURE_COMPRESSION)
    parser.add_argument("--webgl-code-optimization", choices=WEBGL_CODE_OPTIMIZATION)
    parser.add_argument(
        "--max-texture-size", type=int, choices=(0, 64, 128, 256, 512, 1024, 2048), default=0,
    )
    parser.add_argument(
        "--texture-import-compression", choices=TEXTURE_IMPORT_COMPRESSION, default="none",
    )
    options = parser.parse_args(argv)
    architectures = ARCHITECTURES[options.target]
    if options.architecture and options.architecture not in architectures:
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
    if architectures and options.architecture is None:
        options.architecture = architectures[0]
    options.preview |= (
        options.development
        or options.xcode_project
        or options.max_texture_size != 0
        or options.texture_import_compression != "none"
    )
    return options


def _write_status(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def _git(project: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=project,
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as error:
        message = f"git {args[0]} failed in {project}: {os.fsdecode(error.stderr).strip()}"
        raise UnityDevelopmentError(message) from error


def _matches_lfs_asset(project: Path, path: str) -> bool:
    attributes = _git(project, "check-attr", "-z", "filter", "--", path)
    if not attributes.endswith(b"\0filter\0lfs\0"):
        return False
    entry = f":0:{path}"
    if int(_git(project, "cat-file", "-s", entry)) > 1024:
        return False
    pointer = LFS_POINTER.fullmatch(_git(project, "cat-file", "blob", entry))
    if pointer is None:
        return False

    diff = _git(project, "--literal-pathspecs", "diff-files", "--raw", "-z", "--", path)
    modes = diff.split(b"\0", 1)[0].split()[:2]
    if modes not in ([b":100644", b"100644"], [b":100755", b"100755"]):
        return False
    with (project / path).open("rb") as source:
        if os.fstat(source.fileno()).st_size != int(pointer[2]):
            return False
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().encode("ascii") == pointer[1]


def _release_changes(project: Path, *, after_import: bool = False) -> list[str]:
    # Compare legacy blobs as-is; only forgive an unstaged LFS file whose
    # expanded contents match its indexed pointer.
    status = _git(
        project, "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false",
        "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal",
    )
    changes = []
    for entry in status.split(b"\0"):
        if not entry:
            continue
        # Unity's IDE integration rewrites this tracked, editor-only file on import.
        if after_import and entry == b" M .vscode/settings.json":
            continue
        if entry.startswith(b" M ") and _matches_lfs_asset(project, os.fsdecode(entry[3:])):
            continue
        changes.append(os.fsdecode(entry))
    return changes


def _project_commit(project: Path, *, require_clean: bool) -> str:
    if not (project / PROJECT_VERSION).is_file():
        message = f"{project} is not a Duckiematrix project."
        raise UnityDevelopmentError(message)
    git_root = Path(os.fsdecode(_git(project, "rev-parse", "--show-toplevel")).strip()).resolve()
    if git_root != project:
        message = f"{project} is not the root of a Duckiematrix checkout."
        raise UnityDevelopmentError(message)
    if require_clean:
        changes = _release_changes(project)
        if changes:
            status = "\n".join(changes)
            message = (
                f"Duckiematrix checkout at {project} is dirty; "
                f"commit or set aside changes first.\n{status}"
            )
            raise UnityDevelopmentError(message)
    return _git(project, "rev-parse", "HEAD").strip().decode("ascii")


def _unity_editor(project: Path) -> Path:
    version_file = project / PROJECT_VERSION
    match = re.search(
        r"^m_EditorVersion:[ \t]*(\d+\.\d+\.\d+[abfp]\d+)[ \t]*$",
        version_file.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        message = f"Could not read the pinned Unity version in {version_file}."
        raise UnityDevelopmentError(message)
    version = match[1]
    configured = os.environ.get(UNITY_EDITOR_ENV)
    editor = _configured_editor(configured, version) if configured else _hub_editor(version)
    if not editor.is_file() or not os.access(editor, os.X_OK):
        message = (
            f"No Unity editor found at {editor}. "
            f"Install Unity {version} with Unity Hub or set {UNITY_EDITOR_ENV} to its executable."
        )
        raise UnityDevelopmentError(message)
    if configured:
        _verify_editor_version(editor, version)
    return editor


def _configured_editor(configured: str, version: str) -> Path:
    editor = Path(configured).expanduser()
    if not editor.is_absolute():
        message = f"{UNITY_EDITOR_ENV} must be an absolute path to the Unity {version} executable."
        raise UnityDevelopmentError(message)
    return editor


def _hub_editor(version: str) -> Path:
    system = platform.system()
    if system == "Darwin":
        return Path("/Applications/Unity/Hub/Editor") / version / "Unity.app/Contents/MacOS/Unity"
    if system == "Linux":
        return Path.home() / "Unity/Hub/Editor" / version / "Editor/Unity"
    if system == "Windows":
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        return program_files / "Unity/Hub/Editor" / version / "Editor/Unity.exe"
    message = f"No default Unity installation path for {system}; set {UNITY_EDITOR_ENV}."
    raise UnityDevelopmentError(message)


def _verify_editor_version(editor: Path, version: str) -> None:
    result = subprocess.run(
        [str(editor), "-version"], capture_output=True, check=False, text=True, timeout=30,
    )
    if result.returncode != 0 or not re.search(
        rf"(?m)^\s*{re.escape(version)}(?:[ \t]+\([0-9a-f]+\))?[ \t]*$", result.stdout,
    ):
        output = result.stdout.strip() or result.stderr.strip()
        message = f"{editor} did not report pinned Unity version {version} (exit {result.returncode})."
        if output:
            message += f" Reported: {output}"
        raise UnityDevelopmentError(message)


def _run_unity(args: list[str], project: Path, *, env: dict[str, str] | None = None) -> int:
    code = subprocess.run(args, cwd=project, env=env, check=False).returncode
    if code:
        sys.stderr.write(f"Unity exited with status {code}.\n")
    return code if code >= 0 else 128 - code


def _run_edit_mode_tests(args: list[str], project: Path) -> int:
    logs = project / "Logs"
    logs.mkdir(exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="unity-editmode-", dir=logs))
    results = run_dir / "results.xml"
    _write_status(f"Unity Edit Mode results: {results}")
    test_args = [
        *args,
        "-runTests",
        "-testPlatform",
        "EditMode",
        "-testResults",
        str(results),
    ]
    code = _run_unity(test_args, project)
    if code:
        return code
    try:
        # The trusted editor writes this file in a fresh host directory.
        report = ET.parse(results).getroot()
    except (OSError, ET.ParseError) as error:
        message = f"No readable Edit Mode result at {results}: {error}"
        raise UnityDevelopmentError(message) from error

    total = report.get("total", "")
    outcome = report.get("result")
    if report.tag != "test-run" or not total.isdecimal():
        message = f"Invalid Unity Edit Mode test report: {results}"
        raise UnityDevelopmentError(message)
    passed = outcome == "Passed" or (total == "0" and outcome == "Skipped")
    if report.get("failed") != "0" or not passed:
        message = f"Unity Edit Mode tests did not pass; see {results}."
        raise UnityDevelopmentError(message)
    if total == "0":
        _write_status("Unity compiled the project; no Edit Mode tests found.")
    else:
        _write_status(f"Unity Edit Mode test run passed: {total} total.")
    return 0


def _validate_build_metadata(metadata: Path, target: str, commit: str) -> None:
    try:
        info = json.loads(metadata.read_text(encoding="utf-8"))
        version = info["version"]
        family = info["target"]["operating_system_family"]
        sha = info["build"]["sha"]
    except (UnicodeError, json.JSONDecodeError, KeyError, TypeError) as error:
        message = f"Invalid Unity build metadata at {metadata}: {error}"
        raise UnityDevelopmentError(message) from error
    if not isinstance(version, str) or not version or family != target or sha != commit:
        message = f"Unity build metadata at {metadata} does not describe the requested {target} build at {commit}."
        raise UnityDevelopmentError(message)


def _run_build(
    args: list[str], project: Path, options: argparse.Namespace, commit: str, *, env: dict[str, str] | None,
) -> int:
    target = options.target
    cli_target, build_target, marker = BUILD_TARGETS[target]
    if target == "windows" and options.architecture == "x86":
        cli_target, build_target = "Win", "StandaloneWindows"
    build_root = project if options.build_output_root is None else project / options.build_output_root
    build_dir = build_root / ("Builds" if options.preview else "Release") / target
    metadata = build_dir / "Duckiematrix.json"
    previous_mtime = (
        metadata.stat().st_mtime_ns if metadata.is_file() else None
    )
    build_settings = {
        "output_root": str(build_root) if options.build_output_root is not None else None,
        "target": build_target,
        "architecture": UNITY_ARCHITECTURES[options.architecture] if options.architecture else None,
        "preview": options.preview,
        "development": options.development,
        "autoconnect_profiler": options.autoconnect_profiler,
        "deep_profiling": options.deep_profiling,
        "script_debugging": options.script_debugging,
        "wait_for_managed_debugger": options.wait_for_managed_debugger,
        "compression": options.compression,
        "xcode_project": options.xcode_project,
        "copy_pdb_files": options.copy_pdb_files,
        "webgl_texture_compression": WEBGL_TEXTURE_COMPRESSION[options.webgl_texture_compression or "player"],
        "webgl_code_optimization": (
            WEBGL_CODE_OPTIMIZATION[options.webgl_code_optimization] if options.webgl_code_optimization else None
        ),
        "max_texture_size": options.max_texture_size,
        "texture_import_compression": TEXTURE_IMPORT_COMPRESSION[options.texture_import_compression],
    }
    build_args = [
        *args,
        "-quit",
        "-buildTarget",
        cli_target,
        *(["-standaloneBuildSubtarget", "Player"] if target != "webgl" else []),
        "-executeMethod",
        BUILD_METHOD,
        "-dtsBuildSettings",
        json.dumps(build_settings, separators=(",", ":")),
    ]
    code = _run_unity(build_args, project, env=env)
    if code:
        return code
    has_player = (
        any(path.is_file() for path in (build_dir / "duckiematrix-xcode").glob("*.xcodeproj/project.pbxproj"))
        if options.xcode_project
        else (build_dir / marker).is_file()
    )
    if (
        not has_player
        or not metadata.is_file()
        or metadata.stat().st_mtime_ns == previous_mtime
    ):
        message = f"Unity did not produce a new {target} build in {build_dir}."
        raise UnityDevelopmentError(message)
    _validate_build_metadata(metadata, target, commit)
    if options.copy_pdb_files and not any(path.is_file() for path in build_dir.glob("*.pdb")):
        message = f"Unity did not copy Windows PDB files to {build_dir}."
        raise UnityDevelopmentError(message)
    kind = "Preview build" if options.preview else "Release build"
    location = build_dir.relative_to(project) if options.build_output_root is None else build_dir
    _write_status(f"{kind} ready at {location}. Not uploaded.")
    return 0


def run_unity_development(project: Path, options: argparse.Namespace) -> int:
    """Check or build the Duckiematrix checkout."""
    require_clean = options.target is not None and not options.preview
    commit = _project_commit(project, require_clean=require_clean)
    editor = _unity_editor(project)
    _write_status(f"Running Unity for {commit}: {editor}")
    editor_args = [
        str(editor),
        "-batchmode",
        "-projectPath",
        str(project),
        "-logFile",
        "-",
    ]
    if options.target is None:
        return _run_edit_mode_tests([*editor_args, "-nographics"], project)
    release_env = (
        {
            **os.environ,
            RELEASE_PYTHON_ENV: sys.executable,
            RELEASE_LAUNCHER_ENV: str(Path(__file__).resolve()),
        }
        if require_clean else None
    )
    return _run_build(editor_args, project, options, commit, env=release_env)


def main() -> int:
    """Run the validated arguments and return Unity's status."""
    try:
        argv = sys.argv[1:]
        if argv == ["--release-status"]:
            changes = _release_changes(Path.cwd(), after_import=True)
            if changes:
                _write_status("\n".join(changes))
            return 0
        operation = argv[0] if argv else ""
        options = parse_unity_arguments(operation, argv[1:])
        return run_unity_development(Path.cwd().resolve(), options)
    except (UnityDevelopmentError, OSError, subprocess.TimeoutExpired) as error:
        sys.stderr.write(f"{error}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
