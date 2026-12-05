import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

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


def _bin(directory: Path, executable: str) -> Path:
    if sys.platform == "win32":
        return directory / "Scripts" / f"{executable}.exe"
    return directory / "bin" / executable


def _run(argv: list[str], *, timeout: int | None = 900) -> int:
    try:
        return subprocess.run(
            argv,
            check=False,
            stdin=subprocess.DEVNULL,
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
        ]
    )


def _install(python: Path, package: str, *, index: str = _PYPI) -> int:
    return _pip(python, ["install", "--no-input", "--index-url", index, package])


def _install_torch(python: Path, device: str) -> int:
    index = _PYPI if sys.platform == "darwin" else _TORCH_INDEX.get(device, _PYPI)
    return _install(python, _TORCH_REQUIREMENT, index=index)


def _create_venv(venv: Path) -> int:
    python = sys.executable if sys.version_info[:2] == (3, 12) else shutil.which("python3.12")
    if python is not None:
        return _run([python, "-I", "-m", "venv", str(venv)])
    if uv := shutil.which("uv"):
        return _run([uv, "venv", "--seed", "--python", "3.12", str(venv)])

    dtslogger.info("No Python 3.12 found; downloading a user-local interpreter with uv.")
    with TemporaryDirectory(prefix="duckietown-ml-bootstrap-") as directory:
        bootstrap = Path(directory)
        status = _run([sys.executable, "-I", "-m", "venv", str(bootstrap)])
        if status != 0:
            return status
        status = _install(_bin(bootstrap, "python"), "uv")
        if status != 0:
            return status
        return _run([str(_bin(bootstrap, "uv")), "venv", "--seed", "--python", "3.12", str(venv)])


def run_native(
    job: str,
    device: str,
    *,
    algorithm: str | None = None,
    workload_args: Sequence[str] = (),
) -> int:
    if (job == "smoke") != (algorithm is None):
        raise ValueError("An algorithm is required for all ML workloads except smoke.")
    if device == "mps" and sys.platform != "darwin":
        dtslogger.info("MPS is unavailable on this machine: it requires macOS.")
        return DEVICE_UNAVAILABLE

    simulation = job in _SIMULATION_JOBS
    extras = [_SIMULATION_EXTRA] if simulation else []
    revision = sha256(
        _REQUIREMENTS.read_bytes() + _TORCH_REQUIREMENT.encode() + "".join(extras).encode(),
    ).hexdigest()
    venv = Path.home() / ".duckietown" / "ml" / "training" / device / revision
    python = _bin(venv, "python")
    ready = venv / ".ready"
    if not python.is_file() or not ready.is_file():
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

    if algorithm is None:
        probe = _REQUIREMENTS.parent / "smoke" / "_probe.py"
        return _run([str(python), "-I", "-u", str(probe), device], timeout=120)

    execution = "host-runner" if os.environ.get(HOST_RUNNER_ACTIVE_ENV) == "1" else "local"
    dtslogger.info(f"Running ML {job} for {algorithm} on {device}.")
    return _run(
        [
            str(python), "-I", "-u", "-m", "duckietown_machine_learning.workloads",
            job, algorithm, "--device", device, "--execution", execution, *workload_args,
        ],
        timeout=None if simulation else 1200,
    )
