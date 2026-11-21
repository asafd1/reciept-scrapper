from __future__ import annotations

import base64
import hashlib
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from email.header import Header
from unittest.mock import MagicMock, Mock, patch

from click.testing import CliRunner
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from config.config_schema import AppConfig
from src.bill_parsing import ParsedDocument
from src.errors.handler import ErrorHandler
from src.gmail.processor import EmailMessage
from src.main import _run
from src.receipts import prepare_receipt, safe_component
from src.storage.drive import DriveStorage
from src.vendors.schema import Vendor


def pdf(text="Invoice date: 31/12/2025; Invoice number: INV-123"):
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 700 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def message(sender="Billing <billing@example.com>"):
    return EmailMessage({"id": "message1", "payload": {"mimeType": "text/html", "headers": [
        {"name": "From", "value": sender},
        {"name": "Date", "value": "Fri, 02 Jan 2026 10:00:00 +0200"},
    ], "body": {"data": base64.urlsafe_b64encode(b"Issued: 15.11.2025, Doc: X-123").decode()}}})


def vendor(**overrides):
    raw = {"id": "example", "name": "Example", "display_name": "ספק לדוגמה", "match": {"senders": ["@example.com"]},
           "allowed_hosts": ["example.com"], "steps": [{"action": "request", "value": "{url}"}]}
    raw.update(overrides)
    return Vendor.model_validate(raw)


class ReceiptMetadataTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "root"}})

    def receipt(self, data=None, **metadata):
        return prepare_receipt({"name": "invoice.pdf", "data": data if data is not None else pdf(),
                                "content_type": "application/pdf", **metadata}, message(), self.cfg, vendor())

    def test_real_pdf_issue_date_overrides_email_year_and_extracts_number(self):
        receipt = self.receipt()
        self.assertEqual(receipt.date, date(2025, 12, 31))
        self.assertEqual(receipt.date_source, "document")
        self.assertEqual(receipt.filename, "ספק לדוגמה_2025_12.pdf")
        self.assertEqual(receipt.document_number, "INV-123")

    def test_due_date_and_billing_period_are_not_issue_dates(self):
        receipt = self.receipt(pdf("Due date: 01/03/2026; Billing period: 01/12/2025 - 31/12/2025"))
        self.assertEqual(receipt.date, date(2026, 1, 2))
        self.assertEqual(receipt.date_source, "email")
        self.assertEqual(receipt.filename, "ספק לדוגמה_2026_01.pdf")

    def test_scanned_pdf_falls_back_to_email_date(self):
        receipt = self.receipt(pdf(""))
        self.assertEqual(receipt.date_source, "email")

    def test_explicit_metadata_takes_priority(self):
        receipt = self.receipt(issue_date="2024-02-29", document_number="REAL-1", document_type="receipt")
        self.assertEqual(receipt.date.year, 2024)
        self.assertEqual(receipt.document_number, "REAL-1")
        self.assertEqual(receipt.document_type, "receipt")

    def test_vendor_custom_body_metadata_rules(self):
        rules = vendor(metadata={"source": "body", "issue_date_pattern": r"Issued: (\d{2}\.\d{2}\.\d{4})",
                                 "issue_date_format": "%d.%m.%Y", "document_number_pattern": r"Doc: ([\w-]+)"})
        receipt = prepare_receipt({"name": "r.pdf", "data": pdf(""), "content_type": "application/pdf"}, message(), self.cfg, rules)
        self.assertEqual(receipt.date, date(2025, 11, 15))
        self.assertEqual(receipt.document_number, "X-123")

    def test_fallback_vendor_is_sender_domain(self):
        receipt = prepare_receipt({"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}, message(), self.cfg)
        self.assertEqual(receipt.vendor_name, "example.com")
        self.assertEqual(receipt.filename, "example.com_2025_12.pdf")

    def test_cardcom_from_names_separate_issuers_and_keep_legacy_duplicate_lookup(self):
        raw = {"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}
        address = "outgoing@out.cardcom.co.il"
        encoded = Header("חנות לדוגמה", "utf-8").encode()
        first = prepare_receipt(raw, message(f"{encoded} <{address}>"), self.cfg)
        second = prepare_receipt(raw, message(f"Another Store <{address}>"), self.cfg)
        self.assertEqual(first.filename, "חנות לדוגמה_2025_12.pdf")
        self.assertNotEqual(first.vendor_key, second.vendor_key)

        client = Mock()
        files = client.drive.files.return_value
        files.list.return_value.execute.return_value = {"files": [{"id": "old"}]}
        self.assertIsNone(DriveStorage(client, self.cfg).save_receipt(first))
        query = files.list.call_args.kwargs["q"]
        self.assertIn(hashlib.sha256(b"out.cardcom.co.il").hexdigest(), query)
        self.assertIn(first.vendor_key, query)

    def test_cardcom_keeps_an_explicit_issuer_and_handles_a_missing_from_name(self):
        raw = {"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}
        address = "outgoing@out.cardcom.co.il"
        configured = prepare_receipt(raw, message(f"Cardcom <{address}>"), self.cfg, vendor())
        unnamed = prepare_receipt(raw, message(address), self.cfg)
        self.assertEqual(configured.vendor_name, "ספק לדוגמה")
        self.assertEqual(unnamed.vendor_name, "out.cardcom.co.il")

    def test_cellcom_services_share_vendor_with_separate_filenames(self):
        raw = {"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}
        sender = message("Cellcom <bills@cellcominv.co.il>")
        with patch("src.receipts.parse_pdf", side_effect=[
            ParsedDocument("statement", service="Mobile"),
            ParsedDocument("statement", service="Home Internet & TV"),
        ]):
            mobile = prepare_receipt(raw, sender, self.cfg)
            home = prepare_receipt(raw, sender, self.cfg)
        self.assertEqual(mobile.vendor_key, home.vendor_key)
        self.assertIn("Mobile", mobile.filename)
        self.assertIn("Home Internet & TV", home.filename)
        self.assertEqual(home.properties("root")["receiptService"], "Home Internet & TV")

    def test_same_content_different_message_has_same_content_hash(self):
        raw = {"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}
        first = prepare_receipt(raw, message(), self.cfg, vendor())
        other = message()
        other.id = "forwarded"
        second = prepare_receipt(raw, other, self.cfg, vendor())
        self.assertEqual(first.sha256, second.sha256)
        self.assertNotEqual(first.source_key, second.source_key)

    def test_multiple_attachments_have_separate_source_identities(self):
        first = self.receipt(source_id="attachment1")
        second = self.receipt(source_id="attachment2")
        self.assertNotEqual(first.source_key, second.source_key)

    def test_unicode_names_survive_and_path_separators_are_removed(self):
        self.assertEqual(safe_component("ארנונה תל אביב"), "ארנונה תל אביב")
        self.assertNotIn("/", safe_component("../../vendor"))
        self.assertNotIn("\\", safe_component("vendor\\file"))
        self.assertNotEqual(safe_component(".."), "..")

    def test_short_name_limit_preserves_disambiguation(self):
        receipt = replace(self.receipt(), max_name_length=60, filename="x" * 56 + ".pdf")
        first = receipt.collision_name("n" * 80 + "_1")
        second = receipt.collision_name("n" * 80 + "_2")
        self.assertLessEqual(len(first), 60)
        self.assertNotEqual(first, second)


class DriveOrganizationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "root"}})
        self.client = Mock()
        self.files = self.client.drive.files.return_value
        self.storage = DriveStorage(self.client, self.cfg)
        self.receipt = prepare_receipt({"name": "r.pdf", "data": pdf(), "content_type": "application/pdf"}, message(), self.cfg, vendor())

    def responses(self, *responses):
        self.files.list.return_value.execute.side_effect = list(responses)

    def test_creates_year_then_vendor_and_uploads_with_ledger_properties(self):
        self.responses({"files": []}, {"files": []}, {"files": []}, {"files": []}, {"files": []})
        self.files.create.return_value.execute.side_effect = [{"id": "year"}, {"id": "vendor"}, {"id": "file"}]
        result = self.storage.save_receipt(self.receipt)
        self.assertEqual(result[0], "ספק לדוגמה_2025_12.pdf")
        calls = self.files.create.call_args_list
        self.assertEqual(calls[0].kwargs["body"]["parents"], ["root"])
        self.assertEqual(calls[0].kwargs["body"]["name"], "2025")
        self.assertEqual(calls[1].kwargs["body"]["parents"], ["year"])
        self.assertEqual(calls[1].kwargs["body"]["name"], "ספק לדוגמה")
        uploaded = calls[2].kwargs["body"]
        self.assertEqual(uploaded["parents"], ["vendor"])
        self.assertEqual(uploaded["appProperties"]["receiptSha256"], self.receipt.sha256)
        self.assertEqual(uploaded["appProperties"]["receiptSource"], self.receipt.source_key)
        self.assertEqual(uploaded["appProperties"]["receiptDateSource"], "document")

    def test_duplicate_source_or_hash_does_not_create_folders_or_upload(self):
        self.responses({"files": [{"id": "already-saved"}]})
        self.assertIsNone(self.storage.save_receipt(self.receipt))
        self.files.create.assert_not_called()
        query = self.files.list.call_args.kwargs["q"]
        for value in ("receiptRoot", "receiptVendor", self.receipt.source_key, self.receipt.sha256):
            self.assertIn(value, query)

    def test_distinct_same_month_receipt_uses_number_suffix(self):
        receipt = replace(self.receipt, document_number="INV-456")
        with patch.object(self.storage, "find_duplicate", return_value=False), patch.object(
            self.storage, "get_or_create_vendor_folder", return_value="vendor"
        ):
            self.responses({"files": [{"name": receipt.filename, "id": "old", "md5Checksum": "different"}]})
            self.files.create.return_value.execute.return_value = {"id": "new"}
            name = self.storage.save_receipt(receipt)
        self.assertEqual(name[0], "ספק לדוגמה_2025_12_INV-456.pdf")

    def test_legacy_identical_file_with_different_name_is_not_duplicated(self):
        with patch.object(self.storage, "find_duplicate", return_value=False), patch.object(
            self.storage, "get_or_create_vendor_folder", return_value="vendor"
        ):
            self.responses({"files": [{"name": "old-name.pdf", "md5Checksum": hashlib.md5(self.receipt.data).hexdigest()}]})
            self.assertIsNone(self.storage.save_receipt(self.receipt))
        self.files.create.assert_not_called()

    def test_collision_uses_type_and_hash_when_number_is_missing(self):
        receipt = replace(self.receipt, document_type="receipt", document_number=None)
        name = self.storage.choose_filename(receipt, {receipt.filename})
        self.assertEqual(name, f"ספק לדוגמה_2025_12_receipt_{receipt.sha256[:12]}.pdf")

    def test_colliding_document_numbers_never_overwrite_or_skip(self):
        one = self.storage.choose_filename(self.receipt, {self.receipt.filename})
        two = self.storage.choose_filename(self.receipt, {self.receipt.filename, one})
        self.assertNotEqual(one, two)

    def test_existing_folders_are_reused_and_cached(self):
        self.responses({"files": [{"id": "year"}]}, {"files": [{"id": "vendor"}]})
        for _ in range(2):
            self.assertEqual(self.storage.get_or_create_vendor_folder(2025, "ספק לדוגמה", "vendor-key"), "vendor")
        self.assertEqual(self.files.list.call_count, 2)
        self.files.create.assert_not_called()

    def test_file_pagination_keeps_later_collisions(self):
        self.responses({"files": [{"id": "first", "name": "one.pdf"}], "nextPageToken": "next"},
                       {"files": [{"id": "second", "name": self.receipt.filename}]})
        result = self.storage._list_files("query")
        self.assertEqual(len(result), 2)
        self.assertEqual(self.files.list.call_args.kwargs["pageToken"], "next")

    def test_duplicate_lookup_failure_aborts_instead_of_uploading(self):
        self.files.list.return_value.execute.side_effect = RuntimeError("lookup failed")
        with self.assertRaisesRegex(RuntimeError, "lookup failed"):
            self.storage.save_receipt(self.receipt)
        self.files.create.assert_not_called()

    def test_apostrophes_are_escaped_in_folder_searches(self):
        self.responses({"files": []})
        self.storage._find_folder("O'Brien", "year")
        self.assertIn("O\\'Brien", self.files.list.call_args.kwargs["q"])


class OrganizationWorkflowTests(unittest.TestCase):
    def test_dry_run_shows_document_date_path_and_does_not_touch_drive(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = AppConfig.model_validate({"drive": {"base_folder_id": "root"}, "vendors": {"directory": directory}})
            processor, resolver, storage = Mock(), Mock(), Mock()
            processor.get_receipt_threads.return_value = [{"thread_id": "thread", "messages": [message()]}]
            raw = {"name": "r.pdf", "data": pdf(), "content_type": "application/pdf", "vendor_name": "ספק לדוגמה", "vendor_id": "example"}
            resolver.resolve.return_value = [raw]
            def run():
                with patch("src.main.extract_attachments", return_value=[]):
                    _run(processor, storage, ErrorHandler(cfg), cfg, True, resolver)
            with CliRunner().isolation() as output:
                run()
                text = output[0].getvalue().decode()
            self.assertIn("Would save", text)
            storage.save_receipt.assert_not_called()
            storage.get_or_create_year_folder.assert_not_called()
            processor.mark_message_as_processed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
