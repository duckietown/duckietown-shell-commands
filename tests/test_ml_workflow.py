import json
import os
import sys
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from csv import reader
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from dockertown import Container

from ml._runtime import _REALTIME_EXTRA, _REQUIREMENTS, _SIMULATION_EXTRA, _bin, run_native
from ml._viewer import view
from ml._workflow import run_workflow
from ml.runs.command import DTCommand as RunsCommand
from ml.smoke._probe import DEVICE_UNAVAILABLE
from utils import host_runner

_VIEWER_URL = "http://127.0.0.1:12345/app/#0123456789abcdef0123456789abcdef"


def _create_test_venv(venv: Path) -> int:
    python = _bin(venv, "python")
    python.parent.mkdir(parents=True)
    python.touch()
    return 0


class MlWorkflowTests(TestCase):
    def test_benchmark_viewer_keeps_stdout_and_opens_a_threshold_miss(self):
        snapshot = {"schema_version": 1, "runs": [[{"mean_improvement": -1}]], "training_seeds": [7]}

        def native(job, device, *, workload_args, **kwargs):
            self.assertIs(kwargs["stdout"], sys.stderr)
            self.assertTrue(kwargs["verbose"])
            self.assertEqual(workload_args[:-2], ["--multi-seed"])
            self.assertEqual(workload_args[-2], "--output")
            Path(workload_args[-1]).write_text(json.dumps(snapshot))
            return 1

        def show(report, options):
            self.assertEqual(json.loads(report.read_text()), snapshot)
            self.assertTrue(options.on_top)
            self.assertTrue(options.verbose)
            print("Viewer diagnostics")

        with (
            patch("ml._workflow.run_native", side_effect=native),
            patch("ml._viewer.show_artifact", side_effect=show) as viewer,
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
            self.assertRaises(SystemExit) as stopped,
        ):
            run_workflow("benchmark", "", ["--multi-seed", "--viewer", "--on-top", "-vv", "--output", "-"])
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(json.loads(stdout.getvalue()), snapshot)
        self.assertIn("Viewer diagnostics", stderr.getvalue())
        viewer.assert_called_once()

    def test_delegated_benchmark_viewer_saves_the_stream_on_the_caller(self):
        snapshot = {"schema_version": 2, "pairs": [{"cpu": [], "accelerator": []}]}

        def delegate(command, args, *, cwd, write_output):
            self.assertEqual(command, ["ml", "benchmark"])
            self.assertEqual(args, ["--compare", "--device", "mps", "--output", "-"])
            write_output(json.dumps(snapshot) + "\n")
            return 17

        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.host_runner_delegated_cwd", return_value="/workspace"),
            patch("ml._workflow.delegate_command_to_host", side_effect=delegate),
            patch("ml._viewer.show_artifact") as viewer,
            self.assertRaises(SystemExit) as stopped,
        ):
            output = Path(directory) / "results.json"
            try:
                run_workflow("benchmark", "", ["--compare", "--device", "mps", "--viewer", "--output", str(output)])
            finally:
                self.assertEqual(json.loads(output.read_text()), snapshot)
        self.assertEqual(stopped.exception.code, 17)
        viewer.assert_called_once()

    def test_viewer_workload_stays_local_and_retains_its_status(self):
        with (
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._viewer.should_delegate_to_host", return_value=True),
            patch("ml._viewer.get_current_dts_cli_options", return_value=["--profile", "ente"]),
            patch("ml._viewer.host_delegated_viewer_cwd", return_value="/workspace"),
            patch("ml._viewer._backend", return_value=nullcontext(_VIEWER_URL)) as backend,
            patch("ml._viewer.delegate_command_to_host", return_value=0) as frontend,
            patch("ml._workflow.run_native", return_value=13) as native,
            self.assertRaises(SystemExit) as stopped,
        ):
            run_workflow("execute", "", [
                "ppo", "--run", "lane", "--viewer", "--fullscreen", "--on-top",
                "--enable-hardware-acceleration", "--no-pull", "--verbose", "--os-family", "macos",
            ])
        self.assertEqual(stopped.exception.code, 13)
        session = backend.call_args.args[0]
        self.assertFalse(session.exists())
        backend.assert_called_once_with(session, "live", no_pull=True, verbose=True)
        frontend.assert_called_once_with(
            ["--profile", "ente", "ml", "view"],
            [
                "--frontend", "--no-wait", "--fullscreen", "--on-top",
                "--enable-hardware-acceleration", "--verbose", "--os-family", "macos",
            ],
            cwd="/workspace",
            forwarded_env={"HOST_DTS_HOST_RUNNER_FRONTEND_URL": _VIEWER_URL},
            write_output=sys.stderr.write,
        )
        self.assertEqual(native.call_args.kwargs["workload_args"], [
            "--run", "lane", "--inspector-dir", str(session),
        ])

    def test_view_launches_the_native_window_locally_with_viewer_options(self):
        with (
            TemporaryDirectory() as directory,
            patch("ml._viewer.should_delegate_to_host", return_value=True),
            patch("ml._viewer.delegate_command_to_host") as delegate,
            patch("ml._viewer._backend", return_value=nullcontext(_VIEWER_URL)) as backend,
            patch("ml._viewer.ensure_duckietown_viewer_installed", return_value="1.2.3") as install,
            patch("utils.duckietown_viewer_utils.platform.machine", return_value="aarch64"),
            patch("utils.duckietown_viewer_utils.get_most_recent_version_installed", return_value="1.2.3"),
            patch("utils.duckietown_viewer_utils.get_path_to_binary", return_value="/viewer") as binary,
            patch("utils.duckietown_viewer_utils.subprocess.Popen") as launch,
        ):
            report = Path(directory) / "results.json"
            report.touch()
            launch.return_value.wait.return_value = 0
            view([
                str(report), "--local", "--fullscreen", "--on-top",
                "--enable-hardware-acceleration", "-os", "linux", "--no-pull", "-vv",
            ])

        delegate.assert_not_called()
        backend.assert_called_once_with(report, "benchmark", no_pull=True, verbose=True)
        install.assert_called_once_with("linux-arm64", update=False, stdout=sys.stderr)
        binary.assert_called_once_with("1.2.3", "linux-arm64")
        launch.assert_called_once_with([
            "/viewer", "--no-sandbox", "--fullscreen", "--on-top",
            "--enable-hardware-acceleration", f"--url={_VIEWER_URL}",
            "--width=1000", "--height=700", "--min-width=800", "--min-height=634",
        ], stdout=sys.stderr)
        launch.return_value.wait.assert_called_once_with()

    def test_viewer_options_reject_invalid_launches_before_starting_anything(self):
        with patch("ml._workflow.run_native") as native, patch("ml._viewer._backend") as backend:
            for job, args, message in (
                ("benchmark", ["--on-top"], "require --viewer"),
                ("train", ["ppo", "--run", "lane", "--local"], "require --viewer"),
                ("execute", ["ppo", "--run", "lane", "--os-family", "macos"], "require --viewer"),
                ("train", ["ppo", "--run", "lane", "--gui"], "unrecognized arguments: --gui"),
            ):
                with (
                    self.subTest(job=job, args=args),
                    redirect_stderr(StringIO()) as stderr,
                    self.assertRaises(SystemExit) as stopped,
                ):
                    run_workflow(job, "", args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
            with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as stopped:
                view(["results.json", "--browser", "--os-family", "linux"])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("not allowed with argument --browser", stderr.getvalue())
        backend.assert_not_called()
        native.assert_not_called()

    def test_view_compares_two_read_only_artifacts_on_the_same_backend(self):
        docker = Mock()
        container = docker.run.return_value = Mock(spec=Container)
        container.network_settings.ports = {"8000/tcp": [{"HostPort": "12345"}]}
        with (
            TemporaryDirectory() as directory,
            patch("ml._viewer.get_client", return_value=docker),
            patch("ml._viewer.DuckietownViewerInstance._backend_image", return_value="viewer") as image,
            patch("ml._viewer.secrets.token_hex", return_value=_VIEWER_URL.split("#")[1]),
            patch("ml._viewer._verify_session") as ready,
            patch("ml._viewer.stream_viewer_backend_logs"),
            patch("ml._viewer._frontend") as frontend,
        ):
            first = (Path(directory) / "capture,a.json").resolve()
            second = (Path(directory) / "capture-b.json").resolve()
            first.touch()
            second.touch()
            view([str(first), str(second), "--on-top", "--local", "--no-pull"])
        image.assert_called_once_with(docker, True)
        arguments = docker.run.call_args.kwargs
        self.assertEqual(arguments["envs"]["DT_LAUNCHER"], "machine_learning_viewer")
        self.assertEqual(arguments["envs"]["DT_ML_VIEW_MODE"], "decision")
        publish, binding, mount, a, peer_mount, b = arguments["x_passthrough_args"]
        self.assertEqual((publish, binding, mount, peer_mount), (
            "--publish", "127.0.0.1::8000", "--mount", "--mount",
        ))
        self.assertEqual(list(reader([a, b])), [
            ["type=bind", f"source={first}", "target=/ml-input", "readonly"],
            ["type=bind", f"source={second}", "target=/ml-comparison", "readonly"],
        ])
        ready.assert_called_once_with(_VIEWER_URL, validate_artifact=True)
        url, options = frontend.call_args.args
        self.assertEqual(url, _VIEWER_URL)
        self.assertTrue(options.on_top)
        self.assertTrue(options.local)
        self.assertEqual(frontend.call_args.kwargs, {"wait": True})
        container.stop.assert_called_once_with()

    def test_live_viewer_rejects_realtime_before_starting_anything(self):
        with (
            patch("ml._workflow.run_native") as native,
            patch("ml._viewer.show_live") as viewer,
            redirect_stderr(StringIO()) as stderr,
            self.assertRaises(SystemExit) as stopped,
        ):
            run_workflow("execute", "", ["ppo", "--run", "lane", "--realtime", "map/robot", "--viewer"])
        native.assert_not_called()
        viewer.assert_not_called()
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("requires Gym mode", stderr.getvalue())

    def test_viewer_capture_options_only_configure_live_gym_inspection(self):
        args = ["ppo", "--run", "lane", "--viewer-rate", "8",
                "--viewer-history-mib", "256", "--viewer-detail"]
        with (
            patch("ml._workflow.run_native", return_value=0) as native,
            patch("ml._viewer.show_live", return_value=nullcontext(True)) as viewer,
            redirect_stderr(StringIO()) as stderr,
        ):
            with self.assertRaises(SystemExit) as stopped:
                run_workflow("train", "", args)
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("Gym capture options require --viewer", stderr.getvalue())
            native.assert_not_called()
            viewer.assert_not_called()
            run_workflow("train", "", [*args, "--viewer"])
            directory = str(viewer.call_args.args[0])
            self.assertEqual(native.call_args.kwargs["workload_args"], [
                "--run", "lane", "--inspector-dir", directory, "--inspector-rate", "8",
                "--inspector-history-mib", "256", "--inspector-detail",
            ])

    def test_first_smoke_installs_shared_requirements_and_later_jobs_reuse_the_environment(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0) as torch,
            patch("ml._runtime._pip", return_value=0) as pip,
            patch("ml._runtime._run", return_value=0) as run,
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
        ):
            for job, algorithm in (("smoke", None), ("test", "ddpg"), ("benchmark", "ppo")):
                self.assertEqual(run_native(job, "cpu", algorithm=algorithm), 0)

        create.assert_called_once()
        python = _bin(create.call_args.args[0], "python")
        torch.assert_called_once_with(python, "cpu")
        pip.assert_called_once_with(
            python,
            ["install", "--no-input", "--index-url", "https://pypi.org/simple", "-r", str(_REQUIREMENTS)],
        )
        prefix = [str(python), "-I", "-u"]
        workload = [*prefix, "-m", "duckietown_machine_learning.workloads"]
        local_device = ["--device", "cpu", "--execution", "local"]
        self.assertEqual(
            [entry.args[0] for entry in run.call_args_list],
            [
                [*prefix, str(_REQUIREMENTS.parent / "smoke" / "_probe.py"), "cpu"],
                [*workload, "test", "ddpg", *local_device],
                [*workload, "benchmark", "ppo", *local_device],
            ],
        )

    def test_workload_passes_the_algorithm_to_cpu_or_the_native_runner(self):
        with (
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.run_native", return_value=0) as local,
            patch("ml._workflow.host_runner_delegated_cwd", return_value="/workspace"),
            patch("ml._workflow.delegate_command_to_host", return_value=0) as delegate,
        ):
            run_workflow("test", "", ["ppo", "--device", "cpu"])
            delegate.assert_not_called()
            local.assert_called_once_with("test", "cpu", algorithm="ppo", workload_args=[], verbose=False)
            local.reset_mock()
            run_workflow("benchmark", "", ["behavioral_cloning", "--device", "mps"])
            delegate.assert_called_once_with(
                ["ml", "benchmark"], ["behavioral_cloning", "--device", "mps"],
                cwd="/workspace", emit_client_context=False,
            )
            local.assert_not_called()

    def test_simulation_workloads_keep_engine_ports_local(self):
        with (
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.run_native", return_value=0) as local,
            patch("ml._workflow.delegate_command_to_host") as delegate,
        ):
            run_workflow("train", "", [
                "ppo", "--device", "cuda", "--run", "lane",
                "--port", "8501", "--port", "7501", "--seed", "23",
                "--reset-pose", "0.88", "0.185", "-0.02",
            ])
            delegate.assert_not_called()
            local.assert_called_once_with(
                "train", "cuda", algorithm="ppo", verbose=False,
                workload_args=[
                    "--run", "lane", "--seed", "23", "--port", "8501",
                    "--port", "7501", "--reset-pose", "0.88", "0.185", "-0.02",
                ],
            )

    def test_only_the_fixed_comparison_runs_cpu_on_the_host(self):
        with (
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.run_native", return_value=0) as local,
            patch("ml._workflow.host_runner_delegated_cwd", return_value="/workspace"),
            patch("ml._workflow.delegate_command_to_host", return_value=0) as delegate,
        ):
            run_workflow("benchmark", "", ["ppo", "--device", "cpu"])
            local.assert_called_once_with("benchmark", "cpu", algorithm="ppo", workload_args=[], verbose=False)
            delegate.assert_not_called()
            local.reset_mock()
            for device in ("cuda", "mps", "xpu"):
                with self.subTest(device=device):
                    options = ["--compare", "--device", device]
                    run_workflow("benchmark", "", options)
                    delegate.assert_called_once_with(
                        ["ml", "benchmark"], options, cwd="/workspace", emit_client_context=False,
                    )
                    local.assert_not_called()
                    delegate.reset_mock()

    def test_comparison_requires_an_accelerator_and_no_algorithm(self):
        for arguments in (
            ["--compare", "dqn", "--device", "mps"],
            ["--compare", "--device", "cpu"],
            ["--compare"],
        ):
            with (
                self.subTest(arguments=arguments),
                patch("ml._workflow.run_native") as local,
                patch("ml._workflow.delegate_command_to_host") as delegate,
                self.assertRaises(SystemExit) as failure,
            ):
                run_workflow("benchmark", "", arguments)
            self.assertEqual(failure.exception.code, 2)
            local.assert_not_called()
            delegate.assert_not_called()

    def test_training_forwards_wheel_actions_in_order_and_expert_selection(self):
        for algorithm, options in (
            ("dqn", ["--wheel-action", "0.55", "0.55",
                     "--wheel-action", "0.4", "0.7"]),
            ("dagger", ["--expert", "lane"]),
        ):
            with (
                self.subTest(algorithm=algorithm),
                patch("ml._workflow.run_native", return_value=0) as local,
            ):
                run_workflow("train", "", [
                    algorithm, "--device", "cpu", "--run", "lane", *options,
                ])
                local.assert_called_once_with(
                    "train", "cpu", algorithm=algorithm, verbose=False,
                    workload_args=["--run", "lane", *options],
                )

    def test_forward_only_uses_training_limits_and_platform_calibration(self):
        calibration = ["--wheel-calibration", "0.1", "0.3", "0.4"]
        profile = ["--forward-only", "0.15", "1"]
        with patch("ml._workflow.run_native", return_value=0) as local:
            run_workflow("train", "", ["dqn", "--run", "lane", *profile, *calibration])
            run_workflow("execute", "", ["dqn", "--run", "lane", *calibration])
        self.assertEqual(
            [entry.kwargs["workload_args"] for entry in local.call_args_list],
            [["--run", "lane", *profile, *calibration], ["--run", "lane", *calibration]],
        )

    def test_realtime_recording_path_is_local(self):
        with (
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.run_native", return_value=0) as local,
            patch("ml._workflow.delegate_command_to_host") as delegate,
        ):
            options = ["--run", "lane", "--wheel-calibration", "0.1", "0.3", "0.4",
                       "--realtime", "map_0/vehicle_0"]
            run_workflow("execute", "", ["a2c", "--device", "cuda",
                                         *options, "--record", "lane run.zip"])
            local.assert_called_once_with(
                "execute", "cuda", algorithm="a2c", verbose=False,
                workload_args=[*options, "--record", str(Path("lane run.zip").absolute())],
            )
            delegate.assert_not_called()

    def test_realtime_training_forwards_reset_options_to_local_workload(self):
        options = [
            "--run", "lane", "--steps", "24", "--seed", "5", "--port", "8501",
            "--reset-pose", "1", "2", "0.5", "--expert", "lane",
            "--realtime", "map_0/vehicle_0",
        ]
        with patch("ml._workflow.run_native", return_value=0) as local:
            run_workflow("train", "", ["dagger", *options, "--verbose"])
            local.assert_called_once_with(
                "train", "cpu", algorithm="dagger", verbose=True,
                workload_args=options,
            )
        with (
            patch("ml._workflow.run_native") as local,
            self.assertRaises(SystemExit),
        ):
            run_workflow("train", "", ["dagger", *options, "--port", "7501"])
        local.assert_not_called()

    def test_realtime_rejects_gym_options_before_setup(self):
        calibration = ["--wheel-calibration", "0.1", "0.3", "0.4"]
        realtime = ["--realtime", "map_0/vehicle_0"]
        for options in (
            ["--record", "lane.zip"],
            realtime,
            [*realtime, *calibration, "--seed", "7"],
            [*realtime, *calibration, "--port", "7501", "--port", "8501"],
            [*realtime, *calibration, "--observation-delay-steps", "0"],
            [*realtime, *calibration, "--exposure-ev-range", "-0.5", "0.5",
             "--domain-randomization-record", "episodes.jsonl"],
            [*realtime, *calibration, "--sun-azimuth-deg-range", "0", "180",
             "--sun-elevation-deg-range", "30", "70",
             "--domain-randomization-record", "episodes.jsonl"],
            [*realtime, *calibration, "--frame-delivery", "2", "1", "0.5", "3",
             "--domain-randomization-record", "episodes.jsonl"],
            [*realtime, *calibration, "--camera-effects", "camera.json",
             "--domain-randomization-record", "episodes.jsonl"],
            [*realtime, *calibration, "--vehicle-dynamics", "27", "28", "0", "0.02",
             "--domain-randomization-record", "episodes.jsonl"],
        ):
            with (
                self.subTest(options=options),
                patch("ml._workflow.run_native") as local,
                self.assertRaises(SystemExit) as failure,
            ):
                run_workflow("execute", "", ["a2c", "--run", "lane", *options])
                self.assertEqual(failure.exception.code, 2)
                local.assert_not_called()

    def test_gym_domain_settings_are_forwarded_to_both_workloads(self):
        record = Path("episodes.jsonl")
        flags = [
            "--run", "lane", "--exposure-ev-range", "-0.5", "0.5",
            "--observation-delay-range", "0", "2",
            "--sun-azimuth-deg-range", "0.0", "180.0",
            "--sun-elevation-deg-range", "30.0", "70.0",
            "--frame-delivery", "2", "1", "0.5", "3",
            "--camera-effects", str(Path("camera.json").absolute()),
            "--vehicle-dynamics", "23.0", "28.0", "0.0", "0.02",
            "--vehicle-dynamics", "27.0", "27.0", "0.0", "0.0",
            "--vehicle-dynamics-profile", str(Path("motors.json").absolute()),
            "--domain-randomization-record",
        ]
        with patch("ml._workflow.run_native", return_value=0) as local:
            for job in ("train", "execute"):
                run_workflow(job, "", ["a2c", *flags, str(record)])
                local.assert_called_once_with(
                    job, "cpu", algorithm="a2c", verbose=False,
                    workload_args=[*flags, str(record.absolute())],
                )
                local.reset_mock()
                with self.assertRaises(SystemExit):
                    run_workflow(job, "", [
                        "a2c", *flags, str(record), "--observation-delay-steps", "0",
                    ])
                local.assert_not_called()

    def test_curated_lane_starts_require_a_record_and_exclude_explicit_poses(self):
        record = Path("starts.jsonl")
        flags = ["--run", "lane", "--lane-starts"]
        record_flag = ["--domain-randomization-record", str(record)]
        with patch("ml._workflow.run_native", return_value=0) as local:
            for job in ("train", "execute"):
                run_workflow(job, "", ["a2c", *flags, *record_flag])
                self.assertEqual(local.call_args.kwargs["workload_args"], [
                    *flags, record_flag[0], str(record.absolute()),
                ])
                local.reset_mock()
                for extra in (
                    [],
                    [*record_flag, "--reset-pose", "0.88", "0.185", "0"],
                    [*record_flag, "--realtime", "map_0/vehicle_0"],
                ):
                    with self.assertRaises(SystemExit):
                        run_workflow(job, "", ["a2c", *flags, *extra])
                    local.assert_not_called()

    def test_gym_observation_delay_is_forwarded_and_validated(self):
        with patch("ml._workflow.run_native", return_value=0) as local:
            for job in ("train", "execute"):
                args = ["--run", "lane", "--observation-delay-steps", "4"]
                run_workflow(job, "", ["a2c", *args])
                self.assertEqual(local.call_args.kwargs["workload_args"], args)
                local.reset_mock()
                with self.assertRaises(SystemExit):
                    run_workflow(job, "", ["a2c", *args[:-1], "-1"])
                local.assert_not_called()

    def test_gym_simulation_extra_is_shared_by_gym_workloads(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0),
            patch("ml._runtime._pip", return_value=0) as pip,
            patch("ml._runtime._run", return_value=0) as run,
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
        ):
            args = ["--run", "lane", "--steps", "64"]
            for job in ("train", "execute"):
                self.assertEqual(
                    run_native(job, "cpu", algorithm="ddpg", workload_args=args), 0,
                )
            native_args = ["--duckiematrix", "--port", "8501", "--output", "-"]
            self.assertEqual(run_native("benchmark", "cpu", workload_args=native_args), 0)

        create.assert_called_once()
        python = _bin(create.call_args.args[0], "python")
        pip.assert_called_once_with(
            python,
            ["install", "--no-input", "--index-url", "https://pypi.org/simple",
             "-r", str(_REQUIREMENTS), _SIMULATION_EXTRA],
        )
        self.assertEqual(
            [entry.args[0][-len(args):] for entry in run.call_args_list[:2]],
            [args, args],
        )
        self.assertEqual(run.call_args.args[0][-len(native_args):], native_args)
        self.assertIsNone(run.call_args.kwargs["timeout"])

    def test_realtime_selects_sdk_without_gym_extra(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0),
            patch("ml._runtime._pip", return_value=0) as pip,
            patch("ml._runtime._run", return_value=0),
        ):
            for job in ("train", "execute"):
                options = ["--run", "lane", "--realtime", "map_0/vehicle_0"]
                self.assertEqual(run_native(job, "cpu", algorithm="a2c", workload_args=options), 0)
            create.assert_called_once()
            self.assertEqual(pip.call_args.args[1][-1], _REALTIME_EXTRA)

    def test_algorithm_must_be_an_identifier_before_dispatch(self):
        for algorithm in ("duckietown_machine_learning.ddpg", "./algo.py", "--help"):
            with (
                self.subTest(algorithm=algorithm),
                patch("ml._workflow.run_native") as local,
                patch("ml._workflow.delegate_command_to_host") as delegate,
                self.assertRaises(SystemExit) as failure,
            ):
                run_workflow("test", "", ["--device", "cpu", "--", algorithm])
            self.assertEqual(failure.exception.code, 2)
            local.assert_not_called()
            delegate.assert_not_called()

    def test_workload_propagates_the_exit_status(self):
        with (
            patch("ml._workflow.run_native", return_value=2) as local,
            self.assertRaises(SystemExit) as failure,
        ):
            run_workflow("test", "", ["ppo", "--device", "cpu"])
        self.assertEqual(failure.exception.code, 2)
        local.assert_called_once_with("test", "cpu", algorithm="ppo", workload_args=[], verbose=False)

    def test_failed_pypi_install_does_not_run_the_job_and_is_retried(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0),
            patch("ml._runtime._pip", side_effect=[1, 0]) as pip,
            patch("ml._runtime._run", return_value=0) as run,
        ):
            self.assertEqual(run_native("smoke", "cpu"), 1)
            run.assert_not_called()
            self.assertEqual(run_native("test", "cpu", algorithm="ddpg"), 0)

        create.assert_called_once()
        self.assertEqual(pip.call_count, 2)
        run.assert_called_once()

    def test_native_mps_uses_the_isolated_interpreter_without_cpu_fallback(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.sys.platform", "darwin"),
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0),
            patch("ml._runtime._pip", return_value=0),
            patch.dict(os.environ, {"PYTORCH_ENABLE_MPS_FALLBACK": "1", "DTS_HOST_RUNNER_ACTIVE": "1"}),
            patch("ml._runtime.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            self.assertEqual(run_native("benchmark", "mps", algorithm="ddpg"), 0)

        python = create.call_args.args[0] / "bin" / "python"
        self.assertEqual(
            run.call_args.args[0],
            [
                str(python), "-I", "-u", "-m", "duckietown_machine_learning.workloads",
                "benchmark", "ddpg", "--device", "mps", "--execution", "host-runner",
            ],
        )
        self.assertEqual(run.call_args.kwargs["env"]["PYTORCH_ENABLE_MPS_FALLBACK"], "0")

    def test_mps_is_unavailable_without_installing_anything_on_linux(self):
        with (
            patch("ml._runtime.sys.platform", "linux"),
            patch("ml._runtime.subprocess.run") as run,
        ):
            self.assertEqual(run_native("smoke", "mps"), DEVICE_UNAVAILABLE)
        run.assert_not_called()

    def test_native_comparison_uses_one_mps_environment_and_no_fallback(self):
        with (
            TemporaryDirectory() as home,
            patch("ml._runtime.sys.platform", "darwin"),
            patch("ml._runtime.Path.home", return_value=Path(home)),
            patch("ml._runtime._create_venv", side_effect=_create_test_venv) as create,
            patch("ml._runtime._install_torch", return_value=0) as torch,
            patch("ml._runtime._pip", return_value=0),
            patch.dict(os.environ, {"PYTORCH_ENABLE_MPS_FALLBACK": "1", "DTS_HOST_RUNNER_ACTIVE": "1"}),
            patch("ml._runtime.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run_workflow("benchmark", "", ["--compare", "--device", "mps"])

        python = _bin(create.call_args.args[0], "python")
        torch.assert_called_once_with(python, "mps")
        self.assertEqual(
            run.call_args.args[0],
            [
                str(python), "-I", "-u", "-m", "duckietown_machine_learning.workloads",
                "benchmark", "--device", "mps", "--execution", "host-runner", "--compare",
            ],
        )
        self.assertEqual(run.call_args.kwargs["env"]["PYTORCH_ENABLE_MPS_FALLBACK"], "0")

    def test_suite_selection_uses_cpu_and_forwards_verbose(self):
        for job, args in (
            ("test", []), ("benchmark", []), ("benchmark", ["--multi-seed"]),
            ("benchmark", ["--duckiematrix", "--port", "8501"]),
        ):
            with (
                self.subTest(job=job, args=args),
                patch("ml._workflow.run_native", return_value=0) as local,
                patch("ml._workflow.should_delegate_to_host", return_value=True),
                patch("ml._workflow.delegate_command_to_host") as delegate,
            ):
                run_workflow(job, "", [*args, "-vv"])
                local.assert_called_once_with(job, "cpu", algorithm=None, workload_args=args, verbose=True)
                delegate.assert_not_called()

    def test_incompatible_benchmark_options_fail_before_setup(self):
        for args in (
            ["--multi-seed", "ppo"],
            ["--duckiematrix", "--device", "mps"],
            ["--compare", "--multi-seed"],
            ["--port", "7501"],
            ["--duckiematrix", "--port", "65536"],
        ):
            with (
                self.subTest(args=args),
                patch("ml._workflow.run_native") as local,
                self.assertRaises(SystemExit) as failure,
            ):
                run_workflow("benchmark", "", args)
            self.assertEqual(failure.exception.code, 2)
            local.assert_not_called()

    def test_delegated_benchmark_saves_results_on_caller_even_on_learning_miss(self):
        snapshot = {"schema_version": 1, "versions": {}, "results": [{"algorithm": "ppo"}]}
        payload = json.dumps(snapshot)
        chunks = (
            "Training PPO\n" + payload[:20],
            payload[20:] + "\nBelow learning threshold\n",
            host_runner.HOST_RUNNER_EXIT_CODE_PREFIXES[0] + "1\n",
        )
        for transport in ("queue", "http"):
            with self.subTest(transport=transport), TemporaryDirectory() as directory, ExitStack() as stack:
                output = Path(directory) / "my benchmark.json"
                emitted = []
                logs = StringIO()
                console = StringIO()
                stack.enter_context(redirect_stderr(logs))
                stack.enter_context(redirect_stdout(console))
                stack.enter_context(patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}))
                stack.enter_context(patch("ml._workflow.should_delegate_to_host", return_value=True))
                stack.enter_context(patch("ml._workflow.host_runner_delegated_cwd", return_value="/workspace"))
                stack.enter_context(
                    patch.object(host_runner, "_resolve_host_runner_requests_dir",
                                 return_value=(directory, 5) if transport == "queue" else None),
                )
                if transport == "queue":
                    def publish(request_file, request):
                        emitted.append(json.loads(request)["argv"])
                        request_id = request_file.name.removesuffix(host_runner.REQUEST_FILE_SUFFIX)
                        stream = request_file.with_name(request_id + host_runner.STREAM_FILE_SUFFIX)
                        for index, chunk in enumerate(chunks):
                            host_runner._stream_chunk_path(stream, index).write_text(chunk, encoding="utf-8")

                    stack.enter_context(patch.object(host_runner, "_write_request_file", side_effect=publish))
                else:
                    def respond(request, *, timeout):
                        emitted.append(json.loads(request.data)["argv"])
                        return BytesIO("".join(chunks).encode("utf-8"))

                    stack.enter_context(patch.object(host_runner, "_assert_host_runner_healthy"))
                    stack.enter_context(
                        patch.object(host_runner, "_host_runner_endpoint_candidates",
                                     return_value=[("http://127.0.0.1:8000/run", "", 5)]),
                    )
                    stack.enter_context(patch.object(host_runner.urllib_request, "urlopen", side_effect=respond))
                with self.assertRaises(SystemExit) as failure:
                    run_workflow(
                        "benchmark", "", ["--device", "mps", "--verbose", "--output", str(output)],
                    )
                self.assertEqual(failure.exception.code, 1)
                self.assertEqual(json.loads(output.read_text(encoding="utf-8")), snapshot)
                self.assertEqual(emitted, [["--device", "mps", "--verbose", "--output", "-"]])
                self.assertIn("Training PPO", logs.getvalue())
                self.assertNotIn(payload, console.getvalue())

    def test_delegated_benchmark_without_a_snapshot_is_not_successful(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
            patch("ml._workflow.should_delegate_to_host", return_value=True),
            patch("ml._workflow.delegate_command_to_host", return_value=0),
            self.assertRaises(SystemExit) as failure,
        ):
            output = Path(directory) / "missing.json"
            run_workflow("benchmark", "", ["--device", "mps", "--output", str(output)])
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("Expected one complete ML benchmark snapshot", str(failure.exception.__cause__))
        self.assertFalse(output.exists())

    def test_runs_lists_names_without_loading_checkpoints_or_setting_up_python(self):
        with (
            TemporaryDirectory() as home,
            patch("ml.runs.command.Path.home", return_value=Path(home)),
            patch("ml._workflow.run_native") as run,
            redirect_stdout(StringIO()) as output,
        ):
            directory = Path(home) / ".duckietown" / "ml" / "runs"
            directory.mkdir(parents=True)
            (directory / "steering.pt").write_text("not a serialized checkpoint")
            (directory / "lane.pt").touch()
            (directory / "notes.txt").touch()
            (directory / "subdirectory.pt").mkdir()
            RunsCommand.command(Mock(), ["--verbose"])
            self.assertEqual(output.getvalue().splitlines(), ["lane", "steering"])
            run.assert_not_called()
