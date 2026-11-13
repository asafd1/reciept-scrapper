"""Resend notification tests: no actual email, BWS access, or HTTP requests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from config.config_schema import AppConfig
from config.loader import load_config
from src.errors.handler import ErrorHandler
from src.secrets.connection import ConnectionCheckError


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"}, "errors": {
            "notification_email": "recipient@example.com",
            "resend": {"from_email": "Receipts <alerts@example.com>", "timeout": 10},
        }})
        self.handler = ErrorHandler(self.cfg)
        self.handler.failed = 2
        self.key_patch = patch("src.errors.handler.get_secret", return_value="re_test-secret")
        self.key = self.key_patch.start()
        self.addCleanup(self.key_patch.stop)
        self.http_patch = patch("src.errors.handler.requests.post")
        self.http = self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        self.response = MagicMock(status_code=200)
        self.response.json.return_value = {"id": "email-id"}
        self.response.__enter__.return_value = self.response
        self.http.return_value = self.response

    def test_posts_plain_text_summary_with_bws_key(self):
        with self.assertLogs("src.errors.handler", level="INFO") as logs:
            self.handler.send_notification()
        self.key.assert_called_once_with("RESEND_API_KEY", Path("bws.json"))
        self.http.assert_called_once()
        args, kwargs = self.http.call_args
        self.assertEqual(args, ("https://api.resend.com/emails",))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test-secret")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["timeout"], 10)
        payload = kwargs["json"]
        self.assertEqual(payload["from"], "Receipts <alerts@example.com>")
        self.assertEqual(payload["to"], ["recipient@example.com"])
        self.assertEqual(payload["subject"], "Receipt Scraper: Processing Complete (2 errors)")
        self.assertRegex(payload["text"], r"Failed\s+: 2")
        self.assertIn("accepted by Resend", " ".join(logs.output))
        self.assertNotIn("re_test-secret", " ".join(logs.output))

    def test_critical_failure_subject_and_details_are_preserved(self):
        self.handler.send_notification(RuntimeError("Drive unavailable"))
        payload = self.http.call_args.kwargs["json"]
        self.assertEqual(payload["subject"], "Receipt Scraper: Critical Error")
        self.assertIn("Drive unavailable", payload["text"])

    def test_disabled_or_missing_recipient_does_not_read_key_or_send(self):
        self.cfg.errors.send_notifications = False
        self.handler.send_notification()
        self.cfg.errors.send_notifications = True
        self.cfg.errors.notification_email = ""
        self.handler.send_notification()
        self.key.assert_not_called()
        self.http.assert_not_called()

    def test_missing_or_invalid_sender_does_not_read_key_or_report_success(self):
        for sender in ("", "bad-address", "alerts@example.com\r\nBcc:other@example.com"):
            self.cfg.errors.resend.from_email = sender
            with self.subTest(sender=sender), self.assertLogs("src.errors.handler", level="WARNING") as logs:
                self.handler.send_notification()
            self.assertNotIn("accepted", " ".join(logs.output))
        self.key.assert_not_called()
        self.http.assert_not_called()

    def test_missing_bws_key_does_not_send_or_mask_original_error(self):
        self.key.side_effect = ConnectionCheckError("sensitive-third-party-response")
        with self.assertLogs("src.errors.handler", level="WARNING") as logs:
            self.handler.send_notification(RuntimeError("original error"))
        self.http.assert_not_called()
        self.assertEqual(self.handler.failed, 2)
        self.assertIn("BWS", " ".join(logs.output))
        self.assertNotIn("sensitive-third-party-response", " ".join(logs.output))

    def test_invalid_key_does_not_reach_http_or_logs(self):
        for key in ("", "  ", "re_key\nprivate"):
            self.key.return_value = key
            with self.subTest(key=key), self.assertLogs("src.errors.handler", level="WARNING") as logs:
                self.handler.send_notification()
            self.assertNotIn("re_key", " ".join(logs.output))
        self.http.assert_not_called()

    def test_api_rejections_and_redirects_are_not_reported_as_sent(self):
        for status in (302, 401, 403, 422, 429, 500):
            self.response.status_code = status
            with self.subTest(status=status), self.assertLogs("src.errors.handler", level="WARNING") as logs:
                self.handler.send_notification()
            output = " ".join(logs.output)
            self.assertIn(f"HTTP {status}", output)
            self.assertNotIn("accepted by", output)
        self.assertEqual(self.http.call_count, 6, "Do not retry uncertain sends automatically")

    def test_timeout_is_sanitized_and_preserves_processing_failure(self):
        self.http.side_effect = requests.Timeout("Bearer re_test-secret; private-email-content")
        with self.assertLogs("src.errors.handler", level="WARNING") as logs:
            self.handler.send_notification(RuntimeError("original failure"))
        output = " ".join(logs.output)
        self.assertIn("timed out", output)
        self.assertNotIn("re_test-secret", output)
        self.assertNotIn("private-email-content", output)
        self.assertEqual(self.handler.failed, 2)
        self.http.assert_called_once()

    def test_malformed_success_response_cannot_claim_acceptance(self):
        for payload in ({}, {"id": ""}, {"id": None}, [], None):
            self.response.json.return_value = payload
            with self.subTest(payload=payload), self.assertLogs("src.errors.handler", level="WARNING") as logs:
                self.handler.send_notification()
            self.assertNotIn("accepted by", " ".join(logs.output))
        self.response.json.side_effect = ValueError("private response")
        with self.assertLogs("src.errors.handler", level="WARNING") as logs:
            self.handler.send_notification()
        self.assertNotIn("private response", " ".join(logs.output))

    def test_notification_bws_config_is_relative_to_application_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "app.yaml"
            path.write_text("drive:\n  base_folder_id: test\nerrors:\n  resend:\n    bws_config_file: secrets/bws.json\n", encoding="utf-8")
            cfg = load_config(str(path))
            self.assertEqual(cfg.errors.resend.bws_config_file, str(Path(directory) / "secrets" / "bws.json"))


if __name__ == "__main__":
    unittest.main()
