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
        self.script = self.project / unity.UNITY_DEVEL_SCRIPT
        self.script.parent.mkdir()
        self.script.touch()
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
                    [sys.executable, "-I", str(self.script), "check"], cwd=self.project, check=False,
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
