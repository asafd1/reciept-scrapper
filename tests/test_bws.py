"""Security boundary checks; no real credentials or network requests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from src.secrets.connection import ConnectionCheckError, check_connection, get_json_secret, get_secret, load_settings, prepare_json_secret_update
from src.secrets.connection import _read_token, CREDENTIAL_TARGET, PROVISIONING_TARGET

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "00000000-0000-4000-8000-000000000000"


class BwsConnectionTests(unittest.TestCase):
    def setUp(self):
        # Exercise SDK logic in-process. A real transport subprocess cannot inherit
        # these mocks and must never be started by this unit-test fixture.
        for target, value in (("_IN_WORKER", True), ("_SESSIONS", {})):
            isolation = patch("src.secrets.connection." + target, value)
            isolation.start()
            self.addCleanup(isolation.stop)
        transport = patch("src.secrets.connection._request", side_effect=AssertionError("Live BWS transport is forbidden in unit tests"))
        transport.start()
        self.addCleanup(transport.stop)
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "bws.json"
        self.config.write_text(json.dumps({"region": "us", "project_id": PROJECT}), encoding="utf-8")
        self.client = MagicMock()
        self.client.auth().login_access_token.return_value = SimpleNamespace(
            success=True, data=SimpleNamespace(authenticated=True))
        self.client.projects().get.return_value = SimpleNamespace(
            success=True, data=SimpleNamespace(id=PROJECT, organization_id=OTHER_PROJECT))
        self.client.secrets().list.return_value = SimpleNamespace(success=True, data=SimpleNamespace(data=[
            SimpleNamespace(key="OPENAI_API_KEY", id=OTHER_PROJECT, organization_id=OTHER_PROJECT, project_ids=[PROJECT]),
            SimpleNamespace(key="UNRELATED", project_ids=[OTHER_PROJECT]),
        ]))
        self.sdk = SimpleNamespace(
            BitwardenClient=MagicMock(return_value=self.client),
            DeviceType=SimpleNamespace(SDK="sdk"),
            client_settings_from_dict=lambda value: value,
        )
        self.token_patch = patch("src.secrets.connection._read_token", return_value="fake-token")
        self.token_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.sdk_patch = patch.dict("sys.modules", {"bitwarden_sdk": self.sdk})
        self.sdk_patch.start()
        self.addCleanup(self.sdk_patch.stop)

    def test_check_filters_identifiers_and_never_fetches_values_or_saves_state(self):
        self.assertEqual(check_connection(self.config), {
            "project_id": PROJECT, "secret_names": ["OPENAI_API_KEY"]})
        self.client.auth().login_access_token.assert_called_once_with("fake-token", None)
        self.client.secrets().get.assert_not_called()
        self.client.secrets().get_by_ids.assert_not_called()
        self.client.secrets().sync.assert_not_called()
        self.client.secrets().create.assert_not_called()
        self.assertEqual(self.sdk.BitwardenClient.call_args.args[0]["identityUrl"],
                         "https://identity.bitwarden.com")

    def test_empty_project_is_successful(self):
        self.client.secrets().list.return_value.data.data = []
        self.assertEqual(check_connection(self.config)["secret_names"], [])

    def test_repeated_reads_reuse_the_authenticated_session(self):
        check_connection(self.config)
        check_connection(self.config)
        self.client.auth().login_access_token.assert_called_once_with("fake-token", None)

    def test_runtime_and_writer_use_separate_windows_credential_entries(self):
        backend = MagicMock()
        backend.get_password.return_value = "fake-local-token"
        windows_module = SimpleNamespace(WinVaultKeyring=MagicMock(return_value=backend))
        # Stop the broad fake used by SDK tests so this exercises the real reader.
        self.token_patch.stop()
        with patch("src.secrets.connection.sys.platform", "win32"), patch.dict(
                "sys.modules", {"keyring.backends.Windows": windows_module}):
            self.assertEqual(_read_token(), "fake-local-token")
            self.assertEqual(_read_token("provisioning"), "fake-local-token")
        self.assertEqual(backend.get_password.call_args_list, [
            unittest.mock.call(CREDENTIAL_TARGET, "runtime"),
            unittest.mock.call(PROVISIONING_TARGET, "provisioning"),
        ])

    def test_credential_read_error_preserves_win32_code_without_backend_message(self):
        error = OSError("sensitive-response")
        error.winerror = 1312
        backend = MagicMock()
        backend.get_password.side_effect = error
        windows_module = SimpleNamespace(WinVaultKeyring=MagicMock(return_value=backend))
        self.token_patch.stop()
        with patch("src.secrets.connection.sys.platform", "win32"), patch.dict(
                "sys.modules", {"keyring.backends.Windows": windows_module}):
            with self.assertRaisesRegex(ConnectionCheckError, "credential read, Win32 error 1312") as raised:
                _read_token()
        self.assertNotIn("sensitive-response", str(raised.exception))

    def test_missing_windows_credential_dependency_identifies_module_and_python(self):
        self.token_patch.stop()
        with patch("src.secrets.connection.sys.platform", "win32"), patch(
                "src.secrets.connection.sys.executable", "example-python.exe"), patch.dict(
                "sys.modules", {"keyring.backends.Windows": None}):
            with self.assertRaises(ConnectionCheckError) as raised:
                _read_token()
        self.assertIn("missing Python module keyring.backends.Windows", str(raised.exception))
        self.assertIn("Python: example-python.exe", str(raised.exception))
        self.assertIn(r".\.venv\Scripts\python.exe", str(raised.exception))

    def writer_response(self, value='{"refresh_token":"old-fake"}', project_id=PROJECT):
        return SimpleNamespace(success=True, data=SimpleNamespace(
            id=OTHER_PROJECT, key="OPENAI_API_KEY", organization_id=OTHER_PROJECT,
            project_id=project_id, note="preserve-note", value=value))

    def test_writer_preserves_metadata_and_verifies_saved_json(self):
        self.client.secrets().get.side_effect = [self.writer_response(), self.writer_response('{"refresh_token":"new-fake"}')]
        self.client.secrets().update.return_value = SimpleNamespace(success=True)
        save = prepare_json_secret_update("OPENAI_API_KEY", self.config)
        save({"refresh_token": "new-fake"})
        args = self.client.secrets().update.call_args.args
        self.assertEqual(args[:3], (OTHER_PROJECT, OTHER_PROJECT, "OPENAI_API_KEY"))
        self.assertEqual(json.loads(args[3]), {"refresh_token": "new-fake"})
        self.assertEqual(args[4], "preserve-note")
        self.assertEqual([str(value) for value in args[5]], [PROJECT])

    def test_writer_rejects_wrong_project_before_update(self):
        self.client.secrets().get.return_value = self.writer_response(project_id=OTHER_PROJECT)
        with self.assertRaises(ConnectionCheckError):
            prepare_json_secret_update("OPENAI_API_KEY", self.config)
        self.client.secrets().update.assert_not_called()

    def test_write_error_is_sanitized(self):
        self.client.secrets().get.return_value = self.writer_response()
        self.client.secrets().update.side_effect = RuntimeError("sensitive-SDK-response")
        save = prepare_json_secret_update("OPENAI_API_KEY", self.config)
        with self.assertRaises(ConnectionCheckError) as raised:
            save({"refresh_token": "new-fake"})
        self.assertNotIn("sensitive-SDK-response", str(raised.exception))

    def test_readback_mismatch_is_not_reported_as_saved(self):
        self.client.secrets().get.return_value = self.writer_response()
        self.client.secrets().update.return_value = SimpleNamespace(success=True)
        save = prepare_json_secret_update("OPENAI_API_KEY", self.config)
        with self.assertRaises(ConnectionCheckError):
            save({"refresh_token": "new-fake"})

    def test_json_read_checks_project_and_identity(self):
        self.client.secrets().get.return_value = SimpleNamespace(success=True, data=SimpleNamespace(
            id=OTHER_PROJECT, key="OPENAI_API_KEY", organization_id=OTHER_PROJECT,
            project_id=PROJECT, value='{"test": "fake-value"}'))
        self.assertEqual(get_json_secret("OPENAI_API_KEY", self.config), {"test": "fake-value"})
        self.client.secrets().get.return_value.data.project_id = OTHER_PROJECT
        with self.assertRaises(ConnectionCheckError):
            get_json_secret("OPENAI_API_KEY", self.config)

    def test_plain_secret_read_checks_identity_and_project(self):
        self.client.secrets().list.return_value.data.data[0].key = "RESEND_API_KEY"
        self.client.secrets().get.return_value = SimpleNamespace(success=True, data=SimpleNamespace(
            id=OTHER_PROJECT, key="RESEND_API_KEY", organization_id=OTHER_PROJECT,
            project_id=PROJECT, value="re_fake-key"))
        self.assertEqual(get_secret("RESEND_API_KEY", self.config), "re_fake-key")
        self.client.secrets().get.return_value.data.project_id = OTHER_PROJECT
        with self.assertRaises(ConnectionCheckError):
            get_secret("RESEND_API_KEY", self.config)

    def test_empty_plain_secret_is_rejected(self):
        self.client.secrets().get.return_value = SimpleNamespace(success=True, data=SimpleNamespace(
            id=OTHER_PROJECT, key="OPENAI_API_KEY", organization_id=OTHER_PROJECT,
            project_id=PROJECT, value="   "))
        with self.assertRaises(ConnectionCheckError):
            get_secret("OPENAI_API_KEY", self.config)

    def test_duplicate_names_stop_before_fetching_values(self):
        items = self.client.secrets().list.return_value.data.data
        items.append(items[0])
        with self.assertRaises(ConnectionCheckError):
            get_json_secret("OPENAI_API_KEY", self.config)
        self.client.secrets().get.assert_not_called()

    def test_missing_name_has_no_disk_or_environment_fallback(self):
        with self.assertRaises(ConnectionCheckError):
            get_json_secret("GOOGLE_OAUTH_CLIENT_JSON", self.config)
        self.client.secrets().get.assert_not_called()

    def test_malformed_secret_json_does_not_leak_value(self):
        self.client.secrets().get.return_value = SimpleNamespace(success=True, data=SimpleNamespace(
            id=OTHER_PROJECT, key="OPENAI_API_KEY", organization_id=OTHER_PROJECT,
            project_id=PROJECT, value='sensitive-invalid-json'))
        with self.assertRaises(ConnectionCheckError) as raised:
            get_json_secret("OPENAI_API_KEY", self.config)
        self.assertNotIn("sensitive-invalid-json", str(raised.exception))

    def test_authentication_errors_do_not_disclose_sdk_message(self):
        self.client.auth().login_access_token.side_effect = RuntimeError("sensitive-response")
        with self.assertRaises(ConnectionCheckError) as raised:
            check_connection(self.config)
        self.assertNotIn("sensitive-response", str(raised.exception))
        self.assertIn("unclassified SDK error", str(raised.exception))
        self.client.projects().get.assert_not_called()

    def test_authentication_diagnostics_preserve_only_expected_details(self):
        for sdk_message, expected in (
            ("Doesn't contain a decryption key", "stored access token is missing its decryption-key separator"),
            ('HTTP status client error (401 Unauthorized): {"error":"invalid_client"}',
             "credential rejected, HTTP 401"),
            ("error sending request for url: dns error", "DNS lookup failed"),
            ("error sending request for url: invalid peer certificate", "TLS error"),
            ("HTTP status server error (503 Service Unavailable)", "HTTP 503"),
            ("The decryption operation failed", "SDK reported a decryption error"),
        ):
            with self.subTest(expected=expected):
                self.client.auth().login_access_token.side_effect = RuntimeError(
                    f"{sdk_message}\nsensitive-response fake-token")
                with self.assertRaises(ConnectionCheckError) as raised:
                    check_connection(self.config)
                diagnostic = str(raised.exception)
                self.assertIn("during identity login", diagnostic)
                self.assertIn(expected, diagnostic)
                self.assertIn("region=us, account=runtime", diagnostic)
                self.assertIn("endpoint=https://identity.bitwarden.com", diagnostic)
                self.assertRegex(diagnostic, r"elapsed=\d+ ms")
                self.assertNotIn("sensitive-response", diagnostic)
                self.assertNotIn("fake-token", diagnostic)

    def test_authentication_diagnostics_distinguish_sdk_setup(self):
        self.sdk.BitwardenClient.side_effect = RuntimeError("sensitive-response")
        with self.assertRaisesRegex(ConnectionCheckError, "during SDK initialization \\(SDK setup failed") as raised:
            check_connection(self.config)
        self.assertNotIn("sensitive-response", str(raised.exception))
        self.client.auth().login_access_token.assert_not_called()

    def test_unsuccessful_login_stops_project_access(self):
        self.client.auth().login_access_token.return_value.success = False
        with self.assertRaisesRegex(ConnectionCheckError, "SDK reported an unauthenticated response"):
            check_connection(self.config)
        self.client.projects().get.assert_not_called()

    def test_wrong_project_stops_listing(self):
        self.client.projects().get.return_value.data.id = OTHER_PROJECT
        with self.assertRaises(ConnectionCheckError):
            check_connection(self.config)
        self.client.secrets().list.assert_not_called()

    def test_denied_project_is_sanitized(self):
        self.client.projects().get.side_effect = RuntimeError("sensitive-response")
        with self.assertRaises(ConnectionCheckError) as raised:
            check_connection(self.config)
        self.assertNotIn("sensitive-response", str(raised.exception))

    def test_config_cannot_redirect_token_to_arbitrary_endpoint(self):
        self.config.write_text(json.dumps({"region": "https://example.com", "project_id": PROJECT}), encoding="utf-8")
        with self.assertRaises(ConnectionCheckError):
            check_connection(self.config)
        self.sdk.BitwardenClient.assert_not_called()

    def test_malformed_config_has_sanitized_error(self):
        self.config.write_text("sensitive-invalid-json", encoding="utf-8")
        with self.assertRaises(ConnectionCheckError) as raised:
            load_settings(self.config)
        self.assertNotIn("sensitive-invalid-json", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
