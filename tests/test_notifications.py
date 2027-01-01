"""Notification tests with mocked BWS and HTTP requests."""
import logging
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
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"}, "notifications": {
            "email": {
                "to_email": "recipient@example.com",
                "from_email": "Receipts <alerts@example.com>",
                "timeout": 10,
            },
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
        self.assertEqual(payload["subject"], "Receipt Scraper: no items found (2 errors)")
        self.assertRegex(payload["text"], r"Failed\s+: 2")
        self.assertIn("accepted by Resend", " ".join(logs.output))
        self.assertNotIn("re_test-secret", " ".join(logs.output))

    def test_summary_subject_reflects_receipt_and_error_counts(self):
        for successful, failed, subject in (
            (0, 0, "Receipt Scraper: no items found"),
            (3, 0, "Receipt Scraper: found 3 receipts"),
            (0, 2, "Receipt Scraper: no items found (2 errors)"),
            (3, 2, "Receipt Scraper: found 3 receipts (2 errors)"),
        ):
            with self.subTest(successful=successful, failed=failed):
                self.handler.successful = successful
                self.handler.failed = failed
                self.handler.send_notification(unattended=True)
                self.assertEqual(self.http.call_args.kwargs["json"]["subject"], subject)

    def test_finance_summary_and_failures(self):
        from src.finance import FinanceResult
        self.handler.failed = 0
        self.handler.finance = FinanceResult()
        for receipts, reports, expected in (
            (0, 0, "no items found"), (0, 2, "found 2 finance reports"),
            (1, 0, "found 1 receipt"), (3, 2, "found 3 receipts and 2 finance reports"),
        ):
            self.handler.successful = receipts
            self.handler.finance.counts["saved"] = reports
            self.handler.send_notification(unattended=True)
            payload = self.http.call_args.kwargs["json"]
            self.assertEqual(payload["subject"], "Receipt Scraper: " + expected)
            self.assertIn("Finance reports</h2>", payload["html"])
            self.assertNotIn("Finance reports saved=", payload["html"])
        self.handler.finance.errors.append(("id<1>", "Download", "Invalid PDF password"))
        self.handler.finance.counts["failed"] = 1
        self.handler.send_notification(unattended=True)
        payload = self.http.call_args.kwargs["json"]
        self.assertIn("(1 error)", payload["subject"])
        self.assertIn("id&lt;1&gt;", payload["html"])
        self.assertIn("Stopped early: no", payload["text"])
        for part in ("text", "html"):
            self.assertIn("Invalid PDF password", payload[part])

    def test_optional_tables_escape_fields_and_include_links(self):
        self.handler.date_parts = ["after:2026/01/01", "before:2026/02/01"]
        self.handler.scanned, self.handler.duplicates = 2, 1
        self.handler.saved = [("A <a@example.com>", "Invoice <script>", "date", "", "one.pdf", "file1"),
                              ("A", "Invoice", "date", "Vendor", "two.pdf", "file2")]
        self.handler.unresolved = [("msg1", "B", "Needs & review", "date")]
        self.handler.send_notification()
        payload = self.http.call_args.kwargs["json"]
        self.assertIn("after:2026/01/01 before:2026/02/01", payload["text"])
        self.assertIn("Duplicates      : 1", payload["text"])
        self.assertIn("Emails scanned  : 2", payload["text"])
        self.assertIn("file1/view", payload["html"])
        self.assertIn("file2/view", payload["html"])
        self.assertIn("Invoice &lt;script&gt;", payload["html"])
        self.assertIn("Needs &amp; review", payload["html"])
        self.assertIn("msg1", payload["html"])
        self.assertEqual(payload["html"].count("<table"), 2)

    def test_unattended_html_keeps_all_counts(self):
        self.handler.successful = 3
        self.handler.duplicates = 2
        self.handler.send_notification(unattended=True)
        body = self.http.call_args.kwargs["json"]["html"]
        self.assertIn('<h1 style=', body)
        self.assertIn('font-family:Arial', body)
        self.assertNotIn('<pre>', body)
        self.assertEqual(body.count("<table"), 1)
        self.assertRegex(body, r">Scanned</th>.*>Saved</th>.*>Duplicates</th>.*>Unresolved</th>.*>Failed</th>.*>Stopped early</th>")
        self.assertRegex(body, r">0</td>.*>3</td>.*>2</td>.*>0</td>.*>2</td>.*>No</td>")
        self.assertNotIn("Saved: 3", body)

    def test_unattended_email_lists_discovery_once_and_highlights_warnings(self):
        self.handler.unresolved = [("msg1", "A", "First invoice", "date"),
                                   ("msg2", "B", "Second invoice", "date")]
        self.handler.warnings = ["Warning: could not read <bill>.pdf"]
        self.handler.send_notification(unattended=True)
        payload = self.http.call_args.kwargs["json"]
        command = "python -m src.main process"
        for body in (payload["text"], payload["html"]):
            for value in ("msg1", "msg2", command):
                self.assertEqual(body.count(value), 1)
            self.assertLess(body.index("Unresolved Receipts From Approved Senders"), body.index("msg1"))
            self.assertLess(body.index("msg2"), body.index(command))
        self.assertIn("Warning: could not read <bill>.pdf", payload["text"])
        self.assertRegex(payload["html"],
                         r'<p style="[^"]*background:#fff4ce[^"]*"><strong>Warning: could not read &lt;bill&gt;\.pdf</strong>')

    def test_empty_tables_are_omitted(self):
        self.handler.date_parts = []
        self.handler.send_notification()
        payload = self.http.call_args.kwargs["json"]
        self.assertIn("All dates", payload["text"])
        self.assertNotIn("<table", payload["html"])

    def test_critical_failure_subject_and_details_are_preserved(self):
        self.handler.send_notification(RuntimeError("Drive unavailable"))
        payload = self.http.call_args.kwargs["json"]
        self.assertEqual(payload["subject"], "Receipt Scraper: Critical Error")
        self.assertIn("Drive unavailable", payload["text"])

    def test_disabled_or_missing_recipient_does_not_read_key_or_send(self):
        self.cfg.notifications.send_notifications = False
        self.handler.send_notification()
        self.cfg.notifications.send_notifications = True
        self.cfg.notifications.email.to_email = ""
        self.handler.send_notification()
        self.key.assert_not_called()
        self.http.assert_not_called()

    def test_missing_or_invalid_sender_does_not_read_key_or_report_success(self):
        for sender in ("", "bad-address", "alerts@example.com\r\nBcc:other@example.com"):
            self.cfg.notifications.email.from_email = sender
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
            path.write_text(
                "drive:\n  base_folder_id: test\nnotifications:\n"
                "  email:\n    bws_config_file: secrets/bws.json\n"
                "  telegram:\n    bws_config_file: secrets/telegram.json\n",
                encoding="utf-8",
            )
            cfg = load_config(str(path))
            self.assertEqual(cfg.notifications.email.bws_config_file, str(Path(directory) / "secrets" / "bws.json"))
            self.assertEqual(cfg.notifications.telegram.bws_config_file, str(Path(directory) / "secrets" / "telegram.json"))

    def test_circuit_breaker_uses_error_handling_threshold(self):
        cfg = AppConfig.model_validate({
            "drive": {"base_folder_id": "test"},
            "error_handling": {"max_consecutive_errors": 5},
        })
        handler = ErrorHandler(cfg)
        handler.consecutive_errors = 4
        self.assertFalse(handler.should_stop())
        handler.consecutive_errors = 5
        with self.assertLogs("src.errors.handler", level="CRITICAL"):
            self.assertTrue(handler.should_stop())

    def test_telegram_only_sends_unattended_summary(self):
        self.cfg.notifications.email.to_email = ""
        self.cfg.notifications.telegram.chat_id = -1001234567890
        self.cfg.notifications.telegram.timeout = 12
        self.key.return_value = "123456:mock-token"
        self.response.json.return_value = {"ok": True, "result": {"message_id": 1}}
        self.assertTrue(self.handler.send_notification(RuntimeError("Google authentication"), unattended=True))
        self.key.assert_called_once_with("TELEGRAM_BOT_TOKEN", Path("bws.json"))
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args, ("https://api.telegram.org/bot123456:mock-token/sendMessage",))
        request = self.http.call_args.kwargs
        self.assertEqual(request["json"]["chat_id"], -1001234567890)
        self.assertEqual(request["json"]["parse_mode"], "HTML")
        self.assertEqual(request["json"]["text"], "<b>Time range</b> · Unavailable\n"
                         "🔘 <b>Saved receipts</b> · 0\n🔴 <b>Errors</b> · 3")
        self.assertNotIn("reply_markup", request["json"])
        self.assertEqual(request["timeout"], 12)
        self.assertFalse(request["allow_redirects"])

    def test_telegram_copy_button_only_for_pending_review(self):
        self.cfg.notifications.email.to_email = ""
        self.cfg.notifications.telegram.chat_id = "@receipts"
        self.key.return_value = "123456:mock-token"
        self.response.json.return_value = {"ok": True}
        self.handler.date_parts = ["after:2026/11/17", "before:2027/01/02"]
        self.handler.failed = 0
        self.handler.saved.append(("sender", "private subject", "date", "vendor", "file", "id"))
        for unresolved, pending in [(False, False), (True, False), (False, True), (True, True)]:
            with self.subTest(unresolved=unresolved, pending=pending):
                self.handler.unresolved = [("id", "sender", "subject", "date")] if unresolved else []
                self.handler.new_senders = {"example.org": (1, "subject", "date")} if pending else {}
                self.assertTrue(self.handler.send_notification(unattended=True))
                payload = self.http.call_args.kwargs["json"]
                self.assertEqual(payload["text"], "<b>Time range</b> · Nov 17, 2026 – Jan 1, 2027\n"
                                 "🟢 <b>Saved receipts</b> · 1")
                if unresolved or pending:
                    self.assertEqual(payload["reply_markup"]["inline_keyboard"], [[{
                        "text": "Discovery required · 📋 Copy Command",
                        "copy_text": {"text": "python -m src.main process"},
                    }]])
                else:
                    self.assertNotIn("reply_markup", payload)

    def test_telegram_and_resend_are_independent(self):
        self.cfg.notifications.telegram.chat_id = "@receipts"
        for email_fails in (True, False):
            with self.subTest(email_fails=email_fails):
                self.key.side_effect = ["re_test-secret", "123456:mock-token"]
                email_error = requests.Timeout("private email request")
                telegram_error = requests.Timeout("https://api.telegram.org/bot123456:mock-token/sendMessage")
                self.response.json.return_value = {"ok": True} if email_fails else {"id": "email-id"}
                self.http.side_effect = [email_error, self.response] if email_fails else [self.response, telegram_error]
                with self.assertLogs("src.errors.handler", level="INFO") as logs:
                    self.assertTrue(self.handler.send_notification())
                self.assertNotIn("mock-token", " ".join(logs.output))
                self.assertIn("Failed to send", " ".join(logs.output))
        self.assertEqual(self.http.call_count, 4)

    def test_telegram_rejection_is_sanitized_and_warnings_are_omitted(self):
        self.cfg.notifications.email.to_email = ""
        self.cfg.notifications.telegram.chat_id = "@receipts"
        self.key.return_value = "123456:mock-token"
        self.response.json.return_value = {"ok": False, "description": "private response"}
        self.handler.warnings.append("x" * 5000)
        with self.assertLogs("src.errors.handler", level="WARNING") as logs:
            self.assertFalse(self.handler.send_notification(unattended=True))
        self.assertNotIn("private response", " ".join(logs.output))
        message = self.http.call_args.kwargs["json"]["text"]
        self.assertEqual(len(message.splitlines()), 3)
        self.assertNotIn("xxxxx", message)

    def test_telegram_token_is_redacted_from_http_debug_logs(self):
        http_logger = logging.getLogger("urllib3.connectionpool")
        with self.assertLogs(http_logger, level="DEBUG") as logs:
            http_logger.debug("POST %s HTTP/1.1", "/bot123456:mock-token/sendMessage")
        self.assertNotIn("mock-token", logs.output[0])
        self.assertIn("/bot[REDACTED]/sendMessage", logs.output[0])


if __name__ == "__main__":
    unittest.main()
