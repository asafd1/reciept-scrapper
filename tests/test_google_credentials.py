"""BWS-only OAuth tests; browser and network operations are mocked."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch, call

from src.gmail.client import GmailClient, SCOPES
from src.secrets.connection import ConnectionCheckError
from src.secrets.google import credentials_from_token_info, validate_google_client

CLIENT = {"installed": {
    "client_id": "test-client", "client_secret": "bws-test-secret",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "redirect_uris": ["http://localhost"],
}}
TOKEN = {"client_id": "test-client", "refresh_token": "fake-refresh"}


class GoogleCredentialsTests(unittest.TestCase):
    def setUp(self):
        self.client = GmailClient("GOOGLE_OAUTH_CLIENT_JSON", "GOOGLE_OAUTH_AUTHORIZED_USER_JSON")
        self.creds = MagicMock(valid=True, refresh_token="fake-refresh")
        provider = patch("src.gmail.client.get_google_client_config", return_value=CLIENT)
        self.provider = provider.start()
        self.addCleanup(provider.stop)
        authorization = patch("src.gmail.client.get_google_authorization", return_value=self.creds)
        self.authorization = authorization.start()
        self.addCleanup(authorization.stop)

    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.build")
    def test_normal_auth_reads_both_bws_projects_without_files_or_writer(self, build, writer):
        with patch("builtins.open", side_effect=AssertionError("No credential files")):
            self.client.authenticate()
        self.provider.assert_called_once()
        self.authorization.assert_called_once_with(CLIENT["installed"], self.client.token_secret,
                                                    self.client.token_bws_config_file, SCOPES)
        writer.assert_not_called()
        self.assertEqual(build.call_count, 2)

    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.build")
    @patch("src.gmail.client.Request")
    def test_access_token_refresh_is_memory_only(self, request, build, writer):
        self.creds.valid = False
        with patch("builtins.open", side_effect=AssertionError("No token files")):
            self.client.authenticate()
        self.creds.refresh.assert_called_once_with(request.return_value)
        self.creds.to_json.assert_not_called()
        writer.assert_not_called()

    @patch("src.gmail.client.InstalledAppFlow.from_client_config")
    @patch("src.gmail.client.build")
    def test_missing_bws_authorization_has_no_file_fallback_or_automatic_consent(self, build, flow):
        self.authorization.side_effect = ConnectionCheckError("BWS authorization missing")
        with self.assertRaises(ConnectionCheckError):
            self.client.authenticate()
        build.assert_not_called()
        flow.assert_not_called()

    @patch("src.gmail.client.build")
    def test_refresh_token_rotation_stops_processing(self, build):
        self.creds.valid = False
        self.creds.refresh.side_effect = lambda request: setattr(self.creds, "refresh_token", "rotated-refresh")
        with self.assertRaises(ConnectionCheckError):
            self.client.authenticate()
        build.assert_not_called()

    @patch("src.gmail.client.remove_provisioning_token")
    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.build")
    @patch("src.gmail.client.InstalledAppFlow.from_client_config")
    def test_explicit_consent_saves_only_through_separate_bws_writer(self, flow, build, prepare, remove):
        creds = MagicMock()
        creds.to_json.return_value = json.dumps(TOKEN)
        flow.return_value.run_local_server.return_value = creds
        self.client.authenticate(reauthorize=True)
        prepare.assert_called_once_with(self.client.token_secret, self.client.token_bws_config_file)
        flow.assert_called_once_with(CLIENT, SCOPES)
        flow.return_value.run_local_server.assert_called_once_with(port=0, prompt="consent")
        creds.to_json.assert_called_once_with(strip=["client_secret"])
        prepare.return_value.assert_called_once_with(TOKEN)
        remove.assert_called_once()
        self.authorization.assert_not_called()

    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.InstalledAppFlow.from_client_config")
    def test_missing_provisioning_token_stops_before_consent(self, flow, prepare):
        prepare.side_effect = ConnectionCheckError("Provisioning token missing")
        with self.assertRaises(ConnectionCheckError):
            self.client.authenticate(reauthorize=True)
        flow.assert_not_called()

    @patch("src.gmail.client.remove_provisioning_token")
    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.InstalledAppFlow.from_client_config")
    def test_failed_consent_does_not_update_bws(self, flow, prepare, remove):
        flow.return_value.run_local_server.side_effect = RuntimeError("Consent failed")
        with self.assertRaises(RuntimeError):
            self.client.authenticate(reauthorize=True)
        prepare.return_value.assert_not_called()
        remove.assert_not_called()

    @patch("src.gmail.client.remove_provisioning_token")
    @patch("src.gmail.client.prepare_json_secret_update")
    @patch("src.gmail.client.InstalledAppFlow.from_client_config")
    def test_failed_save_does_not_remove_provisioning_credential(self, flow, prepare, remove):
        flow.return_value.run_local_server.return_value.to_json.return_value = json.dumps(TOKEN)
        prepare.return_value.side_effect = ConnectionCheckError("Write denied")
        with self.assertRaises(ConnectionCheckError):
            self.client.authenticate(reauthorize=True)
        remove.assert_not_called()

    def test_client_secret_merged_only_in_memory_using_google_library(self):
        info = dict(TOKEN)
        creds = credentials_from_token_info(info, CLIENT["installed"], SCOPES)
        self.assertEqual(creds.client_secret, "bws-test-secret")
        self.assertEqual(creds.refresh_token, "fake-refresh")
        self.assertEqual(info, TOKEN)

    def test_wrong_client_or_missing_refresh_token_is_rejected(self):
        for info in ({"client_id": "other", "refresh_token": "fake"}, {"client_id": "test-client"}):
            with self.subTest(info=info), self.assertRaises(ConnectionCheckError):
                credentials_from_token_info(info, CLIENT["installed"])

    @patch("src.main.GmailClient")
    @patch("src.main._load_and_log")
    def test_authorize_command_uses_bws_without_inbox_operations(self, load_config, client):
        from click.testing import CliRunner
        from src.main import cli
        load_config.return_value = SimpleNamespace(gmail=SimpleNamespace(
            credentials_secret="GOOGLE_OAUTH_CLIENT_JSON", token_secret="GOOGLE_OAUTH_AUTHORIZED_USER_JSON",
            bws_config_file="bws.json", token_bws_config_file="bws-google-auth.json"))
        result = CliRunner().invoke(cli, ["authorize-google"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(client.return_value.method_calls, [call.authenticate(reauthorize=True)])
        self.assertIn("Revoke the temporary", result.output)

    def test_invalid_client_json_error_contains_no_values(self):
        with self.assertRaises(ConnectionCheckError) as raised:
            validate_google_client({"installed": {"client_secret": "private-invalid-value"}})
        self.assertNotIn("private-invalid-value", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
