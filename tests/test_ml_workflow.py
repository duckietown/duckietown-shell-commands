import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ml._runtime import _REQUIREMENTS, _SIMULATION_EXTRA, _bin, run_native
from ml._workflow import run_workflow
from ml.smoke._probe import DEVICE_UNAVAILABLE


def _create_test_venv(venv: Path) -> int:
    python = _bin(venv, "python")
    python.parent.mkdir(parents=True)
    python.touch()
    return 0


class MlWorkflowTests(TestCase):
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
            local.assert_called_once_with("test", "cpu", algorithm="ppo")
            local.reset_mock()
            run_workflow("benchmark", "", ["behavioral_cloning", "--device", "mps"])
            delegate.assert_called_once_with(
                ["ml", "benchmark"], ["behavioral_cloning", "--device", "mps"], cwd="/workspace"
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
                "train", "cuda", algorithm="ppo",
                workload_args=[
                    "--run", "lane", "--seed", "23", "--port", "8501",
                    "--port", "7501", "--reset-pose", "0.88", "0.185", "-0.02",
                ],
            )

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
                    "train", "cpu", algorithm=algorithm,
                    workload_args=["--run", "lane", *options],
                )

    def test_simulation_extra_is_installed_once_and_shared_by_both_jobs(self):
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

        create.assert_called_once()
        python = _bin(create.call_args.args[0], "python")
        pip.assert_called_once_with(
            python,
            ["install", "--no-input", "--index-url", "https://pypi.org/simple",
             "-r", str(_REQUIREMENTS), _SIMULATION_EXTRA],
        )
        self.assertEqual(
            [entry.args[0][-len(args):] for entry in run.call_args_list],
            [args, args],
        )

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
        local.assert_called_once_with("test", "cpu", algorithm="ppo")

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
