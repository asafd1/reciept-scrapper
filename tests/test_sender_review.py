import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from config.config_schema import AppConfig
from config.loader import save_sender_decision
from src.main import _run
from src.errors.handler import ErrorHandler


class SenderReviewTests(unittest.TestCase):
    def test_save_preserves_config_and_adds_both_lists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text('email:\n  # Keep this comment\n  include_senders: []\n  exclude_senders:\n    - old.example\nother: true\n', encoding='utf-8')
            save_sender_decision(str(path), 'include_senders', 'one@example.com')
            save_sender_decision(str(path), 'exclude_senders', 'two@example.com')
            text = path.read_text(encoding='utf-8')
            self.assertIn('# Keep this comment', text)
            self.assertIn('one@example.com', text)
            self.assertIn('two@example.com', text)
            self.assertIn('old.example', text)
            self.assertIn('other: true', text)

    def test_review_saves_decision_and_processes_approved_message_in_dry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text('email:\n  include_senders: []\n', encoding='utf-8')
            cfg = AppConfig.model_validate({'drive': {'base_folder_id': 'root'}})
            message = Mock(id='m1')
            message.get_from.return_value = 'Billing <new@example.com>'
            message.get_subject.return_value = 'Receipt'
            message.get_date_str.return_value = 'today'
            processor = Mock()
            processor.get_receipt_threads.side_effect = [[], [{'thread_id': 't', 'messages': [message]}]]
            resolver = Mock()
            resolver.resolve.return_value = []
            with patch('src.main.sys.stdin.isatty', return_value=True), patch('src.main.click.prompt', return_value='include'), patch('src.main.extract_attachments', return_value=[]):
                _run(processor, Mock(), ErrorHandler(cfg), cfg, True, resolver, config_path=str(path))
            self.assertIn('example.com', path.read_text(encoding='utf-8'))
            resolver.resolve.assert_called_once()
            processor.mark_message_as_processed.assert_not_called()
