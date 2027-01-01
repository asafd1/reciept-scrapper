import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from click.testing import CliRunner
from google.auth.exceptions import RefreshError
from config.config_schema import AppConfig
from src.bill_report import sync_drive
from src.errors.handler import ErrorHandler
from src.main import _check_recurring_bills, _run, cli
from src.secrets.connection import ConnectionCheckError, _read_token
from src.vendors.service import DiscoveryRequired


class UnattendedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = AppConfig.model_validate({'drive': {'base_folder_id': 'root'}, 'vendors': {'directory': self.tmp.name}})

    def test_unresolved_continues_without_label_and_does_not_enter_email(self):
        processor, storage, resolver = Mock(), Mock(), Mock()
        a, b = Mock(), Mock()
        a.id, b.id = 'abc123', 'def456'
        for m in (a, b):
            m.get_subject.return_value = 'private body marker'
            m.get_from.return_value = 'Person <person@example.com>'
        processor.get_receipt_threads.return_value = [{'thread_id': 't', 'messages': [a, b]}]
        resolver.resolve.side_effect = [DiscoveryRequired('secret exception'), DiscoveryRequired('broken')]
        handler = ErrorHandler(self.cfg)
        with patch('src.main.extract_attachments', return_value=[]):
            _run(processor, storage, handler, self.cfg, False, resolver, unattended=True)
        self.assertEqual(handler.scanned, 2)
        self.assertEqual(len(handler.unresolved), 2)
        self.assertEqual(handler.failed, 0)
        processor.mark_message_as_processed.assert_not_called()
        body = handler._unattended_body(False)
        self.assertIn('Unresolved: 2', body)
        self.assertNotIn('abc123', body)
        self.assertNotIn('secret exception', body)
        self.assertNotIn('private body marker', body)

    def test_pending_domains_repeat_without_processing_and_use_latest_subject(self):
        self.cfg.notifications.send_notifications = True
        self.cfg.notifications.email.to_email = 'recipient@example.com'
        self.cfg.email.include_senders = []
        self.cfg.email.exclude_senders = ['blocked.org']
        headers = [('a@EXAMPLE.org', 'Old'), ('b@example.org', 'New <invoice>'), ('c@blocked.org', 'Ignored')]
        messages = [{'id': str(i), 'threadId': str(i), 'internalDate': str(1000000 + i * 1000),
                     'payload': {'headers': [{'name': 'From', 'value': address},
                                             {'name': 'Subject', 'value': subject}]}}
                    for i, (address, subject) in enumerate(headers)]
        with patch('src.main.load_config', return_value=self.cfg), patch('src.main._setup_logging'), \
                patch('src.main.GmailClient') as client, patch('src.main.DriveStorage'), \
                patch('src.main.ReceiptResolver') as resolver, \
                patch.object(ErrorHandler, '_send_email') as send, patch.dict(os.environ, BILL_DATA_DIR='', STATE_DIRECTORY=''):
            api = client.return_value.gmail.users.return_value.messages.return_value
            api.list.return_value.execute.return_value = {'messages': messages}
            api.get.return_value.execute.side_effect = messages * 3
            for _ in range(3):
                result = CliRunner().invoke(cli, ['process', '--unattended'])
                self.assertEqual(result.exit_code, 0, result.output)
                if send.call_count == 2:
                    self.cfg.email.exclude_senders.append('example.org')
            resolver.return_value.resolve.assert_not_called()
            api.modify.assert_not_called()
            self.assertTrue(all(call.kwargs['format'] == 'metadata' for call in api.get.call_args_list))
            self.assertEqual(send.call_count, 3)
            for call in send.call_args_list[:2]:
                _, _, plain, markup = call.args
                self.assertIn('Scanned: 0', plain)
                self.assertIn('example.org | 2 message(s) | New <invoice>', plain)
                self.assertIn('New &lt;invoice&gt;', markup)
                self.assertEqual(markup.count('example.org'), 1)
                self.assertNotIn('blocked.org', markup)
                self.assertLess(markup.index('New Senders'), markup.index('python -m src.main process'))
            self.assertNotIn('New Senders', send.call_args.args[-1])

    def test_unattended_sends_once_after_startup_failure(self):
        with patch('src.main.load_config', return_value=self.cfg), patch('src.main._setup_logging'), patch('src.main.VendorRegistry'), patch('src.main.GmailClient') as client, patch.object(ErrorHandler, 'send_notification', return_value=True) as notify:
            client.return_value.authenticate.side_effect = RuntimeError('sensitive')
            result = CliRunner().invoke(cli, ['process', '--unattended'])
        self.assertEqual(result.exit_code, 1)
        notify.assert_called_once()
        self.assertNotIn('sensitive', result.output)

    def test_refresh_diagnostic_reaches_logs_and_both_email_formats(self):
        self.cfg.notifications.send_notifications = True
        self.cfg.notifications.email.to_email = 'recipient@example.com'
        failure = RefreshError('Bearer secret-token', {
            'error': 'invalid_grant',
            'error_description': 'Token has been expired or revoked.',
            'refresh_token': 'secret-refresh',
        })
        with patch('src.main.load_config', return_value=self.cfg), patch('src.main._setup_logging'), patch('src.main.VendorRegistry'), patch('src.main.GmailClient') as client, patch('src.secrets.rotation.rotation_notice', return_value=None), patch.object(ErrorHandler, '_send_email') as send, patch('src.main._run') as run:
            client.return_value.authenticate.side_effect = failure
            with self.assertLogs('src.main', level='ERROR') as logs:
                result = CliRunner().invoke(cli, ['process', '--unattended'])
        self.assertEqual(result.exit_code, 1)
        run.assert_not_called()
        send.assert_called_once()
        _, _, text_body, html_body = send.call_args.args
        for output in ('\n'.join(logs.output), text_body, html_body):
            self.assertIn('Google authentication', output)
            self.assertIn('RefreshError: invalid_grant', output)
            self.assertIn('expired or been revoked', output)
            self.assertNotIn('secret-token', output)
            self.assertNotIn('secret-refresh', output)
            self.assertNotIn('Bearer', output)
            self.assertNotIn('Traceback', output)

    def test_notification_delivery_failure_returns_nonzero(self):
        with patch('src.main.load_config', return_value=self.cfg), patch('src.main._setup_logging'), patch('src.main.VendorRegistry'), patch('src.main.GmailClient'), patch('src.main.DriveStorage') as drive, patch('src.main.EmailProcessor'), patch('src.main.ReceiptResolver'), patch('src.main._run'), patch.object(ErrorHandler, 'send_notification', return_value=False) as notify:
            drive.return_value.validate.return_value = True
            result = CliRunner().invoke(cli, ['process', '--unattended'])
        self.assertEqual(result.exit_code, 1)
        notify.assert_called_once()

    def test_warning_reaches_unattended_summary(self):
        with patch('src.main.load_config', return_value=self.cfg), patch('src.main._setup_logging'), patch('src.main.VendorRegistry'), patch('src.main.GmailClient'), patch('src.main.DriveStorage') as drive, patch('src.main.EmailProcessor'), patch('src.main.ReceiptResolver'), patch('src.main._run'), patch('src.secrets.rotation.rotation_notice', return_value='expiry warning'), patch.object(ErrorHandler, 'send_notification', autospec=True, return_value=True) as notify:
            drive.return_value.validate.return_value = True
            result = CliRunner().invoke(cli, ['process', '--unattended'])
        self.assertEqual(result.exit_code, 0)
        self.assertIn('expiry warning', notify.call_args.args[0]._unattended_body(None))

    def test_recurring_bill_import_runs_before_unattended_notification(self):
        self.cfg.notifications.send_notifications = True
        self.cfg.notifications.email.to_email = 'recipient@example.com'
        for vendor, days in (('mei-avivim', 90), ('arnona-tel-aviv', 75)):
            Path(self.tmp.name, f'{vendor}.yaml').write_text(
                f'id: {vendor}\nname: {vendor}\nmatch: {{senders: [bills@example.com]}}\nrecurring_bill_days: {days}\n',
                encoding='utf-8',
            )
        with (
            patch.dict(os.environ, {'STATE_DIRECTORY': self.tmp.name, 'BILL_DATA_DIR': ''}),
            patch('src.main.load_config', return_value=self.cfg),
            patch('src.main._setup_logging'),
            patch('src.main.GmailClient') as client,
            patch('src.main.DriveStorage'),
            patch('src.main._run'),
            patch('src.secrets.rotation.rotation_notice', return_value=None),
            patch('src.bill_report.sync_drive', wraps=sync_drive) as sync,
            patch.object(ErrorHandler, '_send_email') as send,
        ):
            drive = client.return_value.drive.files.return_value
            drive.list.return_value.execute.return_value = {'files': [{
                'id': 'water', 'name': 'mei-avivim.pdf', 'mimeType': 'application/pdf',
                'version': '1', 'createdTime': '2026-11-28T00:00:00Z',
            }]}
            drive.get_media.return_value.execute.return_value = b'unreadable PDF'
            with patch('src.bill_report.date', wraps=date) as clock:
                clock.today.return_value = date(2026, 11, 28)
                result = CliRunner().invoke(cli, ['process', '--unattended'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(sync.call_args.kwargs['lookback_days'], 90)
        send.assert_called_once()
        _, _, text, html = send.call_args.args
        for body in (text, html):
            self.assertIn('property number', body)
            self.assertIn('mei-avivim.pdf', body)
            self.assertIn('arnona-tel-aviv has no dated bill', body)

    def test_explicit_empty_legacy_map_disables_vendor_thresholds(self):
        Path(self.tmp.name, 'mei-avivim.yaml').write_text(
            'id: mei-avivim\nname: Mei Avivim\nmatch: {senders: [bills@example.com]}\nrecurring_bill_days: 75\n',
            encoding='utf-8',
        )
        self.cfg.notifications.recurring_bill_days = {}
        handler = ErrorHandler(self.cfg)
        with (patch('src.bill_report.sync_drive', return_value=(0, 0, 0)) as sync,
              self.assertLogs('src.main', level='WARNING')):
            self.assertFalse(_check_recurring_bills(Mock(), self.cfg, Path(self.tmp.name), handler))
        self.assertEqual(sync.call_args.kwargs['lookback_days'], 0)
        self.assertEqual(handler.warnings, [])

    def test_interactive_warning_reaches_stdout(self):
        with patch('src.main._load_and_log', return_value=self.cfg), patch('src.secrets.rotation.rotation_notice', return_value='expiry warning'), patch('src.main.GmailClient'), patch('src.main.DriveStorage'), patch('src.main.EmailProcessor'), patch('src.main.ReceiptResolver'), patch('src.main._run'):
            result = CliRunner().invoke(cli, ['process', '--dry-run'])
        self.assertEqual(result.exit_code, 0)
        self.assertIn('expiry warning', result.output)

    def test_linux_credential_and_missing_credential(self):
        with patch('src.secrets.connection.sys.platform', 'linux'), patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': self.tmp.name}):
            with self.assertRaises(ConnectionCheckError):
                _read_token()
            Path(self.tmp.name, 'bws-token').write_text('token-value\n', encoding='utf-8')
            self.assertEqual(_read_token(), 'token-value')
            with self.assertRaises(ConnectionCheckError):
                _read_token('provisioning')


if __name__ == '__main__':
    unittest.main()
