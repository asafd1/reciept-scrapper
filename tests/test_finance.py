import io
import unittest
from unittest.mock import Mock, patch

from pypdf import PdfWriter

from config.config_schema import AppConfig
from src import finance
from src.vendors.schema import Vendor


class FinanceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig(drive={"base_folder_id": "receipts"})
        self.message = Mock(id="first")
        self.message.get_from.return_value = 'Example Broker <no-reply@roeto.co.il>'
        self.message.get_subject.return_value = "דוח ריכוז תוכניות תקופתי"
        self.message.get_body.return_value = '<b>לכבוד One,</b><a href="https://app.roeto.co.il/report-download/test">PDF</a>'
        self.registry = Mock()
        self.registry.vendors = {"example": Vendor(
            id="example", name="Example Broker",
            match={"sender_names": ["Example Broker"], "senders": ["no-reply@roeto.co.il"],
                   "subject_pattern": "^" + self.message.get_subject() + "$"},
            allowed_hosts=["app.roeto.co.il"],
            recipient_pattern=r"לכבוד\s+([^,]+),",
            recipients={"a": {"greeting_names": ["One"]}, "b": {"greeting_names": ["Two"]}},
        )}

    def test_routing(self):
        self.assertTrue(finance.reserved(self.message))
        vendor = finance.match_report(self.registry, self.message)
        self.assertEqual(vendor.id, "example")
        for name, alias in (("One", "a"), ("Two", "b")):
            self.message.get_body.return_value = f"<b>לכבוד {name},</b>"
            self.assertEqual(finance.recipient_for(self.message, vendor), alias)
        self.message.get_body.return_value = "לכבוד Other,"
        with self.assertRaises(ValueError):
            finance.recipient_for(self.message, vendor)
        self.message.get_from.return_value = 'Other <no-reply@roeto.co.il>'
        self.assertIsNone(finance.match_report(self.registry, self.message))

    def test_vendor_specific_recipient(self):
        vendor = self.registry.vendors["example"]
        other = vendor.model_copy(update={"id": "other", "recipient_pattern": r"Member: (\w+)"})
        other.recipients = {"b": vendor.recipients["a"]}
        self.message.get_body.return_value = "לכבוד One, Member: One"
        self.assertEqual(finance.recipient_for(self.message, vendor), "a")
        self.assertEqual(finance.recipient_for(self.message, other), "b")
        with self.assertRaises(ValueError):
            finance.recipient_for(self.message,
                                  other.model_copy(update={"recipient_pattern": None}))

    def test_duplicate_greetings(self):
        vendor = self.registry.vendors["example"]
        vendor.recipients["b"].greeting_names = ["One"]
        with self.assertRaises(ValueError):
            finance.validate_recipients(vendor)

    def test_folder(self):
        storage = Mock()
        storage._list_files.return_value = []
        self.assertIsNone(finance.folder(storage, "root", "Reports", True))
        storage._create_folder.assert_not_called()
        storage._create_folder.return_value = "new"
        self.assertEqual(finance.folder(storage, "root", "Reports"), "new")
        storage._list_files.return_value = [{"id": "new"}]
        self.assertEqual(finance.folder(storage, "root", "Reports"), "new")
        storage._create_folder.assert_called_once()
        storage._list_files.return_value *= 2
        with self.assertRaises(ValueError):
            finance.folder(storage, "root", "Reports")

    @patch("src.finance.validate_url")
    @patch("src.finance.get_secret", return_value="0123")
    @patch("src.finance.bounded_request")
    def test_password_form(self, request, secret, validate):
        vendor = finance.match_report(self.registry, self.message)
        vendor.recipients["a"].password_secret = "TEST_KEY"
        action = "/api/getClientPublicReport/" + "a" * 36
        form = f'<form method="post" action="{action}"><input type="password" name="password"></form>'
        request.side_effect = [form.encode(), b"%PDF-test"]
        self.assertEqual(finance.download_report(vendor, "a", self.message, self.cfg), b"%PDF-test")
        secret.assert_called_once_with("TEST_KEY", finance.Path(self.cfg.gmail.bws_config_file))
        self.assertEqual(request.call_args.args[1:3], ("POST", "https://app.roeto.co.il" + action))
        self.assertEqual(request.call_args.kwargs["data"], {"password": "0123"})
        request.side_effect = [form.replace(action, "https://example.org/").encode()]
        with self.assertRaises(finance.ReportError):
            finance.download_report(vendor, "a", self.message, self.cfg)
        secret.assert_called_once()

    @patch("src.finance.download_report")
    def test_retry_and_revision(self, download):
        vendor = finance.match_report(self.registry, self.message)
        storage = Mock()
        existing = []
        storage._list_files.side_effect = lambda query: [{"id": "folder"}] if "mimeType" in query else existing
        def save(parent, name, data, mime, props):
            existing.append({"name": name, "appProperties": props})
        storage.save_file.side_effect = save
        def run():
            return finance.archive(storage, "root", vendor, "a", self.message, "2026-12", self.cfg)
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        stream = io.BytesIO()
        writer.write(stream)
        download.return_value = stream.getvalue()
        self.assertEqual(run(), "saved")
        self.assertEqual(run(), "duplicate")
        download.assert_called_once()
        self.message.id = "second"
        self.assertEqual(run(), "duplicate")
        writer.add_blank_page(width=100, height=100)
        stream = io.BytesIO()
        writer.write(stream)
        download.return_value = stream.getvalue()
        self.assertEqual(run(), "saved")
        self.assertEqual(len(existing), 2)
        self.assertTrue(existing[1]["name"].endswith(" (2).pdf"))
