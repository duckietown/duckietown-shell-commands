import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from utils import duckiematrix_unity_launcher as unity


class UnityDevelopmentTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.project = self.directory / "Duckiematrix checkout"
        version = self.project / unity.PROJECT_VERSION
        version.parent.mkdir(parents=True)
        version.write_text("m_EditorVersion: 2022.3.62f2\n", encoding="utf-8")
        (self.project / ".gitignore").write_text("/Builds/\n/Logs/\n/Release/\n", encoding="utf-8")
        self.git("init", "--quiet", "--template=")
        self.git("add", ".")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--no-gpg-sign", "--quiet", "-m", "Fixture",
        )
        self.commit = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.project, text=True, capture_output=True, check=True,
        ).stdout.strip()

    def release_status(self, env):
        return subprocess.check_output(
            [env[unity.RELEASE_PYTHON_ENV], "-I", env[unity.RELEASE_LAUNCHER_ENV], "--release-status"],
            cwd=self.project, env=env, text=True,
        )

    def test_resolves_the_pinned_unity_on_each_operating_system(self):
        version = "2022.3.62f2"
        for system, expected in (
            ("Darwin", Path(f"/Applications/Unity/Hub/Editor/{version}/Unity.app/Contents/MacOS/Unity")),
            ("Linux", self.directory / f"Unity/Hub/Editor/{version}/Editor/Unity"),
            ("Windows", self.directory / f"Unity/Hub/Editor/{version}/Editor/Unity.exe"),
        ):
            with (
                self.subTest(system=system),
                patch.object(unity.platform, "system", return_value=system),
                patch.object(Path, "home", return_value=self.directory),
                patch.dict(os.environ, {"ProgramFiles": str(self.directory)}),
            ):
                self.assertEqual(unity._hub_editor(version), expected)

    def test_editor_override_must_report_the_pinned_version(self):
        editor = self.directory / "Unity custom"
        editor.touch()
        editor.chmod(0o700)
        with (
            patch.dict(os.environ, {unity.UNITY_EDITOR_ENV: str(editor)}),
            patch.object(unity.os, "access", return_value=True),
            patch.object(unity.subprocess, "run") as launch,
        ):
            launch.return_value = subprocess.CompletedProcess([], 0, "2022.3.62f20\n", "")
            with self.assertRaisesRegex(unity.UnityDevelopmentError, "did not report pinned Unity version"):
                unity._unity_editor(self.project)
            launch.return_value = subprocess.CompletedProcess([], 0, "2022.3.62f2\n", "")
            self.assertEqual(unity._unity_editor(self.project), editor)
            self.assertEqual(launch.call_args.args[0], [str(editor), "-version"])

    def test_checks_dirty_source_and_requires_a_new_edit_mode_report(self):
        def run_editor(args, project):
            self.assertEqual(project, self.project)
            self.assertIn("EditMode", args)
            self.assertNotIn("-quit", args)
            results = Path(args[args.index("-testResults") + 1])
            results.write_text('<test-run result="Passed" total="1" failed="0" />', encoding="utf-8")
            return 0

        (self.project / "edited.cs").touch()
        options = unity.parse_unity_arguments("check", [])
        with (
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", side_effect=run_editor) as launch,
        ):
            self.assertEqual(unity.run_unity_development(self.project, options), 0)
            launch.side_effect = None
            launch.return_value = 0
            with self.assertRaisesRegex(unity.UnityDevelopmentError, "No readable Edit Mode result"):
                unity.run_unity_development(self.project, options)

    def test_release_refuses_dirty_checkout_but_preview_does_not(self):
        (self.project / "edited.cs").touch()
        release = unity.parse_unity_arguments("build", ["--target", "linux"])
        preview = unity.parse_unity_arguments("build", ["--target", "linux", "--preview"])
        with (
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", return_value=7) as launch,
        ):
            with self.assertRaisesRegex(unity.UnityDevelopmentError, "is dirty"):
                unity.run_unity_development(self.project, release)
            launch.assert_not_called()
            self.assertEqual(unity.run_unity_development(self.project, preview), 7)

    def test_release_checks_legacy_and_lfs_assets_without_host_lfs(self):
        legacy = self.project / "legacy model.fbx"
        legacy_contents = b"legacy Git blob"
        legacy.write_bytes(legacy_contents)
        hydrated = self.project / "LFS model.fbx"
        lfs_contents = b"hydrated asset contents"
        hydrated.write_text(
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{hashlib.sha256(lfs_contents).hexdigest()}\n"
            f"size {len(lfs_contents)}\n",
            encoding="ascii", newline="\n",
        )
        self.git("add", legacy.name, hydrated.name)
        (self.project / ".gitattributes").write_text("*.fbx filter=lfs -text\n", encoding="ascii")
        self.git("add", ".gitattributes")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--no-gpg-sign", "--quiet", "-m", "Mixed LFS fixture",
        )
        hydrated.write_bytes(lfs_contents)

        def run_editor(_args, project, *, env):
            self.assertEqual(self.release_status(env), "")
            return 7

        release = unity.parse_unity_arguments("build", ["--target", "linux"])
        with (
            patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}),
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", side_effect=run_editor) as launch,
        ):
            self.assertIn(hydrated.name, self.git("status", "--porcelain"))
            self.assertEqual(unity.run_unity_development(self.project, release), 7)
            for path, contents in ((legacy, legacy_contents), (hydrated, lfs_contents)):
                with self.subTest(path=path.name):
                    path.write_bytes(b"X" + contents[1:])
                    with self.assertRaisesRegex(unity.UnityDevelopmentError, "is dirty"):
                        unity.run_unity_development(self.project, release)
                    path.write_bytes(contents)
            launch.assert_called_once()

    def test_release_ignores_only_editor_settings_written_after_launch(self):
        settings = self.project / ".vscode/settings.json"
        settings.parent.mkdir()
        settings.write_text("{}", encoding="ascii")
        self.git("add", ".vscode/settings.json")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--no-gpg-sign", "--quiet", "-m", "Editor settings fixture",
        )
        launcher = self.directory / "DTS commands" / Path(unity.__file__).name
        launcher.parent.mkdir()
        shutil.copyfile(unity.__file__, launcher)

        def run_editor(_args, project, *, env):
            self.assertEqual(env[unity.RELEASE_LAUNCHER_ENV], str(launcher))
            settings.write_text('{"dotnet.defaultSolution": "generated.sln"}', encoding="ascii")
            self.assertEqual(self.release_status(env), "")
            (project / unity.PROJECT_VERSION).write_text("changed project version", encoding="ascii")
            self.assertIn(unity.PROJECT_VERSION.as_posix(), self.release_status(env))
            return 7

        release = unity.parse_unity_arguments("build", ["--target", "linux"])
        with (
            patch.object(unity, "__file__", str(launcher)),
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", side_effect=run_editor) as launch,
        ):
            settings.write_text('{"preexisting": true}', encoding="ascii")
            with self.assertRaisesRegex(unity.UnityDevelopmentError, "is dirty"):
                unity.run_unity_development(self.project, release)
            launch.assert_not_called()
            settings.write_text("{}", encoding="ascii")
            self.assertEqual(unity.run_unity_development(self.project, release), 7)

    def test_build_options_and_output_layout_on_each_target(self):
        cases = (
            (
                ["--target", "macos", "--architecture", "arm64", "--xcode-project"],
                "OSXUniversal", "StandaloneOSX", "Builds/macos",
                "duckiematrix-xcode/Example.xcodeproj/project.pbxproj",
                {"architecture": "arm64", "xcode_project": True},
            ),
            (
                ["--target", "linux", "--compression", "lz4hc"],
                "Linux64", "StandaloneLinux64", "Release/linux", "duckiematrix.x86_64",
                {"compression": "lz4hc"},
            ),
            (
                ["--target", "windows", "--architecture", "x86", "--copy-pdb-files"],
                "Win", "StandaloneWindows", "Release/windows", "Duckiematrix.exe",
                {"architecture": "x86", "copy_pdb_files": True},
            ),
            (
                [
                    "--target", "webgl", "--development", "--autoconnect-profiler", "--deep-profiling",
                    "--webgl-texture-compression", "astc", "--webgl-code-optimization", "disk-size-lto",
                    "--max-texture-size", "512", "--texture-import-compression", "fast",
                ],
                "WebGL", "WebGL", "Builds/webgl", "duckiematrix/index.html",
                {
                    "development": True, "autoconnect_profiler": True, "deep_profiling": True,
                    "webgl_texture_compression": "ASTC", "webgl_code_optimization": "DiskSizeLTO",
                    "max_texture_size": 512, "texture_import_compression": "ForceFastCompressor",
                },
            ),
        )

        def check_target(flags, cli_target, build_target, output, marker, expected):
            def run_editor(args, project, *, env):
                self.assertEqual(args[args.index("-buildTarget") + 1], cli_target)
                self.assertNotIn("-nographics", args)
                if cli_target == "WebGL":
                    self.assertNotIn("-standaloneBuildSubtarget", args)
                else:
                    self.assertEqual(args[args.index("-standaloneBuildSubtarget") + 1], "Player")
                settings = json.loads(args[args.index("-dtsBuildSettings") + 1])
                self.assertEqual(settings["target"], build_target)
                self.assertEqual(settings["preview"], output.startswith("Builds/"))
                self.assertEqual({key: settings[key] for key in expected}, expected)
                player = project / output / marker
                player.parent.mkdir(parents=True)
                player.touch()
                if settings["copy_pdb_files"]:
                    (player.parent / "UnityPlayer.pdb").touch()
                (project / output / "Duckiematrix.json").write_text(
                    json.dumps({
                        "version": "1.0.0",
                        "target": {"operating_system_family": flags[1]},
                        "build": {"sha": self.commit},
                    }),
                    encoding="utf-8",
                )
                return 0

            with (
                self.subTest(target=build_target),
                patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
                patch.object(unity, "_run_unity", side_effect=run_editor) as launch,
            ):
                options = unity.parse_unity_arguments("build", flags)
                self.assertEqual(unity.run_unity_development(self.project, options), 0)
                launch.side_effect = None
                launch.return_value = 0
                with self.assertRaisesRegex(unity.UnityDevelopmentError, "did not produce a new"):
                    unity.run_unity_development(self.project, options)

        for case in cases:
            check_target(*case)

    def test_custom_build_root_keeps_release_path_and_revision_checks(self):
        scratch = self.project / "Logs/dts-unity-output"
        scratch.mkdir(parents=True)

        def run_editor(args, project, *, env):
            self.assertEqual(project, self.project)
            self.assertEqual(env[unity.RELEASE_PYTHON_ENV], sys.executable)
            settings = json.loads(args[args.index("-dtsBuildSettings") + 1])
            self.assertEqual(settings["output_root"], str(scratch))
            self.assertFalse(settings["preview"])
            release = scratch / "Release/linux"
            release.mkdir(parents=True)
            (release / "duckiematrix.x86_64").touch()
            (release / "Duckiematrix.json").write_text(
                json.dumps({
                    "version": "1.0.0",
                    "target": {"operating_system_family": "linux"},
                    "build": {"sha": self.commit},
                }),
                encoding="utf-8",
            )
            return 0

        options = unity.parse_unity_arguments(
            "build", ["--target", "linux", "--build-output-root", str(scratch)],
        )
        with (
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", side_effect=run_editor),
        ):
            self.assertEqual(unity.run_unity_development(self.project, options), 0)

        self.assertFalse((self.project / "Release/linux").exists())

    def test_rejects_fresh_output_from_the_wrong_commit(self):
        def run_editor(_args, project, *, env):
            release = project / "Release" / "linux"
            release.mkdir(parents=True)
            (release / "duckiematrix.x86_64").touch()
            (release / "Duckiematrix.json").write_text(
                '{"version":"1.0.0","target":{"operating_system_family":"linux"},"build":{"sha":null}}',
                encoding="utf-8",
            )
            return 0

        options = unity.parse_unity_arguments("build", ["--target", "linux"])
        with (
            patch.object(unity, "_unity_editor", return_value=Path(sys.executable)),
            patch.object(unity, "_run_unity", side_effect=run_editor),
            self.assertRaisesRegex(unity.UnityDevelopmentError, "does not describe the requested linux build"),
        ):
            unity.run_unity_development(self.project, options)

    def test_launcher_rejects_raw_editor_arguments(self):
        script = Path(unity.__file__).resolve()
        result = subprocess.run(
            [sys.executable, "-I", str(script), "build", "--target", "linux", "-projectPath", "/other"],
            cwd=self.project, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unrecognized arguments", result.stderr)
