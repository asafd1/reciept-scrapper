"""Rotation failure paths with fake credentials and mocked network checks."""
from datetime import date, timedelta
import json
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch, call

from src.secrets.connection import CREDENTIAL_TARGET, CANDIDATE_TARGET, ConnectionCheckError
from src.secrets.rotation import replace_runtime_token, _write_status, rotation_notice
from src.secrets.transport import SdkWorker


class MemoryCredentials:
    def __init__(self):
        self.values = {(CREDENTIAL_TARGET, "runtime"): "old-test-token"}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.values[service, account] = value

    def delete_password(self, service, account):
        del self.values[service, account]


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.credentials = MemoryCredentials()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh")
    def test_success_verifies_candidate_and_promoted_token_then_removes_candidate(self, verify, status):
        replace_runtime_token(self.credentials, "new-test-token", None, Path("config.yaml"))
        self.assertEqual(verify.call_args_list, [call("candidate", Path("config.yaml")), call("runtime", Path("config.yaml"))])
        self.assertEqual(self.credentials.get_password(CREDENTIAL_TARGET, "runtime"), "new-test-token")
        self.assertNotIn((CANDIDATE_TARGET, "candidate"), self.credentials.values)
        status.assert_called_once_with(None)

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=ConnectionCheckError("Denied"))
    def test_rejected_candidate_preserves_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=[None, ConnectionCheckError("Denied")])
    def test_failed_post_switch_verification_restores_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=[None, KeyboardInterrupt()])
    def test_cancelled_post_switch_check_restores_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status", side_effect=OSError("Metadata write failed"))
    @patch("src.secrets.rotation._verify_fresh")
    def test_metadata_failure_rolls_back_active_token(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})

    @patch("src.secrets.rotation._verify_fresh")
    def test_external_credential_change_is_preserved(self, verify):
        verify.side_effect = lambda *args: self.credentials.set_password(CREDENTIAL_TARGET, "runtime", "external-test-token")
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "external-test-token"})

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh")
    def test_external_change_after_promotion_is_not_rolled_back(self, verify, status):
        def check(account, config):
            if account == "runtime":
                self.credentials.set_password(CREDENTIAL_TARGET, "runtime", "external-test-token")
        verify.side_effect = check
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", None, "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "external-test-token"})
        status.assert_not_called()

    def test_status_contains_dates_and_no_token(self):
        with TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "status.json"
            with patch("src.secrets.rotation.STATUS_FILE", status_file):
                _write_status(date.today() + timedelta(days=90))
                status = json.loads(status_file.read_text())
            self.assertEqual(status["rotate_on"], (date.today() + timedelta(days=75)).isoformat())
            self.assertEqual(set(status), {"verified_at", "expires_on", "rotate_on"})

    def test_recorded_due_date_produces_startup_reminder(self):
        with TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "status.json"
            status_file.write_text(json.dumps({"rotate_on": date.today().isoformat(), "expires_on": None}))
            with patch("src.secrets.rotation.STATUS_FILE", status_file):
                self.assertIn("rotate-token", rotation_notice())


class WorkerTimeoutTests(unittest.TestCase):
    def test_native_timeout_kills_worker_and_sanitizes_error(self):
        worker = SdkWorker()
        worker.process = MagicMock()
        worker.process.poll.return_value = None
        worker.responses = MagicMock()
        worker.responses.get.side_effect = queue.Empty
        process = worker.process
        with self.assertRaises(ConnectionCheckError) as raised:
            worker.request("get", Path("config/bws.json"), "runtime", name="example")
        process.kill.assert_called_once()
        self.assertIn("timed out", str(raised.exception))
        self.assertIsNone(worker.process)

    def test_worker_raw_output_is_not_exposed(self):
        worker = SdkWorker()
        worker.process = MagicMock()
        worker.process.poll.return_value = None
        worker.responses = MagicMock()
        worker.responses.get.return_value = "sensitive-native-output"
        with self.assertRaises(ConnectionCheckError) as raised:
            worker.request("get", Path("config/bws.json"), "runtime", name="example")
        self.assertNotIn("sensitive-native-output", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
