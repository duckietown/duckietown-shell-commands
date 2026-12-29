import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from matrix.run import command as renderer_command
from matrix.run.configuration import DTCommandConfiguration as MatrixConfiguration


class MatrixRendererLaunchTests(unittest.TestCase):
    def setUp(self):
        self.parser = MatrixConfiguration.parser()
        self.shell = Mock()
        self.shell.profile.secrets.dt_token = "unit-test-placeholder"
        self.shell.get_billboard_names.return_value = []

    def test_native_spectator_camera_option_preserves_tutorial_behavior(self):
        for platform in ("linux", "macos", "windows"):
            for disabled in (False, True):
                with self.subTest(platform=platform, disabled=disabled):
                    flags = ["--no-spectator-cameras"] if disabled else []
                    parsed = self.parser.parse_args([
                        "--renderer-binary", "/test/renderer",
                        "--os-family", platform, *flags,
                    ])
                    with (
                        patch.object(renderer_command.os.path, "isfile", return_value=True),
                        patch.object(renderer_command.os.path, "exists", return_value=True),
                        patch.object(renderer_command, "create_renderer_log_path", return_value=None),
                        patch.object(renderer_command, "should_run_linux_renderer_through_fex", return_value=False),
                        patch.object(renderer_command, "is_arm64_windows_host", return_value=False),
                        patch.object(renderer_command.DTShellDatabase, "open"),
                    ):
                        configured = renderer_command.configure_renderer_launch(
                            self.shell, parsed, None,
                        )
                    self.assertIsNotNone(configured)
                    self.assertEqual("--no-spectator-cameras" in configured.app_config, disabled)
                    self.assertEqual("--tutorial" in configured.app_config, not disabled)

    def test_browser_spectator_camera_option_preserves_tutorial_behavior(self):
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                flags = ["--browser"]
                if disabled:
                    flags.append("--no-spectator-cameras")
                parsed = self.parser.parse_args(flags)
                configured = renderer_command.RendererLaunchConfiguration(
                    app_bin=None, app_config=[], app_path="/test/browser",
                    app_prefix=[], os_family="linux", renderer_log_path=None,
                )
                server = SimpleNamespace(
                    server=Mock(), display_host="localhost", port=8080,
                )
                with (
                    patch.object(renderer_command.DTCommand, "parser", self.parser),
                    patch.object(renderer_command, "should_delegate_matrix_run", return_value=False),
                    patch.object(renderer_command, "resolve_delegated_engine_host", return_value=None),
                    patch.object(renderer_command, "configure_renderer_launch", return_value=configured),
                    patch.object(renderer_command, "create_browser_http_server", return_value=server),
                    patch.object(renderer_command, "Thread"),
                    patch.object(renderer_command.os, "chdir"),
                    patch.object(renderer_command, "open_browser_url", return_value=True) as open_browser,
                ):
                    renderer_command.DTCommand.command(self.shell, flags, parsed=parsed)
                query = parse_qs(urlsplit(open_browser.call_args.args[0]).query)
                self.assertEqual(query["no-spectator-cameras"], [str(disabled).lower()])
                self.assertEqual(query["tutorial"], [str(not disabled).lower()])

    def test_redundant_no_tutorial_option_is_rejected_before_launch(self):
        flags = ["--no-spectator-cameras", "--no-tutorial"]
        self._assert_rejected_before_launch(
            flags,
            "You cannot use --no-spectator-cameras and --no-tutorial together.",
            parsed=self.parser.parse_args(flags),
        )

    def test_invalid_profiler_options_are_rejected_before_launch(self):
        reporting_requires_live = "--profiler-no-table and --profiler-report-interval require --live-profiler."
        native_only = "--profiler-memory and --profiler-no-table require a native Renderer."
        positive_interval = "--profiler-report-interval must be a positive number of seconds."
        cases = (
            (["--profiler-level", "counters"], "--profiler-level requires --profiler or --live-profiler."),
            (["--profiler-memory"], "--profiler-memory requires --live-profiler."),
            (["--profiler-no-table"], reporting_requires_live),
            (["--profiler-report-interval", "1"], reporting_requires_live),
            (["--live-profiler", "--profiler-report-interval", "0"], positive_interval),
            (["--live-profiler", "--profiler-report-interval", "-1"], positive_interval),
            (["--browser", "--live-profiler", "--profiler-memory"], native_only),
            (["--browser", "--live-profiler", "--profiler-no-table"], native_only),
        )
        for flags, message in cases:
            with self.subTest(flags=flags):
                self._assert_rejected_before_launch(["--standalone", "--sandbox", *flags], message)

    def test_nested_profiler_interval_still_rejects_non_integers(self):
        for interval in ("1", True):
            with self.subTest(interval=interval):
                self._assert_rejected_before_launch(
                    [],
                    "--profiler-report-interval must be a positive number of seconds.",
                    parsed=SimpleNamespace(
                        standalone=True, sandbox=True, live_profiler=True,
                        profiler_report_interval=interval,
                    ),
                )

    def test_profiler_report_interval_accepts_one_second(self):
        flags = ["--standalone", "--sandbox", "--live-profiler", "--profiler-report-interval", "1"]
        make_engine = self.shell.include.matrix.engine.run.make_engine
        make_engine.return_value = None
        with (
            patch.object(renderer_command.DTCommand, "parser", self.parser),
            patch.object(renderer_command, "should_run_host_renderer_only", return_value=False),
            patch.object(renderer_command, "should_delegate_matrix_run", return_value=False),
            patch.object(renderer_command, "resolve_delegated_engine_host", return_value=None),
            patch.object(renderer_command.dtslogger, "error") as error,
        ):
            renderer_command.DTCommand.command(self.shell, flags)
        make_engine.assert_called_once()
        error.assert_not_called()

    def _assert_rejected_before_launch(self, flags, message, **kwargs):
        with (
            patch.object(renderer_command.DTCommand, "parser", self.parser),
            patch.object(renderer_command, "should_run_host_renderer_only", return_value=False),
            patch.object(renderer_command, "should_delegate_matrix_run", return_value=False),
            patch.object(renderer_command, "resolve_delegated_engine_host", return_value=None),
            patch.object(renderer_command, "configure_renderer_launch", return_value=None) as configure,
            patch.object(renderer_command.dtslogger, "error") as error,
        ):
            renderer_command.DTCommand.command(self.shell, flags, **kwargs)
        self.shell.include.matrix.engine.run.make_engine.assert_not_called()
        configure.assert_not_called()
        error.assert_called_once_with(message)

    def test_renderer_process_receives_the_capture_environment(self):
        command = [
            sys.executable, "-c", "import os; print(os.environ['MTL_CAPTURE_ENABLED'])",
        ]
        terminals = [None]
        if renderer_command.pty is not None:
            terminals.append(renderer_command.pty)
        for terminal in terminals:
            with (
                self.subTest(use_pty=terminal is not None),
                patch.object(renderer_command, "pty", terminal),
            ):
                process, stream = renderer_command.launch_renderer_process(
                    command, env=dict(os.environ, MTL_CAPTURE_ENABLED="1"),
                )
                try:
                    with stream:
                        self.assertEqual(process.wait(timeout=5), 0)
                        self.assertEqual(stream.readline().strip(), b"1")
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()

    def test_trace_observes_renderer_log_and_shutdown_in_every_verbosity_mode(self):
        for verbosity in ([], ["--verbose"], ["--profiler"], ["--live-profiler"]):
            with self.subTest(verbosity=verbosity), TemporaryDirectory() as directory:
                root = Path(directory)
                log = root / "renderer.log"
                shutdown = renderer_command.EXTERNAL_SHUTDOWN_REQUEST
                log.write_text(f"session snapshot\n{shutdown}", encoding="utf-8")
                recording = Mock(output=root / "capture.trace")
                configured = renderer_command.RendererLaunchConfiguration(
                    app_bin=None,
                    app_config=[],
                    app_path="/test/renderer",
                    app_prefix=[],
                    os_family="macos",
                    renderer_log_path=log,
                )
                flags = ["--trace", "--os-family", "macos", *verbosity]
                with (
                    patch.object(renderer_command.DTCommand, "parser", self.parser),
                    patch.dict(renderer_command.os.environ, {
                        renderer_command.TRACE_OUTPUT_ENV: str(recording.output),
                    }),
                    patch.object(renderer_command, "should_run_host_renderer_only", return_value=True),
                    patch.object(renderer_command, "should_delegate_matrix_run", return_value=False),
                    patch.object(renderer_command, "resolve_delegated_engine_host", return_value=None),
                    patch.object(renderer_command, "RendererTrace", return_value=recording),
                    patch.object(renderer_command, "configure_renderer_launch", return_value=configured),
                    patch.object(renderer_command, "get_macos_app_executable", return_value="/test/renderer"),
                    patch.object(renderer_command, "launch_renderer_process", return_value=(Mock(), Mock())),
                    patch.object(renderer_command.os, "makedirs"),
                    patch.object(renderer_command.time, "sleep"),
                    patch.object(renderer_command, "join_renderer") as join,
                    patch.object(renderer_command, "write_renderer_output") as output,
                ):
                    renderer_command.DTCommand.command(self.shell, flags)

                shutdown_event = join.call_args.args[3]
                self.assertIsNotNone(shutdown_event)
                self.assertTrue(shutdown_event.is_set())
                lines = [call("session snapshot"), call(shutdown)]
                self.assertEqual(recording.observe_renderer_line.call_args_list, lines)
                self.assertEqual(
                    output.call_args_list,
                    [call("session snapshot\n"), call(shutdown)] if verbosity else [],
                )

    def test_delegated_exit_reports_only_unexpected_failures_and_cleans_up(self):
        flags = ["--standalone", "--sandbox"]
        engine = self.shell.include.matrix.engine.run.make_engine.return_value
        with (
            patch.object(renderer_command.DTCommand, "parser", self.parser),
            patch.object(renderer_command, "should_run_host_renderer_only", return_value=False),
            patch.object(renderer_command, "should_delegate_matrix_run", return_value=True),
            patch.object(renderer_command, "resolve_delegated_engine_host", return_value=None),
            patch.object(renderer_command, "delegate_matrix_run_to_host", side_effect=[130, 1]),
            patch.object(renderer_command.dtslogger, "error") as error,
        ):
            renderer_command.DTCommand.command(self.shell, flags)

            error.assert_not_called()
            engine.stop.assert_called_once()

            renderer_command.DTCommand.command(self.shell, flags)

            error.assert_called_once_with("Host-side 'dts matrix run' exited with code 1.")
            self.assertEqual(engine.stop.call_count, 2)
