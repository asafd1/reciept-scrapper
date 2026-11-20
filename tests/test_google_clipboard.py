"""Clipboard renewal tests: no browser, secrets service, network, or clipboard access."""
import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from google.auth.exceptions import RefreshError

from src.secrets import google_clipboard as utility
from src.secrets.connection import ConnectionCheckError


CLIENT = {'installed': {
    'client_id': 'test-client', 'client_secret': 'private-client-secret',
    'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
    'token_uri': 'https://oauth2.googleapis.com/token',
    'redirect_uris': ['http://localhost'],
}}


class ClipboardRenewalTests(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(gmail=SimpleNamespace(
            credentials_secret='CLIENT', token_secret='AUTHORIZATION',
            bws_config_file='client-bws.json', token_bws_config_file='token-bws.json',
        ))
        self.saved = {'client_id': 'test-client', 'refresh_token': 'private-refresh-token'}
        self.mocks = {}
        for name, kwargs in {
            'load_config': {'return_value': self.cfg},
            'get_google_client_config': {'return_value': CLIENT},
            'load_settings': {'return_value': ('us', 'project-id')},
            'InstalledAppFlow': {},
            '_clipboard': {},
            'get_json_secret': {'return_value': self.saved},
        }.items():
            target = 'src.secrets.google_clipboard.' + name
            patcher = patch(target, **kwargs)
            self.mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.flow = self.mocks['InstalledAppFlow'].from_client_config.return_value
        self.flow.run_local_server.return_value = SimpleNamespace(refresh_token='private-refresh-token')
        patcher = patch('google.oauth2.credentials.Credentials.refresh')
        self.refresh = patcher.start()
        self.addCleanup(patcher.stop)

    def run_renew(self, answers=('',)):
        output = io.StringIO()
        with redirect_stdout(output), patch('builtins.input', side_effect=answers):
            utility.renew('custom-config.yaml')
        return output.getvalue()

    def test_signin_clipboard_and_readback_work_without_writer_or_credential_files(self):
        with patch('src.secrets.connection.prepare_json_secret_update') as writer, patch('builtins.open', side_effect=AssertionError('No credential files')):
            output = self.run_renew()
        writer.assert_not_called()
        self.mocks['load_config'].assert_called_once_with('custom-config.yaml')
        self.mocks['get_google_client_config'].assert_called_once_with('CLIENT', Path('client-bws.json'))
        self.mocks['InstalledAppFlow'].from_client_config.assert_called_once_with(CLIENT, utility.SCOPES)
        options = self.flow.run_local_server.call_args.kwargs
        self.assertEqual(options['access_type'], 'offline')
        self.assertEqual(options['prompt'], 'consent')
        self.assertEqual(options['port'], 0)
        self.assertIsNone(options['authorization_prompt_message'])
        self.assertIn('Bitwarden vault: https://vault.bitwarden.com', output)
        self.mocks['get_json_secret'].assert_called_once_with('AUTHORIZATION', Path('token-bws.json'))
        self.refresh.assert_called_once()
        copied = self.mocks['_clipboard'].call_args_list[0].args[0]
        payload = json.loads(copied)
        self.assertEqual(payload['refresh_token'], 'private-refresh-token')
        self.assertEqual(payload['client_id'], 'test-client')
        self.assertEqual(payload['scopes'], utility.SCOPES)
        for key in ('client_secret', 'token', 'expiry'):
            self.assertNotIn(key, payload)
        self.mocks['_clipboard'].assert_called_with(copied, clear=True)
        for marker in ('private-refresh-token', 'private-client-secret'):
            self.assertNotIn(marker, output)
        for message in ('AUTHORIZATION', 'project-id', 'Verified:', 'Win+V', 'Clipboard cleanup complete'):
            self.assertIn(message, output)

    def test_retries_when_secret_not_saved_yet(self):
        self.mocks['get_json_secret'].side_effect = [
            {'client_id': 'test-client', 'refresh_token': 'old-token'}, self.saved,
        ]
        output = self.run_renew(('', ''))
        self.assertIn('does not contain the new authorization yet', output)
        self.assertEqual(self.mocks['get_json_secret'].call_count, 2)
        self.assertEqual(self.mocks['_clipboard'].call_count, 2)
        self.refresh.assert_called_once()

    def test_failed_bws_login_falls_back_without_machine_token_and_tests_google(self):
        self.mocks['get_google_client_config'].side_effect = ConnectionCheckError('BWS authentication failed.')
        with patch.object(utility, '_manual_client', return_value=CLIENT) as manual:
            output = self.run_renew()
        manual.assert_called_once_with('CLIENT', Path('client-bws.json'))
        self.mocks['get_json_secret'].assert_not_called()
        self.refresh.assert_called_once()
        self.assertIn('Google accepted the new refresh token', output)
        self.assertIn('automatic vault verification was unavailable', output)
        self.assertNotIn('Bitwarden contains the new authorization', output)
        self.assertNotIn('private-refresh-token', output)

    def test_manual_client_reads_validates_and_clears_client_without_printing_it(self):
        raw = json.dumps(CLIENT)
        output = io.StringIO()
        with patch.object(utility, '_read_clipboard', return_value=raw), patch('builtins.input', return_value=''), redirect_stdout(output):
            result = utility._manual_client('CLIENT', Path('client-bws.json'))
        self.assertEqual(result, CLIENT)
        self.mocks['_clipboard'].assert_called_once_with(raw, clear=True)
        self.assertIn('CLIENT', output.getvalue())
        self.assertNotIn('private-client-secret', output.getvalue())

    def test_manual_client_retries_invalid_clipboard_without_leaking_contents(self):
        output = io.StringIO()
        with patch.object(utility, '_read_clipboard', side_effect=['private-not-json', json.dumps(CLIENT)]), patch('builtins.input', return_value=''), redirect_stdout(output):
            result = utility._manual_client('CLIENT', Path('client-bws.json'))
        self.assertEqual(result, CLIENT)
        self.assertIn('not valid Google OAuth client JSON', output.getvalue())
        self.assertNotIn('private', output.getvalue())

    def test_manual_client_can_cancel_before_reading_clipboard(self):
        with patch.object(utility, '_read_clipboard') as read, patch('builtins.input', return_value='q'), redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                utility._manual_client('CLIENT', Path('client-bws.json'))
        read.assert_not_called()
        self.flow.run_local_server.assert_not_called()

    def test_cancel_and_interrupt_clear_clipboard_without_verification(self):
        for answer in ('q', KeyboardInterrupt(), EOFError()):
            with self.subTest(answer=type(answer).__name__):
                self.mocks['_clipboard'].reset_mock()
                try:
                    self.run_renew((answer,))
                except (KeyboardInterrupt, EOFError):
                    pass
                self.assertTrue(self.mocks['_clipboard'].call_args.kwargs['clear'])
        self.refresh.assert_not_called()

    def test_readback_failure_can_retry_without_repeating_google_consent(self):
        self.mocks['get_json_secret'].side_effect = [ConnectionCheckError('BWS request timed out.'), self.saved]
        output = self.run_renew(('', ''))
        self.assertIn('Your new authorization is still on the clipboard', output)
        self.flow.run_local_server.assert_called_once()
        self.refresh.assert_called_once()

    def test_missing_refresh_token_does_not_change_clipboard(self):
        self.flow.run_local_server.return_value.refresh_token = None
        with self.assertRaises(ConnectionCheckError):
            self.run_renew()
        self.mocks['_clipboard'].assert_not_called()

    def test_refresh_failure_still_clears_clipboard(self):
        self.refresh.side_effect = RefreshError('private-error', {'error': 'invalid_grant'})
        with self.assertRaises(RefreshError):
            self.run_renew()
        self.assertTrue(self.mocks['_clipboard'].call_args.kwargs['clear'])

    def test_cleanup_failure_reminds_user_without_exposing_error(self):
        self.mocks['_clipboard'].side_effect = [None, RuntimeError('private')]
        output = self.run_renew()
        self.assertIn('Could not clear the clipboard automatically', output)
        self.assertNotIn('private', output)

    def test_main_sanitizes_unexpected_failures(self):
        output = io.StringIO()
        with patch.object(utility.sys, 'argv', ['utility']), patch.object(utility.sys, 'platform', 'win32'), patch.object(utility.sys.stdin, 'isatty', return_value=True), patch.object(utility, 'renew', side_effect=RefreshError('private', {'error': 'invalid_grant'})), redirect_stderr(output):
            result = utility.main()
        self.assertEqual(result, 1)
        self.assertIn('invalid_grant', output.getvalue())
        self.assertNotIn('private', output.getvalue())


class ClipboardBridgeTests(unittest.TestCase):
    @patch('src.secrets.google_clipboard.subprocess.run')
    def test_read_clipboard_captures_without_printing(self, run):
        run.return_value = Mock(returncode=0, stdout='private-json')
        output = io.StringIO()
        with redirect_stdout(output):
            value = utility._read_clipboard()
        self.assertEqual(value, 'private-json')
        self.assertEqual(output.getvalue(), '')
        self.assertTrue(run.call_args.kwargs['capture_output'])

    @patch('src.secrets.google_clipboard.subprocess.run')
    def test_secret_uses_stdin_and_clear_is_conditional(self, run):
        run.return_value.returncode = 0
        # Undo the high-level mock used only in ClipboardRenewalTests.
        utility._clipboard('private-value')
        args, kwargs = run.call_args
        self.assertNotIn('private-value', repr(args))
        self.assertEqual(kwargs['input'], 'private-value')
        self.assertTrue(kwargs['capture_output'])
        utility._clipboard('private-value', clear=True)
        command = run.call_args.args[0][-1]
        self.assertIn('(Get-Clipboard -Raw) -ceq $value', command)
        self.assertIn("Set-Clipboard -Value ''", command)

    @patch('src.secrets.google_clipboard.subprocess.run')
    def test_clipboard_error_hides_powershell_output(self, run):
        run.return_value = Mock(returncode=1, stdout='private', stderr='private')
        with self.assertRaises(ConnectionCheckError) as error:
            utility._clipboard('private')
        self.assertNotIn('private', str(error.exception))


if __name__ == '__main__':
    unittest.main()
