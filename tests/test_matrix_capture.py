import signal
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from matrix.capture.configuration import DTCommandConfiguration
from utils.matrix_capture import _debugger_commands, _run_tool


class MatrixCaptureTests(unittest.TestCase):
    def test_inspect_and_fetch_return_to_root_for_top_level_nodes(self) -> None:
        options = DTCommandConfiguration.parser().parse_args(
            [
                "--inspect",
                "/resources/render_pipelines/rps0",
                "--inspect",
                "/resources",
                "--fetch",
                "/commands",
            ]
        )
        commands = _debugger_commands(options, Path("capture output"))

        self.assertEqual(
            commands[-7:],
            [
                "go /",
                "go /resources/render_pipelines",
                "info rps0 --all",
                "go /",
                "info resources --all",
                "go /",
                "fetch commands --out 'capture output/resources/resource-0'",
            ],
        )

    def test_capture_timeout_counts_startup_and_interrupt_grace(self) -> None:
        command = ["gpucapture", "start"]
        with (
            TemporaryDirectory() as directory,
            patch("utils.matrix_capture.time") as clock,
            patch("utils.matrix_capture.subprocess.Popen") as launch,
        ):
            clock.monotonic.side_effect = [100.0, 103.0, 109.5]
            process = launch.return_value
            process.wait.side_effect = [subprocess.TimeoutExpired(command, 5), 0]
            with self.assertRaisesRegex(RuntimeError, "Timed out running gpucapture"):
                _run_tool(
                    command,
                    Path(directory) / "capture.txt",
                    {},
                    timeout=10,
                    capture=True,
                )

        process.send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(
            process.wait.call_args_list, [call(timeout=5), call(timeout=0.5)]
        )
        process.kill.assert_not_called()

    def test_capture_rejects_successful_exit_after_deadline(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("utils.matrix_capture.time") as clock,
            patch("utils.matrix_capture.subprocess.Popen") as launch,
        ):
            clock.monotonic.side_effect = [100.0, 111.0, 111.0]
            process = launch.return_value
            process.returncode = 0
            with self.assertRaisesRegex(RuntimeError, "Timed out running gpucapture"):
                _run_tool(
                    ["gpucapture", "start"],
                    Path(directory) / "capture.txt",
                    {},
                    timeout=10,
                    capture=True,
                )

        process.wait.assert_called_once_with(timeout=0.0)
