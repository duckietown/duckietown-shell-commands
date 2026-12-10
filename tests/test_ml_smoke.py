import os
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

from ml.smoke._probe import main
from ml.smoke.command import DTCommand
from utils.host_runner import HostRunnerError, _delegate_command_via_http


class MlSmokeTests(TestCase):
    def test_incomplete_host_response_does_not_pass(self):
        with (
            patch(
                "utils.host_runner._host_runner_endpoint_candidates",
                return_value=[("http://127.0.0.1:8000/run", "", 1.0)],
            ),
            patch("utils.host_runner._assert_host_runner_healthy"),
            patch("utils.host_runner.urllib_request.urlopen", return_value=BytesIO()),
            self.assertRaisesRegex(HostRunnerError, "without an exit code"),
        ):
            _delegate_command_via_http(
                {"command": ["ml", "smoke"], "argv": ["--device", "mps"]},
                cwd="/workspace",
                emit_client_context=False,
            )

    def test_cpu_and_native_accelerators_stay_local(self):
        for device, configured in (("cpu", True), ("cuda", False), ("xpu", False)):
            with (
                self.subTest(device=device, configured=configured),
                patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
                patch("ml._workflow.should_delegate_to_host", return_value=configured),
                patch("ml._workflow.run_native", return_value=0) as local,
                patch("ml._workflow.delegate_command_to_host") as delegate,
            ):
                DTCommand.command(Mock(), ["--device", device])
                local.assert_called_once_with("smoke", device, algorithm=None, workload_args=[], verbose=False)
                delegate.assert_not_called()

    def test_dev_container_accelerators_delegate_without_a_local_probe(self):
        for device in ("cuda", "mps", "xpu"):
            with (
                self.subTest(device=device),
                patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "0"}),
                patch("ml._workflow.should_delegate_to_host", return_value=True),
                patch("ml._workflow.host_runner_delegated_cwd", return_value="/workspace"),
                patch("ml._workflow.run_native") as local,
                patch("ml._workflow.delegate_command_to_host", return_value=7) as delegate,
                self.assertRaises(SystemExit) as failure,
            ):
                DTCommand.command(Mock(), ["--device", device])
            self.assertEqual(failure.exception.code, 7)
            delegate.assert_called_once_with(
                ["ml", "smoke"], ["--device", device], cwd="/workspace", emit_client_context=False,
            )
            local.assert_not_called()

    def test_host_runner_executes_the_job_locally_without_delegating_again(self):
        with (
            patch.dict(os.environ, {"DTS_HOST_RUNNER_ACTIVE": "1"}),
            patch("ml._workflow.run_native", return_value=0) as local,
            patch("ml._workflow.should_delegate_to_host") as should_delegate,
            patch("ml._workflow.delegate_command_to_host") as delegate,
        ):
            DTCommand.command(Mock(), ["--device", "mps"])
        local.assert_called_once_with("smoke", "mps", algorithm=None, workload_args=[], verbose=False)
        should_delegate.assert_not_called()
        delegate.assert_not_called()

    def test_missing_numpy_stops_before_pytorch_is_loaded(self):
        with (
            patch("ml.smoke._probe.sys.argv", ["_probe.py", "cpu"]),
            patch("ml.smoke._probe.sys.version_info", (3, 12)),
            patch("ml.smoke._probe.find_spec", return_value=None),
            patch("ml.smoke._probe._check_update") as check,
            self.assertRaisesRegex(SystemExit, "NumPy is missing"),
        ):
            main()

        check.assert_not_called()
