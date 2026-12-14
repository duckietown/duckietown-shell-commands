import argparse
import csv
import io
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from zipfile import is_zipfile

import requests
from dockertown import Container
from dockertown.exceptions import DockerException, NoSuchContainer
from dt_shell import UserError, dtslogger

from utils.docker_utils import get_client
from utils.duckietown_viewer_options import ViewerOptions, add_viewer_options
from utils.duckietown_viewer_utils import (
    DuckietownViewerInstance,
    ensure_duckietown_viewer_installed,
    forwarded_frontend_url,
    get_current_dts_cli_options,
    host_delegated_viewer_cwd,
    resolve_os_family,
    stream_viewer_backend_logs,
)
from utils.host_runner import (
    HOST_RUNNER_ACTIVE_ENV,
    HOST_RUNNER_FRONTEND_URL_FORWARD_ENV,
    HostRunnerError,
    delegate_command_to_host,
    should_delegate_to_host,
)
from utils.misc_utils import open_browser_url

_PORT = 8000
_FRONTEND_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/app/#([0-9a-f]{32})")
_VIEW_ERRORS = (
    OSError, UserError, DockerException, HostRunnerError, subprocess.SubprocessError,
)


def _verify_session(url: str, *, validate_artifact: bool = False) -> None:
    match = _FRONTEND_URL.fullmatch(url)
    if match is None or int(match[1]) > 65535:
        raise UserError("Expected a loopback Duckietown ML Viewer session URL.")
    port, token = match.groups()
    deadline = time.monotonic() + 10
    last_failure = "no response"
    with requests.Session() as client:
        client.trust_env = False  # Never send a local session token to an HTTP proxy.
        while time.monotonic() < deadline:
            try:
                reply = client.get(
                    f"http://127.0.0.1:{port}/app/ml/session/",
                    headers={"Authorization": f"Bearer {token}"},
                    allow_redirects=False,
                    timeout=1,
                )
                if reply.status_code == 200 and reply.headers.get("Content-Type", "").startswith("application/json"):
                    return
                if validate_artifact and reply.status_code == 422:
                    raise UserError(reply.json()["error"])
                last_failure = f"HTTP {reply.status_code}"
            except (requests.ConnectionError, requests.Timeout) as error:
                last_failure = str(error)
            time.sleep(0.2)
    raise UserError(f"ML Viewer backend did not become ready on port {port}: {last_failure}")


def _local_frontend(url: str, options: ViewerOptions, *, wait: bool) -> None:
    if options.browser:
        if not open_browser_url(url):
            dtslogger.warning("Could not open the browser; open the ML Viewer URL manually.")
        if wait:
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                return
        return
    os_family = resolve_os_family(options.os_family)
    if ensure_duckietown_viewer_installed(os_family, update=False, stdout=sys.stderr) is None:
        raise UserError("No native Duckietown Viewer is available; use --browser.")
    viewer = DuckietownViewerInstance(os_family, verbose=options.verbose)
    try:
        viewer._start_frontend(
            options.fullscreen, False, options.on_top, options.enable_hardware_acceleration,
            {"url": url, "width": 1000, "height": 700, "min-width": 800, "min-height": 634},
            wait_for_exit=wait, stdout=sys.stderr,
        )
        process = viewer._frontend
        if process is None:
            raise UserError("The Duckietown Viewer frontend did not start.")
        if wait:
            try:
                viewer._join_frontend()
            except KeyboardInterrupt:
                if process.poll() is None:
                    process.terminate()
        elif sys.platform == "darwin":
            # macOS `open` returns as soon as LaunchServices accepts the launch.
            try:
                code = process.wait(timeout=5)
            except subprocess.TimeoutExpired as error:
                process.terminate()
                raise UserError("Timed out opening the native ML Viewer.") from error
            if code:
                raise UserError(f"Could not launch the native ML Viewer (exit {code}).")
    finally:
        viewer._cleanup_frontend_debug_log()


def _frontend(url: str, options: ViewerOptions, *, wait: bool) -> None:
    dtslogger.info(f"ML Viewer: {url}")
    if not options.local and should_delegate_to_host():
        args = ["--frontend"]
        for flag, enabled in (
            ("--browser", options.browser),
            ("--no-wait", not wait),
            ("--fullscreen", options.fullscreen),
            ("--on-top", options.on_top),
            ("--enable-hardware-acceleration", options.enable_hardware_acceleration),
            ("--verbose", options.verbose),
        ):
            if enabled:
                args.append(flag)
        if options.os_family:
            args.extend(["--os-family", options.os_family])
        status = delegate_command_to_host(
            [*get_current_dts_cli_options(), "ml", "view"], args,
            cwd=host_delegated_viewer_cwd(),
            forwarded_env={HOST_RUNNER_FRONTEND_URL_FORWARD_ENV: url},
            write_output=sys.stderr.write,
        )
        if status != 0:
            raise UserError(f"Host ML Viewer exited with code {status}.")
    else:
        _local_frontend(url, options, wait=wait)


@contextmanager
def _backend(
    source: Path, mode: str, *, no_pull: bool, verbose: bool, comparison: Path | None = None,
) -> Iterator[str]:
    docker = get_client()
    image = DuckietownViewerInstance._backend_image(docker, no_pull)
    token = secrets.token_hex(16)
    sources = [(source, "/ml-input")]
    if comparison is not None:
        sources.append((comparison, "/ml-comparison"))
    arguments = ["--publish", f"127.0.0.1::{_PORT}"]
    for path, target in sources:
        mount = io.StringIO()
        csv.writer(mount, lineterminator="\n").writerow([
            "type=bind", f"source={path.resolve(strict=True)}", f"target={target}", "readonly",
        ])
        arguments.extend(["--mount", mount.getvalue().removesuffix("\n")])
    container = docker.run(
        image, detach=True, remove=True,
        x_passthrough_args=arguments,
        envs={
            "DT_LAUNCHER": "machine_learning_viewer",
            "DT_ML_VIEW_MODE": mode,
            "DT_ML_VIEW_TOKEN": token,
        },
    )
    if not isinstance(container, Container):
        raise UserError("Could not start the ML Viewer backend container.")
    try:
        if verbose:
            stream_viewer_backend_logs(container, sys.stderr)
        container.reload()
        ports = container.network_settings.ports.get(f"{_PORT}/tcp")
        if not ports:
            raise UserError("Could not discover the local ML Viewer port.")
        url = f"http://127.0.0.1:{ports[0]['HostPort']}/app/#{token}"
        _verify_session(url, validate_artifact=mode != "live")
        yield url
    finally:
        try:
            container.stop()
        except NoSuchContainer:
            pass  # Auto-removal already cleaned up an exited backend.
        except (DockerException, OSError, subprocess.SubprocessError) as error:
            dtslogger.warning(f"Could not stop the ML Viewer backend: {error}")


def show_artifact(path: Path, options: ViewerOptions, *, comparison: Path | None = None) -> None:
    for source in (path, comparison):
        if source is not None and not source.is_file():
            raise UserError(f"Not an ML artifact file: {source}")
    launch_options = {"no_pull": options.no_pull, "verbose": options.verbose}
    if comparison is None:
        mode = "recording" if is_zipfile(path) else "benchmark"
        backend = _backend(path, mode, **launch_options)
    else:
        backend = _backend(path, "decision", comparison=comparison, **launch_options)
    with backend as url:
        _frontend(url, options, wait=True)


@contextmanager
def show_live(directory: Path, options: ViewerOptions) -> Iterator[bool]:
    with ExitStack() as cleanup:
        try:
            url = cleanup.enter_context(
                _backend(directory, "live", no_pull=options.no_pull, verbose=options.verbose),
            )
        except _VIEW_ERRORS as error:
            dtslogger.warning(f"Could not start the ML Viewer; running headless: {error}")
            yield False
        else:
            try:
                _frontend(url, options, wait=False)
            except _VIEW_ERRORS as error:
                dtslogger.warning(f"Could not open the ML Viewer frontend: {error}")
            yield True


def view(args: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="dts ml view", allow_abbrev=False)
    parser.add_argument(
        "artifact", type=Path, nargs="?",
        help=(
            "Saved Gym decision or benchmark JSON, "
            "or a Gym or Realtime recording ZIP."
        ),
    )
    parser.add_argument(
        "comparison", type=Path, nargs="?",
        help="Saved Gym decision JSON to compare with a Gym decision artifact.",
    )
    parser.add_argument("--frontend", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-wait", action="store_true", help=argparse.SUPPRESS)
    add_viewer_options(parser)
    parsed = parser.parse_args(args)
    options = ViewerOptions.from_parsed(parser, parsed)
    try:
        if parsed.frontend:
            url = forwarded_frontend_url()
            if (
                os.environ.get(HOST_RUNNER_ACTIVE_ENV) != "1"
                or url is None or parsed.artifact is not None or parsed.comparison is not None
                or options.no_pull or options.local
            ):
                parser.error("A host-delegated frontend requires a forwarded ML Viewer session.")
            _verify_session(url)
            _local_frontend(url, options, wait=not parsed.no_wait)
        else:
            if parsed.artifact is None or parsed.no_wait:
                parser.error("Specify a saved Gym decision JSON, benchmark JSON, or recording ZIP.")
            show_artifact(parsed.artifact, options, comparison=parsed.comparison)
    except _VIEW_ERRORS as error:
        dtslogger.error(f"Could not open ML Viewer: {error}")
        raise SystemExit(1) from error
