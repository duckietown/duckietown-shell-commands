import signal
import tempfile
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from dt_data_api import TransferStatus

from data.cat import command as cat, configuration as cat_config
from data.endpoint.benchmark import command as benchmark, configuration as benchmark_config
from data.get import command as get, configuration as get_config
from data.push import command as push, configuration as push_config


class DataTransferSigintTests(unittest.TestCase):
    def setUp(self):
        self.caller_handler = Mock()
        previous_handler = signal.signal(signal.SIGINT, self.caller_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous_handler)

        temporary_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_dir.cleanup)
        self.download_path = str(Path(temporary_dir.name) / "download.bin")
        workdir = patch.object(benchmark, "TMP_WORKDIR", temporary_dir.name)
        workdir.start()
        self.addCleanup(workdir.stop)

        self.transfer = Mock(status=TransferStatus.FINISHED, buffer=BytesIO(b"content"))
        self.transfer.progress.percentage = 100
        self.transfer.progress.transferred = self.transfer.progress.total = 7
        self.client = Mock()
        storage = self.client.storage.return_value
        storage.download.return_value = self.transfer
        storage.upload.return_value = self.transfer
        self.shell = Mock()
        self.shell.profile.secrets.dt_token = "unit-test-placeholder"
        self.shell.profile.database.return_value.get.return_value = "direct"

    def run_command(self, module, config, args):
        with (
            patch.object(module.DTCommand, "parser", config.DTCommandConfiguration.parser()),
            patch.object(module, "create_data_client", return_value=self.client),
            redirect_stdout(StringIO()),
        ):
            module.DTCommand.command(self.shell, args)

    def assert_caller_handles_sigint(self):
        self.assertIs(signal.getsignal(signal.SIGINT), self.caller_handler)
        signal.raise_signal(signal.SIGINT)
        self.caller_handler.assert_called_once()

    def test_commands_abort_active_transfer_and_restore_caller_handler(self):
        self.transfer.join.side_effect = lambda: signal.raise_signal(signal.SIGINT)
        cases = (
            (get, get_config, ["public:object", self.download_path]),
            (cat, cat_config, ["public:object"]),
            (push, push_config, [str(Path(__file__).resolve()), "public:object"]),
            (benchmark, benchmark_config, ["--space", "public", "object"]),
        )
        for module, config, args in cases:
            with self.subTest(command=module.__package__):
                signal.signal(signal.SIGINT, self.caller_handler)
                self.caller_handler.reset_mock()
                self.transfer.abort.reset_mock()

                self.run_command(module, config, args)

                self.transfer.abort.assert_called_once_with()
                self.caller_handler.assert_not_called()
                self.assert_caller_handles_sigint()

    def test_get_restores_caller_handler_when_transfer_fails(self):
        self.transfer.status = TransferStatus.ERROR
        self.transfer.reason = "test download failed"
        with self.assertRaises(SystemExit) as raised:
            self.run_command(get, get_config, ["public:object", self.download_path])

        self.assertEqual(raised.exception.code, 7)
        self.assert_caller_handles_sigint()

    def test_cat_restores_caller_handler_when_join_raises(self):
        self.transfer.join.side_effect = RuntimeError("test join failed")
        with self.assertRaisesRegex(RuntimeError, "test join failed"):
            self.run_command(cat, cat_config, ["public:object"])

        self.assert_caller_handles_sigint()
