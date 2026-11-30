"""Rotation failure paths with fake credentials and mocked network checks."""
from datetime import date, timedelta
from contextlib import nullcontext
import json
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch, call

from src.secrets.connection import CREDENTIAL_TARGET, CANDIDATE_TARGET, ConnectionCheckError
from src.secrets.rotation import replace_runtime_token, _write_status, rotation_notice, _verify_fresh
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

    @patch("src.secrets.rotation.subprocess.run")
    def test_fresh_verification_preserves_safe_worker_error(self, run):
        run.return_value = MagicMock(returncode=1, stdout=json.dumps({"error": "BWS project check failed."}), stderr="private-token")
        with self.assertRaises(ConnectionCheckError) as error:
            _verify_fresh("candidate", "config.yaml")
        self.assertEqual(str(error.exception), "BWS project check failed.")
        self.assertNotIn("private-token", str(error.exception))

    @patch("src.secrets.rotation.subprocess.run")
    def test_fresh_verification_withholds_unstructured_worker_output(self, run):
        run.return_value = MagicMock(returncode=1, stdout="private-token", stderr="private-token")
        with self.assertRaises(ConnectionCheckError) as error:
            _verify_fresh("candidate", "config.yaml")
        self.assertNotIn("private-token", str(error.exception))

    @patch("src.secrets.rotation._verify_fresh", side_effect=ConnectionCheckError("BWS authentication failed."))
    def test_rotation_reports_failed_stage_and_safe_cause(self, verify):
        with self.assertRaises(ConnectionCheckError) as error:
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertIn("checking candidate BWS access", str(error.exception))
        self.assertIn("BWS authentication failed.", str(error.exception))
        self.assertEqual(self.credentials.get_password(CREDENTIAL_TARGET, "runtime"), "old-test-token")

    @patch("src.secrets.rotation._write_status", side_effect=PermissionError("private-path-or-token"))
    @patch("src.secrets.rotation._verify_fresh")
    def test_local_write_failure_reports_type_without_raw_message(self, verify, status):
        with self.assertRaises(ConnectionCheckError) as error:
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertIn("recording the token expiry", str(error.exception))
        self.assertIn("PermissionError", str(error.exception))
        self.assertNotIn("private-path-or-token", str(error.exception))
        self.assertEqual(self.credentials.get_password(CREDENTIAL_TARGET, "runtime"), "old-test-token")

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh")
    def test_success_verifies_candidate_and_promoted_token_then_removes_candidate(self, verify, status):
        replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), Path("config.yaml"))
        self.assertEqual(verify.call_args_list, [call("candidate", Path("config.yaml")), call("runtime", Path("config.yaml"))])
        self.assertEqual(self.credentials.get_password(CREDENTIAL_TARGET, "runtime"), "new-test-token")
        self.assertNotIn((CANDIDATE_TARGET, "candidate"), self.credentials.values)
        status.assert_called_once_with(date.today() + timedelta(days=90))

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=ConnectionCheckError("Denied"))
    def test_rejected_candidate_preserves_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=[None, ConnectionCheckError("Denied")])
    def test_failed_post_switch_verification_restores_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh", side_effect=[None, KeyboardInterrupt()])
    def test_cancelled_post_switch_check_restores_original(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})
        status.assert_not_called()

    @patch("src.secrets.rotation._write_status", side_effect=OSError("Metadata write failed"))
    @patch("src.secrets.rotation._verify_fresh")
    def test_metadata_failure_rolls_back_active_token(self, verify, status):
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "old-test-token"})

    @patch("src.secrets.rotation._verify_fresh")
    def test_external_credential_change_is_preserved(self, verify):
        verify.side_effect = lambda *args: self.credentials.set_password(CREDENTIAL_TARGET, "runtime", "external-test-token")
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "external-test-token"})

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_fresh")
    def test_external_change_after_promotion_is_not_rolled_back(self, verify, status):
        def check(account, config):
            if account == "runtime":
                self.credentials.set_password(CREDENTIAL_TARGET, "runtime", "external-test-token")
        verify.side_effect = check
        with self.assertRaises(ConnectionCheckError):
            replace_runtime_token(self.credentials, "new-test-token", date.today() + timedelta(days=90), "config.yaml")
        self.assertEqual(self.credentials.values, {(CREDENTIAL_TARGET, "runtime"): "external-test-token"})
        status.assert_not_called()

    def test_status_contains_dates_and_no_token(self):
        with TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "status.json"
            with patch("src.secrets.rotation.STATUS_FILE", status_file):
                _write_status(date.today() + timedelta(days=90))
                status = json.loads(status_file.read_text())
            self.assertEqual(status["installed_on"], date.today().isoformat())
            self.assertEqual(set(status), {"verified_at", "expires_on", "installed_on"})

    def test_warning_boundaries_and_invalid_metadata(self):
        with TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "status.json"
            with patch("src.secrets.rotation.STATUS_FILE", status_file):
                self.assertIn("missing or invalid", rotation_notice())
                status_file.write_text("bad json")
                self.assertIn("missing or invalid", rotation_notice())
                for days, level in [(15, None), (14, 14), (8, 14), (7, 7), (2, 7), (1, 1), (0, 1), (-1, "passed")]:
                    _write_status(date.today() + timedelta(days=days))
                    notice = rotation_notice()
                    if level is None:
                        self.assertIsNone(notice)
                    else:
                        self.assertIn(str(level), notice)

    def test_linux_warning_includes_working_directory(self):
        with patch("src.secrets.rotation.sys.platform", "linux"), patch(
            "src.secrets.rotation.recorded_expiry", return_value=None
        ):
            self.assertIn(
                "Run: cd /opt/receipt-scraper && sudo .venv/bin/python -m src.secrets rotate-token",
                rotation_notice(),
            )

    def test_rotation_prompt_defaults_and_explicit_expiry_on_both_platforms(self):
        from src.secrets.rotation import rotate_interactively

        default = date.today() + timedelta(days=60)
        explicit = date.today() + timedelta(days=90)
        for platform in ("win32", "linux"):
            for entry, expected in (("", default), (explicit.isoformat(), explicit)):
                backend = SimpleNamespace(persist=None)
                windows_module = SimpleNamespace(WinVaultKeyring=lambda: backend)
                with self.subTest(platform=platform, entry=entry), \
                     patch.dict("sys.modules", {"keyring.backends.Windows": windows_module}), \
                     patch("src.secrets.rotation.sys.platform", platform), \
                     patch("src.secrets.rotation.sys.stdin.isatty", return_value=True), \
                     patch("src.secrets.rotation._rotation_lock", return_value=nullcontext()), \
                     patch("src.secrets.rotation.getpass.getpass", return_value="replacement"), \
                     patch("builtins.input", return_value=entry) as prompt, \
                     patch("src.secrets.rotation.replace_runtime_token") as windows, \
                     patch("src.secrets.rotation.replace_linux_token") as linux, \
                     patch("src.secrets.rotation.print_status"):
                    rotate_interactively("config.yaml")
                    self.assertIn(default.isoformat(), prompt.call_args.args[0])
                    if platform == "linux":
                        linux.assert_called_once_with("replacement", expected, "config.yaml")
                    else:
                        windows.assert_called_once_with(backend, "replacement", expected, "config.yaml")
                        self.assertEqual(backend.persist, "local machine")

    def test_rotation_prompt_rejects_nonfuture_expiry(self):
        from src.secrets.rotation import rotate_interactively

        with patch("src.secrets.rotation.sys.platform", "linux"), \
             patch("src.secrets.rotation.sys.stdin.isatty", return_value=True), \
             patch("src.secrets.rotation._rotation_lock", return_value=nullcontext()), \
             patch("src.secrets.rotation.getpass.getpass", return_value="replacement"), \
             patch("builtins.input", return_value=date.today().isoformat()), \
             patch("src.secrets.rotation.replace_linux_token") as replace:
            with self.assertRaises(ConnectionCheckError):
                rotate_interactively("config.yaml")
            replace.assert_not_called()

    @patch("src.secrets.rotation._write_status")
    @patch("src.secrets.rotation._verify_linux", side_effect=[None, ConnectionCheckError("denied")])
    def test_linux_post_install_failure_restores_previous(self, verify, status):
        from src.secrets.rotation import replace_linux_token
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "token"
            source.write_text("old-token")
            with patch("src.secrets.rotation.LINUX_CREDENTIAL", source):
                with self.assertRaises(ConnectionCheckError):
                    replace_linux_token("new-token", date.today() + timedelta(days=30), "config.yaml")
            self.assertEqual(source.read_text(), "old-token")
            status.assert_not_called()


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
