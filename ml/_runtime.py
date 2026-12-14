import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from dt_shell import dtslogger

from utils.host_runner import HOST_RUNNER_ACTIVE_ENV

from .smoke._probe import DEVICE_UNAVAILABLE

_PYPI = "https://pypi.org/simple"
_TORCH_INDEX = {
    "cpu": "https://download.pytorch.org/whl/cpu",
    "cuda": "https://download.pytorch.org/whl/cu126",
    "xpu": "https://download.pytorch.org/whl/xpu",
}
_TORCH_REQUIREMENT = "torch==2.7.1"
_REQUIREMENTS = Path(__file__).with_name("requirements.txt").resolve()
_SIMULATION_JOBS = ("train", "execute")
_SIMULATION_EXTRA = "duckietown-machine-learning[duckiematrix]"
_REALTIME_EXTRA = "duckietown-machine-learning[realtime]"


def _bin(directory: Path, executable: str) -> Path:
    if sys.platform == "win32":
        return directory / "Scripts" / f"{executable}.exe"
    return directory / "bin" / executable


def _run(
    argv: list[str], *, timeout: int | None = 900, stdout: TextIO | None = None,
) -> int:
    try:
        return subprocess.run(
            argv,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            timeout=timeout,
            env={**os.environ, "PYTORCH_ENABLE_MPS_FALLBACK": "0"},
        ).returncode
    except subprocess.TimeoutExpired:
        dtslogger.error(f"ML command timed out after {timeout}s: {argv[0]}")
    except OSError as error:
        dtslogger.error(f"Could not run the ML command: {error}")
    return 1


def _pip(python: Path, args: list[str]) -> int:
    return _run(
        [
            str(python),
            "-I",
            "-m",
            "pip",
            "--isolated",
            *args,
        ],
        stdout=sys.stderr,
    )


def _install(python: Path, package: str, *, index: str = _PYPI) -> int:
    return _pip(python, ["install", "--no-input", "--index-url", index, package])


def _install_torch(python: Path, device: str) -> int:
    index = _PYPI if sys.platform == "darwin" else _TORCH_INDEX.get(device, _PYPI)
    return _install(python, _TORCH_REQUIREMENT, index=index)


def _create_venv(venv: Path) -> int:
    python = sys.executable if sys.version_info[:2] == (3, 12) else shutil.which("python3.12")
    if python is not None:
        return _run([python, "-I", "-m", "venv", str(venv)], stdout=sys.stderr)
    if uv := shutil.which("uv"):
        return _run([uv, "venv", "--seed", "--python", "3.12", str(venv)], stdout=sys.stderr)

    dtslogger.info("No Python 3.12 found; downloading a user-local interpreter with uv.")
    with TemporaryDirectory(prefix="duckietown-ml-bootstrap-") as directory:
        bootstrap = Path(directory)
        status = _run([sys.executable, "-I", "-m", "venv", str(bootstrap)], stdout=sys.stderr)
        if status != 0:
            return status
        status = _install(_bin(bootstrap, "python"), "uv")
        if status != 0:
            return status
        return _run(
            [str(_bin(bootstrap, "uv")), "venv", "--seed", "--python", "3.12", str(venv)],
            stdout=sys.stderr,
        )


def run_native(
    job: str,
    device: str,
    *,
    algorithm: str | None = None,
    workload_args: Sequence[str] = (),
    verbose: bool = False,
    stdout: TextIO | None = None,
) -> int:
    if device == "mps" and sys.platform != "darwin":
        dtslogger.info("MPS is unavailable on this machine: it requires macOS.")
        return DEVICE_UNAVAILABLE

    simulation = job in _SIMULATION_JOBS or (
        job == "benchmark" and "--duckiematrix" in workload_args
    )
    extras = []
    if simulation:
        extras.append(_REALTIME_EXTRA if "--realtime" in workload_args else _SIMULATION_EXTRA)
    revision = sha256(
        _REQUIREMENTS.read_bytes() + _TORCH_REQUIREMENT.encode() + "".join(extras).encode(),
    ).hexdigest()
    venv = Path.home() / ".duckietown" / "ml" / "training" / device / revision
    python = _bin(venv, "python")
    ready = venv / ".ready"
    cached = python.is_file() and ready.is_file()
    if verbose:
        cache_status = "cached" if cached else "setup needed"
        dtslogger.info(f"ML runtime: {python} ({cache_status}); device: {device}")
    if not cached:
        dtslogger.info(f"Installing ML dependencies for {device} in {venv}...")
        if not python.is_file():
            status = _create_venv(venv)
            if status != 0:
                return status
        status = _install_torch(python, device)
        if status != 0:
            return status
        status = _pip(
            python,
            ["install", "--no-input", "--index-url", _PYPI, "-r", str(_REQUIREMENTS), *extras],
        )
        if status != 0:
            dtslogger.error(f"Could not install ML dependencies from PyPI for {device}.")
            return status
        ready.touch()

    if job == "smoke":
        probe = _REQUIREMENTS.parent / "smoke" / "_probe.py"
        return _run([str(python), "-I", "-u", str(probe), device], timeout=120)

    recipe = [job]
    if algorithm is not None:
        recipe.append(algorithm)
    recipe.extend(["--device", device])
    execution = "host-runner" if os.environ.get(HOST_RUNNER_ACTIVE_ENV) == "1" else "local"
    long_suite = "--compare" in workload_args or "--multi-seed" in workload_args
    timeout = None if simulation else (3600 if long_suite else 1200)
    if verbose:
        dtslogger.info(f"ML {job} execution: {execution}; workload: {[*recipe, *workload_args]}")
    options = {} if stdout is None else {"stdout": stdout}
    return _run(
        [
            str(python), "-I", "-u", "-m", "duckietown_machine_learning.workloads",
            *recipe, "--execution", execution, *workload_args,
        ],
        timeout=timeout,
        **options,
    )
