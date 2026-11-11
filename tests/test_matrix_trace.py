import os
import signal
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from utils import matrix_trace as trace


class MatrixTraceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_trace_limits_accept_boundaries_and_choose_a_rolling_window(self):
        self.assertEqual(trace.trace_limits(1, None), (1, 1))
        self.assertEqual(trace.trace_limits(300, 60), (300, 60))
        self.assertEqual(trace.trace_limits(4, None), (4, 4))
        self.assertEqual(trace.trace_limits(30, None), (30, 10))
        self.assertEqual(trace.trace_limits(-1, None), (-1, 10))
        self.assertEqual(trace.trace_limits(-1, -1), (-1, -1))

    def test_trace_limits_reject_invalid_duration_and_window(self):
        for duration, window, error in (
            (0, None, "--trace-duration"),
            (301, None, "--trace-duration"),
            (30, 0, "--trace-window"),
            (-1, 61, "--trace-window"),
            (4, 5, "cannot exceed"),
        ):
            with self.subTest(duration=duration, window=window), self.assertRaisesRegex(ValueError, error):
                trace.trace_limits(duration, window)

    def test_record_command_attaches_to_renderer_with_distinct_duration_and_window(self):
        output = self.root / "capture.trace"
        self.assertEqual(
            trace.build_trace_command("xctrace", 42, output, 14, 10),
            [
                "xctrace", "record", "--template", "Metal System Trace",
                "--instrument", "Time Profiler", "--no-prompt", "--output",
                str(output), "--time-limit", "14s", "--window", "10s",
                "--attach", "42",
            ],
        )

    def test_full_capture_omits_rolling_window_and_uses_supplied_template(self):
        output = self.root / "capture.trace"
        template = self.root / "custom.tracetemplate"
        options = self.root / "options.json"
        for duration, window, time_limit in ((14, 14, ["--time-limit", "14s"]), (-1, -1, [])):
            with self.subTest(duration=duration):
                self.assertEqual(
                    trace.build_trace_command(
                        "xctrace", 42, output, duration, window,
                        template=str(template), recording_options=options,
                    ),
                    [
                        "xctrace", "record", "--template", str(template),
                        "--no-prompt", "--output", str(output),
                        "--recording-options", str(options), *time_limit, "--attach", "42",
                    ],
                )

    def test_export_selects_unique_supported_cpu_and_metal_tables(self):
        toc = self.root / "toc.xml"
        toc.write_text(
            '<trace-toc><run number="2"><data>'
            '<table schema="time-profile"/><table schema="unsupported"/>'
            '<table schema="metal-gpu-intervals"/><table schema="time-profile"/>'
            '</data></run></trace-toc>',
            encoding="utf-8",
        )
        self.assertEqual(
            trace.select_trace_export_tables(toc),
            (
                "2", ["metal-gpu-intervals", "time-profile"],
                ["metal-gpu-intervals", "time-profile", "unsupported"],
            ),
        )

    def test_export_rejects_multiple_runs_and_empty_table_selection(self):
        toc = self.root / "toc.xml"
        for xml, message in (
            ('<run number="1"/><run number="2"/>', "exactly one recorded run"),
            ('<run number="1"><data><table schema="unknown"/></data></run>', "no supported"),
        ):
            with self.subTest(xml=xml):
                toc.write_text(f"<trace-toc>{xml}</trace-toc>", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    trace.select_trace_export_tables(toc)

    def test_output_path_expands_home_and_refuses_existing_recording_or_export(self):
        output = self.root / "new" / "capture.trace"
        with patch.object(Path, "home", return_value=self.root):
            default_output = trace.resolve_trace_output()
        self.assertEqual(default_output.parent, self.root / ".duckietown/duckiematrix/traces")
        self.assertEqual(default_output.suffix, ".trace")
        with patch.dict(os.environ, HOME=str(self.root)):
            self.assertEqual(trace.resolve_trace_output("~/new/capture.trace"), output)
        self.assertTrue(output.parent.is_dir())
        with self.assertRaisesRegex(ValueError, "must end in .trace"):
            trace.resolve_trace_output(str(output.with_suffix(".xml")))
        for existing in (output, output.with_suffix(".trace-export")):
            with self.subTest(existing=existing):
                existing.mkdir()
                with self.assertRaises(FileExistsError):
                    trace.resolve_trace_output(str(output), export=True)
                existing.rmdir()

    def make_staged_recording(self):
        queue = self.root / "requests"
        request = "1" * 32
        staging = queue / f"{request}.trace-artifacts"
        source = staging / "renderer.trace"
        source.mkdir(parents=True)
        (source / "recording").write_bytes(b"recorded trace")
        export = staging / "renderer.trace-export"
        export.mkdir()
        (export / "events.xml").write_bytes(b"<events/>")
        return queue, request, staging

    def test_delegated_collection_waits_for_completion_and_copies_both_artifacts(self):
        queue, request, staging = self.make_staged_recording()
        output = self.root / "local.trace"
        self.assertFalse(trace.collect_delegated_trace(queue, request, output, export=True))
        self.assertFalse(output.exists())

        (staging / "complete").touch()
        self.assertTrue(trace.collect_delegated_trace(queue, request, output, export=True))
        self.assertEqual((output / "recording").read_bytes(), b"recorded trace")
        self.assertEqual((output.with_suffix(".trace-export") / "events.xml").read_bytes(), b"<events/>")
        self.assertFalse(staging.exists())

    def test_delegated_collection_leaves_staging_intact_on_links_or_output_collision(self):
        queue, request, staging = self.make_staged_recording()
        (staging / "complete").touch()
        output = self.root / "local.trace"
        link = staging / "renderer.trace" / "link"
        link.symlink_to(staging / "renderer.trace-export" / "events.xml")
        with self.assertRaisesRegex(ValueError, "cannot contain links"):
            trace.collect_delegated_trace(queue, request, output, export=True)
        self.assertFalse(output.exists())
        self.assertTrue(link.is_symlink())

        link.unlink()
        existing_export = output.with_suffix(".trace-export")
        existing_export.mkdir()
        (existing_export / "existing").write_bytes(b"keep this")
        with self.assertRaises(FileExistsError):
            trace.collect_delegated_trace(queue, request, output, export=True)
        self.assertFalse(output.exists())
        self.assertTrue((staging / "complete").is_file())
        self.assertEqual((existing_export / "existing").read_bytes(), b"keep this")

    def test_recording_owns_its_sigint_instead_of_inheriting_the_terminal_signal(self):
        output = self.root / "local.trace"
        output.mkdir()
        (output / "recording").write_bytes(b"finalized trace")
        recorder = Mock()
        recorder.poll.side_effect = [None, 130]
        recorder.wait.return_value = 130
        with (
            patch.object(trace, "find_xctrace", return_value=("xctrace", {})),
            patch.object(trace.subprocess, "Popen", return_value=recorder) as launch,
            patch.dict(os.environ, {trace.TRACE_OUTPUT_ENV: ""}),
        ):
            recording = trace.RendererTrace(output, -1, 10)
            recording.start(42)
            recording.request_stop()
            recorder.send_signal.assert_called_once_with(signal.SIGINT)
            recording.finish()

        self.assertTrue(launch.call_args.kwargs.get("start_new_session"))
        recorder.send_signal.assert_called_once_with(signal.SIGINT)
        recorder.kill.assert_not_called()

    def test_recorder_is_signaled_before_the_bounded_wait_and_killed_on_timeout(self):
        recorder = Mock()
        recorder.poll.return_value = None
        recorder.wait.side_effect = [subprocess.TimeoutExpired("xctrace", 120), -9]
        with (
            patch.object(trace, "find_xctrace", return_value=("xctrace", {})),
            patch.object(trace.subprocess, "Popen", return_value=recorder),
        ):
            recording = trace.RendererTrace(self.root / "local.trace", -1, 10)
            recording.start(42)
            with self.assertRaisesRegex(RuntimeError, "could not finalize"):
                recording.finish()

        calls = recorder.method_calls
        self.assertLess(
            calls.index(call.send_signal(signal.SIGINT)),
            calls.index(call.wait(timeout=120)),
        )
        recorder.kill.assert_called_once()
