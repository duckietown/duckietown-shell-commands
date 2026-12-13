import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from utils import duckiematrix_unity_utils as unity
from utils import host_runner


class MatrixUnityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name).resolve()
        self.project = directory / "Duckiematrix checkout"
        version_file = self.project / unity.PROJECT_VERSION
        version_file.parent.mkdir(parents=True)
        version_file.write_text("m_EditorVersion: 2022.3.62f2\n", encoding="utf-8")
        (self.project / ".gitignore").write_text("/Logs/\n/Release/\n", encoding="utf-8")
        self.git("init", "--quiet", "--template=")
        self.git("add", ".")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--no-gpg-sign", "--quiet", "-m", "Fixture",
        )
        self.commit = self.git("rev-parse", "HEAD")

        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.project)

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.project, text=True, capture_output=True, check=True
        ).stdout.strip()

    def test_delegates_options_with_a_live_marker_and_propagates_host_exit_code(self):
        probe = None

        def delegate_command(operation, args, *, cwd):
            nonlocal probe
            self.assertEqual(operation, ("matrix", "devel", "build"))
            self.assertEqual(cwd, str(self.project))
            self.assertEqual(args[:3], ["--expected-commit", self.commit, "--workspace-probe"])
            self.assertEqual(args[4:], ["--target", "linux", "--compression", "lz4hc"])
            probe = self.project / "Logs" / args[3]
            self.assertTrue(probe.is_dir())
            return 7

        with (
            patch.object(unity, "should_delegate_to_host", return_value=True),
            patch.object(unity, "delegate_command_to_host", side_effect=delegate_command),
            self.assertRaises(SystemExit) as failure,
        ):
            unity.run_unity_development("build", ["--target", "linux", "--compression", "lz4hc"])
        self.assertEqual(failure.exception.code, 7)
        assert probe is not None
        self.assertFalse(probe.exists())

    def test_runs_locally_without_a_runner_or_when_forced(self):
        for configured, flags in ((False, []), (True, ["--local"])):
            with (
                self.subTest(configured=configured),
                patch.object(unity, "should_delegate_to_host", return_value=configured),
                patch.object(unity, "delegate_command_to_host") as delegate,
                patch.object(unity.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as launch,
            ):
                unity.run_unity_development("check", flags)
                launch.assert_called_once_with(
                    [sys.executable, "-I", str(unity.UNITY_DEVEL_SCRIPT), "check"], cwd=self.project, check=False,
                )
                delegate.assert_not_called()

    def test_incompatible_options_do_not_launch_or_delegate(self):
        with (
            patch.object(unity, "delegate_command_to_host") as delegate,
            patch.object(unity.subprocess, "run") as launch,
            self.assertRaises(SystemExit) as failure,
        ):
            unity.run_unity_development("build", ["--target", "webgl", "--architecture", "arm64"])
        self.assertEqual(failure.exception.code, 2)
        delegate.assert_not_called()
        launch.assert_not_called()

    def test_delegated_build_puts_the_entire_build_at_the_callers_path(self):
        destination = self.project.parent / "artifacts" / "macOS build"
        default = self.project / "Builds/macos"
        default.mkdir(parents=True)
        (default / "Duckiematrix.json").write_text("default", encoding="utf-8")

        def delegate_command(operation, args, *, cwd):
            self.assertEqual(operation, ("matrix", "devel", "build"))
            self.assertEqual(cwd, str(self.project))
            self.assertEqual(args[4:], ["--build-to-probe", "--target", "macos", "--preview"])
            build = self.project / "Logs" / args[3] / "Builds/macos"
            player = build / "duckiematrix.app/Contents/Info.plist"
            player.parent.mkdir(parents=True)
            player.touch()
            (build / "Duckiematrix.json").write_text("new build", encoding="utf-8")
            return 0

        with (
            patch.object(unity, "should_delegate_to_host", return_value=True),
            patch.object(unity, "delegate_command_to_host", side_effect=delegate_command),
        ):
            unity.run_unity_development(
                "build", ["--target", "macos", "--output", "../artifacts/macOS build", "--preview"],
            )

        self.assertTrue((destination / "duckiematrix.app/Contents/Info.plist").is_file())
        self.assertEqual((destination / "Duckiematrix.json").read_text(encoding="utf-8"), "new build")
        self.assertEqual((default / "Duckiematrix.json").read_text(encoding="utf-8"), "default")
        self.assertEqual(list((self.project / "Logs").iterdir()), [])

    def test_host_destination_is_forwarded_without_interpreting_it_in_the_container(self):
        destination = r"C:\Renderer builds\DTSW-test"

        def delegate_command(operation, args, *, cwd, write_output=None):
            self.assertEqual(operation, ("matrix", "devel", "build"))
            self.assertEqual(cwd, str(self.project))
            self.assertTrue((self.project / "Logs" / args[3]).is_dir())
            if write_output is not None:
                self.assertEqual(args[4:], [f"--probe-host-output={destination}"])
                write_output("new\r\n")
            else:
                self.assertEqual(
                    args[4:], [f"--host-output={destination}", "--target", "windows", "--preview"],
                )
            return 0

        with (
            patch.object(unity, "should_delegate_to_host", return_value=True),
            patch.object(unity, "delegate_command_to_host", side_effect=delegate_command) as delegate,
            patch.object(unity, "_prepare_build_output") as prepare,
            patch.object(unity, "ask_confirmation") as confirm,
        ):
            for output in (["--host-output", destination], [f"--host-output={destination}"]):
                unity.run_unity_development("build", ["--target", "windows", *output, "--preview"])
            self.assertEqual(delegate.call_count, 4)
            prepare.assert_not_called()
            confirm.assert_not_called()
        self.assertEqual(list((self.project / "Logs").iterdir()), [])

    def test_existing_host_build_sends_the_confirmed_directory_state_before_building(self):
        destination = "/host/releases/previous build"
        state = "a" * 64

        def delegate_command(operation, args, *, cwd, write_output=None):
            if write_output is not None:
                self.assertEqual(args[4:], [f"--probe-host-output={destination}"])
                write_output(state[:32])
                write_output(state[32:] + "\r\n")
            else:
                confirm.assert_called_once_with(f"Replace the existing directory and all its contents at {destination}")
                self.assertEqual(args[4:], [
                    f"--host-output={destination}", f"--replace-host-output={state}", "--target", "macos",
                ])
            return 0

        with (
            patch.object(unity, "should_delegate_to_host", return_value=True),
            patch.object(unity, "delegate_command_to_host", side_effect=delegate_command) as delegate,
            patch.object(unity.sys.stdin, "isatty", return_value=True),
            patch.object(unity, "ask_confirmation", return_value=True) as confirm,
        ):
            unity.run_unity_development("build", ["--target", "macos", "--host-output", destination])
            self.assertEqual(delegate.call_count, 2)
            self.assertEqual(delegate.call_args_list[0].args[1][:4], delegate.call_args_list[1].args[1][:4])

    def test_host_destination_is_not_replaced_without_confirmation(self):
        def probe_host_output(operation, args, *, cwd, write_output):
            write_output("a" * 64 + "\n")
            return 0

        for terminal in (True, False):
            with (
                self.subTest(terminal=terminal),
                patch.object(unity, "should_delegate_to_host", return_value=True),
                patch.object(unity, "delegate_command_to_host", side_effect=probe_host_output) as delegate,
                patch.object(unity.sys.stdin, "isatty", return_value=terminal),
                patch.object(unity, "ask_confirmation", return_value=False) as confirm,
                patch.object(unity.dtslogger, "error") as log,
                self.assertRaises(SystemExit) as failure,
            ):
                unity.run_unity_development("build", ["--target", "macos", "--host-output", "/host/releases/build"])
            self.assertEqual(failure.exception.code, 1)
            delegate.assert_called_once()
            self.assertEqual(confirm.call_count, int(terminal))
            self.assertIn("Build canceled" if terminal else "requires confirmation in a terminal", log.call_args.args[0])

    def test_host_output_requires_an_explicit_destination_and_delegation(self):
        destination = ["--host-output", "/host/build"]
        for configured, flags in (
            (True, ["--host-output"]),
            (True, ["--host-output="]),
            (False, destination),
            (True, [*destination, "--local"]),
            (True, [*destination, "--output", "/container/build"]),
        ):
            with (
                self.subTest(configured=configured, flags=flags),
                patch.object(unity, "should_delegate_to_host", return_value=configured),
                patch.object(unity, "_run_local_unity") as launch,
                patch.object(unity, "delegate_command_to_host") as delegate,
                self.assertRaises(SystemExit) as failure,
            ):
                unity.run_unity_development("build", ["--target", "macos", *flags])
            self.assertEqual(failure.exception.code, 2)
            launch.assert_not_called()
            delegate.assert_not_called()

    def test_existing_build_is_kept_until_replacement_is_confirmed_and_succeeds(self):
        destination = self.project.parent / "previous build"
        destination.mkdir()
        (destination / "Duckiematrix.json").write_text("old", encoding="utf-8")
        (destination / "old player").touch()
        flags = ["--local", "--target", "linux", f"--output={destination}"]

        def run_local(args, *, cwd, check):
            self.assertEqual(cwd, self.project)
            self.assertFalse(check)
            self.assertEqual(args[4:-2], ["--target", "linux"])
            self.assertEqual(args[-2], "--build-output-root")
            build = Path(args[-1]) / "Release/linux"
            build.mkdir(parents=True)
            (build / "Duckiematrix.json").write_text("new", encoding="utf-8")
            return subprocess.CompletedProcess(args, 0)

        with (
            patch.object(unity.sys.stdin, "isatty", return_value=True),
            patch.object(unity, "ask_confirmation", return_value=False) as confirm,
            patch.object(unity.subprocess, "run") as launch,
        ):
            with self.assertRaises(SystemExit) as canceled:
                unity.run_unity_development("build", flags)
            self.assertEqual(canceled.exception.code, 1)
            confirm.assert_called_once()
            launch.assert_not_called()

            confirm.return_value = True
            launch.return_value = subprocess.CompletedProcess([], 7)
            with self.assertRaises(SystemExit) as failed:
                unity.run_unity_development("build", flags)
            self.assertEqual(failed.exception.code, 7)
            self.assertTrue((destination / "old player").is_file())
            self.assertEqual((destination / "Duckiematrix.json").read_text(encoding="utf-8"), "old")

            launch.side_effect = run_local
            unity.run_unity_development("build", flags)

        self.assertEqual((destination / "Duckiematrix.json").read_text(encoding="utf-8"), "new")
        self.assertFalse((destination / "old player").exists())
        self.assertFalse((self.project / "Release/linux").exists())

    def test_output_does_not_replace_unrelated_directories_or_prompt_without_a_terminal(self):
        destination = self.project.parent / "existing"
        destination.mkdir()
        (destination / "unrelated.txt").touch()
        flags = ["--local", "--target", "linux", "--output", str(destination)]
        with (
            patch.object(unity.sys.stdin, "isatty", return_value=False),
            patch.object(unity, "ask_confirmation") as confirm,
            patch.object(unity.subprocess, "run") as launch,
            patch.object(unity.dtslogger, "error") as log,
        ):
            with self.assertRaises(SystemExit):
                unity.run_unity_development("build", flags)
            self.assertIn("Refusing to replace", log.call_args.args[0])

            (destination / "unrelated.txt").unlink()
            with self.assertRaises(SystemExit):
                unity.run_unity_development("build", flags)
            self.assertIn("requires confirmation in a terminal", log.call_args.args[0])
            confirm.assert_not_called()
            launch.assert_not_called()

    def test_native_host_runner_cannot_set_a_caller_destination(self):
        with (
            patch.dict(os.environ, {host_runner.HOST_RUNNER_ACTIVE_ENV: "1"}),
            patch.object(unity.subprocess, "run") as launch,
            self.assertRaises(SystemExit) as failure,
        ):
            unity.run_unity_development("build", ["--target", "linux", "--output", "../host-destination"])
        self.assertEqual(failure.exception.code, 1)
        self.assertFalse((self.project.parent / "host-destination").exists())
        launch.assert_not_called()

    def test_only_unity_commands_keep_paths_outside_the_workspace_root(self):
        with (
            patch.object(host_runner, "_normalize_host_delegated_cwd", return_value="/fallback"),
            patch.object(host_runner, "_resolve_host_runner_requests_dir", return_value=("/unused", 1.0)),
            patch.object(host_runner, "_delegate_command_via_requests_dir", return_value=0) as run,
        ):
            for command in (("matrix", "devel", "check"), ("matrix", "devel", "build"), ("matrix", "run")):
                with self.subTest(command=command):
                    host_runner.delegate_command_to_host(command, [], cwd=str(self.project))
                    expected = str(self.project) if command[1] == "devel" else "/fallback"
                    self.assertEqual(run.call_args.args[1]["cwd"], expected)
