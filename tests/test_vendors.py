from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from click.testing import CliRunner
from pydantic import ValidationError
from requests import Response

from config.config_schema import AppConfig
from config.loader import load_config
from src.errors.handler import ErrorHandler
from src.gmail.processor import EmailMessage, EmailProcessor
from src.gmail.query_builder import build_gmail_query
from src.main import _approve_discovery, _approve_discovery_host, _review_vendor_amendment, _review_vendor_identity, _run, cli
from src.receipts import prepare_receipt
from src.vendors.browser_proxy import browser_proxy
from src.vendors.discovery import VendorLearner, discovery_hosts
from src.vendors.engine import FlowSession, VendorEngine
from src.vendors.network import check_url, download_pdf, download_script, validate_pdf
from src.vendors.registry import VendorRegistry
from src.vendors.schema import Step, Vendor
from src.vendors.service import DiscoveryDeclined, DiscoveryRequired, ReceiptResolver


PDF = b"%PDF-1.4\n1 0 obj<</Type /Catalog>>endobj\n%%EOF"
PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]


def http_response(status=200, headers=None, chunks=()):
    response = Response()
    response.status_code = status
    response.headers.update(headers or {})
    response.raw = Mock()
    response.raw._original_response = None
    response.raw.stream.return_value = iter(chunks)
    return response


def message(identifier="m1", sender="Receipts <billing@example.com>", token="first"):
    body = f'<a href="https://receipts.example.com/invoice/{token}">Receipt</a>'
    return EmailMessage({"id": identifier, "threadId": "t1", "payload": {
        "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": "Invoice"},
                    {"name": "Date", "value": "Thu, 12 Nov 2026 12:00:00 +0200"}],
        "mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
    }})


def recipe(identifier="example"):
    return Vendor.model_validate({"id": identifier, "name": "Example", "match": {"senders": ["@example.com"]},
        "allowed_hosts": ["receipts.example.com"], "steps": [
            {"action": "extract", "pattern": r'(https://receipts\.example\.com/invoice/[^"\s]+)'},
            {"action": "request", "value": "{url}"},
        ]})


class VendorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"},
            "vendors": {"directory": self.temp.name},
            "notifications": {"send_notifications": False}})
        self.registry = VendorRegistry(self.temp.name)

    def planner(self, vendor=None):
        planner = Mock()
        planner.next_step.side_effect = [{"step": s.model_dump(exclude_none=True)} for s in (vendor or recipe()).steps]
        return planner

    def test_discovery_confirmation_defaults_to_yes(self):
        with patch("src.main.sys.stdin.isatty", return_value=True), \
             patch("src.main.click.confirm", return_value=True) as confirm, \
             patch("src.main.click.echo") as echo:
            self.assertTrue(_approve_discovery(message(), None, ["example.com"]))
        echo.assert_any_call("Found a new vendor on sender domain: example.com")
        self.assertTrue(confirm.call_args.kwargs["default"])

    def test_message_has_one_numbered_divider_across_discovery_prompts(self):
        msg = message(sender="\u05e9\u05dc\u05d5\u05dd <billing@example.com>")
        candidate = message("m2", sender="Unknown <sender@new.example.com>")
        processor, resolver = Mock(), Mock()
        processor.get_receipt_threads.side_effect = [
            [{"thread_id": "t1", "messages": [msg]}],
            [{"thread_id": "t1", "messages": [candidate]}],
        ]
        vendor = recipe()

        def discover(current, **kwargs):
            _approve_discovery(current, vendor, ["example.com"])
            _approve_discovery_host(current, "cdn.example.com")
            _review_vendor_amendment(current, vendor, vendor.model_copy(update={"timeout": 40}))
            return []

        resolver.resolve.side_effect = discover
        runner = CliRunner()
        with runner.isolation() as output, \
             patch("src.main.sys.stdin.isatty", return_value=True), \
             patch("src.main.click.confirm", return_value=True), \
             patch("src.main.click.prompt", return_value="skip"), \
             patch("src.main.extract_attachments", return_value=[]):
            _run(processor, Mock(), ErrorHandler(self.cfg), self.cfg, False, resolver, config_path="unused")
            text = output[0].getvalue().decode()
        self.assertIn("Found 2 messages in 1 thread", text)
        self.assertLess(text.index("1 of 2"), text.index("------ 1 -------"))
        self.assertLess(text.index("Skipped: no receipt found"), text.index("2 of 2"))
        self.assertLess(text.index("2 of 2"), text.index("------ 2 -------"))
        self.assertIn("1 message from 1 domain", text)
        self.assertEqual(text.count("------ 1 -------"), 1)
        self.assertEqual(text.count("------ 2 -------"), 1)
        self.assertEqual(text.count("\u05dd\u05d5\u05dc\u05e9 <billing@example.com> | Invoice |"), 1)
        first, second = text.split("------ 2 -------")
        self.assertIn("Proposed recipe changes", first)
        self.assertIn("Skipped: no receipt found", first)
        self.assertIn("New sender domain", second)
        self.assertIn("Skipped: sender not included", second)
        resolver.resolve.assert_called_once()

    def test_sender_review_follows_all_approved_messages_even_in_shared_thread(self):
        first = message()
        second = message("m2")
        pending = message("m3", sender="Hotel <booking@hotel.example>")
        processor, storage, resolver = Mock(), Mock(), Mock()
        processor.get_receipt_threads.side_effect = [
            [{"thread_id": "t1", "messages": [first]}, {"thread_id": "t2", "messages": [second]}],
            [{"thread_id": "t1", "messages": [pending]}],
        ]
        storage.save_receipt.return_value = ("invoice_2.pdf", "file-id")
        attachment = {"name": "original.pdf", "content_type": "application/pdf", "data": PDF}
        with CliRunner().isolation() as output, \
             patch("src.main.sys.stdin.isatty", return_value=True), \
             patch("src.main.click.prompt", return_value="include"), \
             patch("src.main.save_sender_decision"), \
             patch("src.main.extract_attachments", side_effect=[[], [], [attachment]]):
            resolver.resolve.return_value = []
            _run(processor, storage, ErrorHandler(self.cfg), self.cfg, False, resolver, config_path="unused")
            text = output[0].getvalue().decode()
        self.assertIn("Found 3 messages in 2 threads", text)
        self.assertLess(text.index("------ 2 -------"), text.index("2 of 2"))
        self.assertLess(text.index("2 of 2"), text.index("------ 3 -------"))
        self.assertIn("Included sender domain: hotel.example", text)
        self.assertIn("Found PDF attachment: original.pdf", text)
        self.assertIn("Saved: 2026/hotel.example/invoice_2.pdf", text)
        self.assertIn("Used the sender domain for filing. No vendor recipe was needed.", text)
        self.assertEqual(resolver.resolve.call_count, 2)

    def test_dynamic_recipe_uses_each_message_not_sample_url(self):
        with patch("src.vendors.engine.download_pdf", return_value=PDF) as download:
            engine = VendorEngine(self.cfg)
            first = engine.run(recipe(), message())
            second = engine.run(recipe(), message("m2", token="second"))
        self.assertTrue(download.call_args_list[0].args[0].endswith("/first"))
        self.assertTrue(download.call_args_list[1].args[0].endswith("/second"))
        self.assertNotEqual(first[0]["name"], second[0]["name"])
        self.assertNotIn("first", first[0]["name"])

    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_vendor_https_setting_blocks_initial_http_and_downgrade(self, send):
        self.cfg.vendors.require_https = True
        engine = VendorEngine(self.cfg)
        vendor = recipe()
        vendor.steps[-1].value = "http://receipts.example.com/receipt"
        with self.assertRaisesRegex(ValueError, "HTTP is blocked"):
            engine.run(vendor, message())
        send.assert_not_called()

        send.return_value = http_response(302, {"Location": vendor.steps[-1].value})
        with self.assertRaisesRegex(ValueError, "HTTP is blocked"):
            engine.run(recipe(), message())
        send.assert_called_once()

    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_vendor_request_enforces_streaming_limit(self, send):
        self.registry.save(recipe())
        resolver = ReceiptResolver(self.cfg, Mock())
        read_past_limit = Mock()

        def chunks():
            for _ in range(16):
                yield b"x" * 65536
            yield b"x"
            read_past_limit()

        self.cfg.drive.max_file_size_mb = 1
        send.return_value = http_response(chunks=chunks())
        self.assertEqual(resolver.resolve(message(), dry_run=True), [])
        send.assert_called_once()
        read_past_limit.assert_not_called()
        send.return_value.raw.close.assert_called_once()

    def test_new_discovery_requires_issuer_identity(self):
        with self.assertRaisesRegex(ValueError, "vendor ID and display name"):
            VendorLearner(self.cfg, self.registry, self.planner()).learn(message())

    def test_discovery_hosts_include_base64_tracking_destination(self):
        msg = message()
        encoded = base64.b64encode(b'prefix https://mei-avivim.digitalnow.co.il/invoice.html?uid=abc suffix').decode()
        msg.get_body = Mock(return_value=f'<a href="https://webversion.net/track?lstr={encoded}">Invoice</a>')
        self.assertIn('mei-avivim.digitalnow.co.il', discovery_hosts(msg))

    def test_registry_sender_domain_boundary_and_ambiguity(self):
        self.registry.save(recipe())
        self.assertEqual(self.registry.match(message()).id, "example")
        self.assertIsNone(self.registry.match(message(sender="billing@fakeexample.com")))
        other = recipe("other")
        self.registry.save(other)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.registry.match(message())

    def test_iec_sender_aliases_share_vendor_identity(self):
        registry = VendorRegistry(str(Path(__file__).resolve().parents[1] / "config" / "vendors"))
        for sender in ("noreplys@iec.co.il", "billing@dpd.iec.co.il"):
            with self.subTest(sender=sender):
                vendor = registry.match(message(sender=sender))
                self.assertEqual((vendor.id, vendor.display_name), ("iec", "חברת החשמל"))
        self.assertIsNone(registry.match(message(sender="other@iec.co.il")))

    def test_identity_domain_alert_candidates_respect_domain_boundaries(self):
        registry = VendorRegistry(str(Path(__file__).resolve().parents[1] / "config" / "vendors"))
        self.assertEqual([v.id for v in registry.identity_candidates(message(sender="other@sub.iec.co.il"))], ["iec"])
        self.assertEqual(registry.identity_candidates(message(sender="other@fakeiec.co.il")), [])
        self.assertEqual(registry.identity_candidates(message(sender="outgoing@out.cardcom.co.il")), [])

    def test_schema_rejects_code_and_missing_capture(self):
        with self.assertRaises(ValidationError):
            Step(action="evaluate", value="arbitrary code")
        with self.assertRaises(ValidationError):
            Step(action="extract", pattern="no-group")
        raw = recipe().model_dump()
        raw["steps"][0]["python"] = "exec()"
        with self.assertRaises(ValidationError):
            Vendor.model_validate(raw)

    def test_observation_reports_blocked_hosts_without_request_tokens(self):
        with FlowSession(message(), ["receipts.example.com"]) as session:
            route = Mock()
            route.request.url = "https://assets.example.net/app.js?token=SECRET"
            session._route(route)
            observation = session.observe()
        self.assertEqual(observation["blocked_hosts"], ["assets.example.net"])
        self.assertNotIn("SECRET", json.dumps(observation))

    def test_attachment_only_vendor_names_and_scopes_shared_sender(self):
        vendor = Vendor.model_validate({"id": "lobby99", "name": "Lobby 99", "display_name": "לובי 99",
            "vendor_key": "lobby-stable", "match": {"senders": ["billing@example.com"], "subject_pattern": "Lobby 99"}})
        self.registry.save(vendor)
        msg = message()
        msg.get_subject = Mock(return_value="Donation receipt - Lobby 99")
        matched = self.registry.match(msg)
        receipt = prepare_receipt({"name": "receipt.pdf", "content_type": "application/pdf", "data": PDF},
                                  msg, self.cfg, matched, 0)
        self.assertEqual(receipt.vendor_name, "לובי 99")
        self.assertEqual(receipt.vendor_id, "lobby-stable")
        self.assertTrue(receipt.filename.startswith("לובי 99_"))
        msg.get_subject.return_value = "Another organization's receipt"
        self.assertIsNone(self.registry.match(msg))

    def test_attachment_only_vendor_without_attachment_can_be_learned(self):
        vendor = Vendor.model_validate({"id": "example", "name": "Example", "display_name": "Example shop",
                                        "match": {"senders": ["billing@example.com"]}})
        self.registry.save(vendor)
        approve = Mock(return_value=False)
        with patch("src.vendors.service.VendorEngine.run") as run:
            with self.assertRaises(DiscoveryRequired):
                ReceiptResolver(self.cfg, approve).resolve(message())
        run.assert_not_called()
        self.assertEqual(approve.call_args.args[1].display_name, "Example shop")

    def test_renamed_vendor_preserves_drive_identity_and_scopes_sender(self):
        cfg = self.cfg
        registry = self.registry
        current = Vendor.model_validate({"id": "example-shop", "name": "Example shop",
            "match": {"senders": ["billing@example.com"], "subject_pattern": "^Invoice$"}})
        registry.save(current)
        old = current.model_copy(update={"id": "legacy.example.com", "vendor_key": "example-shop"})
        first = {"name": "invoice.pdf", "data": PDF, "content_type": "application/pdf"}
        second = {"name": "invoice.pdf", "data": PDF + b"different", "content_type": "application/pdf"}
        VendorEngine._metadata(first, old, {})
        VendorEngine._metadata(second, current, {})
        before = prepare_receipt(first, message(), cfg, old)
        after = prepare_receipt(second, message(), cfg, current)
        self.assertEqual(before.vendor_key, after.vendor_key)
        self.assertNotEqual(before.source_key, after.source_key)
        self.assertNotEqual(before.sha256, after.sha256)
        other = message(sender="billing@example.com")
        other.get_subject = Mock(return_value="Another issuer's invoice")
        self.assertIsNone(registry.match(other))


    def test_config_directory_is_relative_to_config_file(self):
        path = Path(self.temp.name) / "app.yaml"
        path.write_text("drive:\n  base_folder_id: test\nvendors:\n  directory: recipes\n", encoding="utf-8")
        self.assertEqual(load_config(str(path)).vendors.directory, str(path.parent / "recipes"))

    def test_learn_replays_before_save_and_reloads(self):
        with patch("src.vendors.engine.download_pdf", return_value=PDF) as download:
            vendor, attachments, path = VendorLearner(self.cfg, self.registry, self.planner()).learn(message(), vendor_id="example-shop", vendor_name="Example shop")
        self.assertEqual(download.call_count, 2)
        self.assertTrue(path.exists())
        self.assertEqual(attachments[0]["data"], PDF)
        self.assertEqual(path.name, "example-shop.yaml")
        self.assertEqual(vendor.display_name, "Example shop")
        self.assertEqual(self.registry.match(message()).id, vendor.id)

    def test_failed_replay_preserves_existing_config(self):
        path = self.registry.save(recipe())
        original = path.read_bytes()
        with patch("src.vendors.engine.download_pdf", side_effect=[PDF, ValueError("replay failed")]):
            with self.assertRaisesRegex(ValueError, "replay failed"):
                VendorLearner(self.cfg, self.registry, self.planner()).learn(message(), recipe())
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(path.with_suffix(".yaml.bak").exists())

    def test_ai_discovery_reviews_identity_before_saving_and_replays_edits(self):
        planner = self.planner()
        planner.next_step.side_effect = [
            *[{"step": step.model_dump(exclude_none=True)} for step in recipe().steps],
            {"identity": {"vendor_id": "suggested", "vendor_name": "Suggested", "subject_pattern": None}},
        ]
        review = Mock(return_value={"vendor_id": "approved", "vendor_name": "Approved", "subject_pattern": None})
        with patch("src.vendors.engine.download_pdf", return_value=PDF):
            vendor, attachments, path = VendorLearner(self.cfg, self.registry, planner).learn(message(), review=review)
        self.assertEqual(vendor.id, "approved")
        self.assertEqual(attachments[0]["vendor_name"], "Approved")
        self.assertTrue(path.exists())
        self.assertEqual(review.call_args.args[1]["vendor_id"], "suggested")

    def test_final_decline_does_not_save_recipe(self):
        with patch("src.vendors.engine.download_pdf", return_value=PDF):
            with self.assertRaisesRegex(ValueError, "approval declined"):
                VendorLearner(self.cfg, self.registry, self.planner()).learn(message(), recipe(), review=Mock(return_value=None))
        self.assertFalse(list(Path(self.temp.name).glob("*.yaml")))

    def test_final_review_retries_invalid_and_duplicate_keys(self):
        self.registry.save(recipe("taken"))
        with patch("src.main.sys.stdin.isatty", return_value=True), \
             patch("src.main.click.prompt", side_effect=["BAD KEY", "taken", "approved", " ", "Approved"]), \
             patch("src.main.click.confirm", return_value=True):
            identity = _review_vendor_identity(message(), {"vendor_id": "suggested", "vendor_name": "Suggested"}, self.registry)
        self.assertEqual(identity["vendor_id"], "approved")
        self.assertEqual(identity["vendor_name"], "Approved")

    def test_repair_keeps_id_and_backs_up_previous_config(self):
        path = self.registry.save(recipe())
        original = path.read_bytes()
        with patch("src.vendors.engine.download_pdf", return_value=PDF):
            vendor, _, saved = VendorLearner(self.cfg, self.registry, self.planner()).learn(message(), recipe())
        self.assertEqual(vendor.id, "example")
        self.assertEqual(saved, path)
        self.assertEqual(path.with_suffix(".yaml.bak").read_bytes(), original)

    def test_discovery_budget_does_not_save_partial_script(self):
        self.cfg.discovery.max_steps = 1
        with self.assertRaisesRegex(ValueError, "budget"):
            VendorLearner(self.cfg, self.registry, self.planner()).learn(message(), vendor_id="example-shop", vendor_name="Example shop")
        self.assertFalse(list(Path(self.temp.name).glob("*.yaml")))

    def test_denied_host_is_not_added_and_is_not_prompted_again(self):
        planner, approve, session = Mock(), Mock(return_value=False), Mock()
        session.values = {"body": message().get_body()}
        session.page = None
        session.observe.return_value = {"observed_hosts": ["cdn.example.com"]}
        planner.next_step.side_effect = [{"approve_host": {"host": "cdn.example.com"}},
                                         {"approve_host": {"host": "cdn.example.com"}}, {"stop": "No safe flow"}]
        hosts = ["receipts.example.com"]
        with patch("src.vendors.discovery.FlowSession") as factory, patch("src.vendors.discovery.check_url"):
            factory.return_value.__enter__.return_value = session
            with self.assertRaisesRegex(ValueError, "no usable download"):
                VendorLearner(self.cfg, self.registry, planner).learn(message(), allowed_hosts=hosts,
                    vendor_id="example", vendor_name="Example", approve_host=approve)
        approve.assert_called_once()
        self.assertEqual(hosts, ["receipts.example.com"])
        self.assertEqual(list(Path(self.temp.name).glob("*.yaml")), [])

    def test_direct_request_redirect_prompts_and_retries_for_replay(self):
        redirect = http_response(302, {"Location": "https://pdf.example.net/receipt"})
        approve = Mock(return_value=True)
        with patch("src.vendors.network.socket.getaddrinfo", return_value=PUBLIC_DNS), \
             patch("src.vendors.network.requests.adapters.HTTPAdapter.send") as send:
            send.side_effect = [redirect, redirect, http_response(chunks=[PDF]), redirect, http_response(chunks=[PDF])]
            vendor, files, path = VendorLearner(self.cfg, self.registry, self.planner()).learn(
                message(), vendor_id="example", vendor_name="Example", approve_host=approve)
        approve.assert_called_once_with(unittest.mock.ANY, "pdf.example.net")
        self.assertIn("pdf.example.net", vendor.allowed_hosts)
        self.assertEqual(files[0]["data"], PDF)
        self.assertTrue(path.exists())

    def test_direct_request_denial_never_contacts_new_host_or_saves(self):
        redirect = http_response(302, {"Location": "https://pdf.example.net/receipt"})
        planner = Mock()
        planner.next_step.side_effect = [
            {"step": {"action": "extract", "pattern": r'(https://[^"\s]+)'}},
            {"step": {"action": "request", "value": "{url}"}},
            {"step": {"action": "request", "value": "{url}"}},
            {"stop": "No safe flow"},
        ]
        approve = Mock(return_value=False)
        with patch("src.vendors.network.socket.getaddrinfo", return_value=PUBLIC_DNS), \
             patch("src.vendors.network.requests.adapters.HTTPAdapter.send", return_value=redirect) as send:
            with self.assertRaises(ValueError):
                VendorLearner(self.cfg, self.registry, planner).learn(
                    message(), vendor_id="example", vendor_name="Example", approve_host=approve)
        approve.assert_called_once()
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(call.args[0].url.startswith("https://receipts.example.com/") for call in send.call_args_list))
        self.assertFalse(list(Path(self.temp.name).glob("*.yaml")))

    def test_unobserved_and_private_hosts_cannot_be_approved(self):
        for host, observed in [("invented.example.com", []), ("127.0.0.1", ["127.0.0.1"])]:
            planner, approve, session = Mock(), Mock(return_value=True), Mock()
            session.values = {"body": message().get_body()}
            session.page = None
            session.observe.return_value = {"observed_hosts": observed}
            planner.next_step.side_effect = [{"approve_host": {"host": host}}, {"stop": "No safe flow"}]
            with patch("src.vendors.discovery.FlowSession") as factory, patch(
                "src.vendors.discovery.check_url", side_effect=ValueError("Non-public host")):
                factory.return_value.__enter__.return_value = session
                with self.assertRaises(ValueError):
                    VendorLearner(self.cfg, self.registry, planner).learn(message(), vendor_id="example",
                        vendor_name="Example", approve_host=approve)
            approve.assert_not_called()

    def test_discovery_logs_steps_and_safe_failure_categories(self):
        planner = Mock()
        planner.next_step.side_effect = [
            {"step": {"action": "extract", "pattern": "(never-matches)"}},
            {"stop": "No PDF URL at https://example.com/?token=SECRET_VALUE"},
        ]
        with self.assertLogs("src.vendors.discovery", level="INFO") as logs:
            with self.assertRaisesRegex(ValueError, "no usable download"):
                VendorLearner(self.cfg, self.registry, planner).learn(
                    message(), vendor_id="example-shop", vendor_name="Example shop")
        output = "\n".join(logs.output)
        self.assertIn("action=extract", output)
        self.assertIn("extraction pattern did not match", output)
        self.assertIn("Discovery stopped", output)
        self.assertNotIn("SECRET_VALUE", output)
        self.assertNotIn("never-matches", output)

    def test_discovery_replay_and_completion_are_logged(self):
        with patch("src.vendors.engine.download_pdf", return_value=PDF):
            with self.assertLogs("src.vendors.discovery", level="INFO") as logs:
                VendorLearner(self.cfg, self.registry, self.planner()).learn(
                    message(), vendor_id="example-shop", vendor_name="Example shop")
        output = "\n".join(logs.output)
        self.assertIn("Discovery replay started", output)
        self.assertIn("verified_config=example-shop.yaml", output)
        self.assertNotIn("invoice/first", output)

    def test_declined_discovery_stops_before_ai_or_browser(self):
        approve = Mock(return_value=False)
        with patch("src.vendors.service.VendorLearner") as learner:
            with self.assertRaises(DiscoveryDeclined):
                ReceiptResolver(self.cfg, approve).resolve(message())
        approve.assert_called_once()
        learner.assert_not_called()

    def test_discovery_decline_offers_to_blacklist_the_sender_domain(self):
        path = Path(self.temp.name) / "config.yaml"
        original = 'drive:\n  base_folder_id: test\nemail:\n  include_senders:\n    - "example.com"\n'
        for blacklist in (False, True):
            with self.subTest(blacklist=blacklist):
                path.write_text(original, encoding="utf-8")
                cfg = load_config(str(path))
                processor = Mock()
                threads = [{"thread_id": "t1", "messages": [message("declined"), message("next")]}]
                processor.get_receipt_threads.side_effect = [threads, []]
                handler = ErrorHandler(cfg)
                resolver = ReceiptResolver(cfg, _approve_discovery)
                with patch("src.main.extract_attachments", return_value=[]) as attachments, \
                     patch("src.main.sys.stdin.isatty", side_effect=[True, True, False]), \
                     patch("src.main.click.confirm", side_effect=[False, blacklist]) as confirm:
                    _run(processor, Mock(), handler, cfg, False, resolver, config_path=str(path))
                confirm.assert_called_with("Add sender domain example.com to the blacklist?", default=False)
                self.assertEqual(confirm.call_count, 2)
                processor.mark_message_as_processed.assert_not_called()
                saved = load_config(str(path))
                self.assertEqual(saved.email.exclude_senders, ["example.com"] if blacklist else [])
                self.assertEqual(saved.email.include_senders, ["example.com"])
                self.assertEqual(attachments.call_count, 1 if blacklist else 2)
                self.assertEqual([entry[0] for entry in handler.unresolved], [] if blacklist else ["next"])
                if blacklist:
                    client = Mock()
                    self.assertEqual(EmailProcessor(client, saved).get_receipt_threads(), [])
                    client.gmail.users.assert_not_called()
                else:
                    self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_disabled_discovery_stops_without_prompt(self):
        approve = Mock()
        with self.assertRaises(DiscoveryRequired):
            ReceiptResolver(self.cfg, approve, allow_discovery=False).resolve(message())
        approve.assert_not_called()

    def test_dry_run_never_learns_or_prompts(self):
        approve = Mock()
        with patch("src.vendors.service.VendorLearner") as learner:
            self.assertEqual(ReceiptResolver(self.cfg, approve).resolve(message(), dry_run=True), [])
        approve.assert_not_called()
        learner.assert_not_called()

    def test_broken_existing_vendor_requests_repair_approval(self):
        self.registry.save(recipe())
        approve = Mock(return_value=False)
        with patch("src.vendors.engine.download_pdf", side_effect=ValueError("broken")):
            with self.assertRaises(DiscoveryRequired):
                ReceiptResolver(self.cfg, approve).resolve(message())
        self.assertEqual(approve.call_args.args[1].id, "example")

    def test_sender_name_amendment_keeps_existing_rule_and_download_flow(self):
        vendor = recipe()
        vendor.display_name = "מועדון ספורט רמת אביב"
        vendor.match.subject_pattern = "^Invoice$"
        vendor.identity_domains = ["example.com"]
        path = self.registry.save(vendor)
        original = path.read_bytes()
        cancellation = message(sender='"מועדון ספורט רמת אביב" <billing@example.com>', token="cancel/7100033")
        cancellation.get_subject = lambda: "ביטול קבלה מס' 7100033"
        pattern = r"^ביטול קבלה מס' \d+$"
        steps = [Step(action="extract", pattern=r'(https://receipts\.example\.com/invoice/cancel/\d+)'),
                 Step(action="request", value="{url}")]
        resolver = ReceiptResolver(self.cfg, _approve_discovery, review_amendment=_review_vendor_amendment)

        for outcome in ("decline", "failed replay", "saved"):
            with self.subTest(outcome=outcome):
                download_results = [PDF, ValueError("replay failed") if outcome == "failed replay" else PDF]
                with patch("src.vendors.discovery.CodexPlanner") as planner, \
                     patch("src.vendors.engine.download_pdf", side_effect=download_results) as download, \
                     patch("src.main.sys.stdin.isatty", return_value=True), \
                     patch("src.main.click.confirm", side_effect=[True, outcome != "decline"]) as confirm, \
                     patch("src.main.click.echo") as echo:
                    planner.return_value.next_step.side_effect = [
                        *[{"step": step.model_dump()} for step in steps], {"match": {"subject_pattern": pattern}},
                    ]
                    if outcome == "saved":
                        self.assertEqual(resolver.resolve(cancellation)[0]["vendor_id"], vendor.id)
                    else:
                        with self.assertRaises(DiscoveryRequired):
                            resolver.resolve(cancellation)
                        self.assertEqual(path.read_bytes(), original)
                        self.assertFalse(path.with_suffix(".yaml.bak").exists())
                    self.assertEqual(download.call_count, 1 if outcome == "decline" else 2)
                    self.assertEqual(confirm.call_args.args[0], "Approve amendment to example?")
                    output = "\n".join(call.args[0] for call in echo.call_args_list)
                    self.assertIn("Known vendor: מועדון ספורט רמת אביב (example)", output)
                    self.assertIn("+variants:", output)
                    self.assertIn(pattern, output)

        self.assertEqual(path.with_suffix(".yaml.bak").read_bytes(), original)
        keys = [line.partition(":")[0] for line in path.read_text(encoding="utf-8").splitlines()[:4]]
        self.assertEqual(keys, ["id", "name", "display_name", "identity_domains"])
        resolver.registry.reload()
        self.assertEqual(resolver.registry.vendors[vendor.id].identity_domains, vendor.identity_domains)
        self.assertEqual(resolver.registry.match(message()).steps, vendor.steps)
        self.assertEqual(resolver.registry.match(cancellation).steps, steps)
        other_issuer = message(sender="Another Issuer <billing@example.com>")
        other_issuer.get_subject = cancellation.get_subject
        self.assertIsNone(resolver.registry.match(other_issuer))
        self.assertEqual(list(Path(self.temp.name).glob("*.yaml")), [path])

    def test_ambiguous_sender_display_name_requires_explicit_vendor(self):
        for key in ("first", "second"):
            self.registry.save(Vendor(id=key, name="Two Shops", match={"subject_pattern": key}))
        approve = Mock()
        resolver = ReceiptResolver(self.cfg, approve)
        with self.assertRaisesRegex(DiscoveryRequired, "first, second.*--vendor-id"):
            resolver.discover(message(sender='"  TWO SHOPS  " <billing@example.com>'))
        approve.assert_not_called()

    def test_approved_discovery_returns_receipt_for_same_message(self):
        with patch("src.vendors.service.VendorLearner") as learner:
            learner.return_value.learn.return_value = (recipe(), [{"data": PDF}], Path("example.yaml"))
            saved = Mock()
            resolver = ReceiptResolver(self.cfg, Mock(return_value=True), on_recipe_saved=saved,
                                       vendor_identity=lambda msg: {"vendor_id": "example", "vendor_name": "Example"})
            self.assertEqual(resolver.resolve(message()), [{"data": PDF}])
            saved.assert_called_once_with(Path("example.yaml"))
            learner.return_value.learn.assert_called_once()

    def test_no_attachment_filter_when_vendor_or_discovery_enabled(self):
        self.assertNotIn("has:attachment", build_gmail_query(self.cfg))
        self.cfg.vendors.enabled = self.cfg.discovery.enabled = False
        self.assertIn("has:attachment", build_gmail_query(self.cfg))

    def test_search_fetches_only_matching_messages(self):
        self.cfg.email.include_senders = ["billing@example.com"]
        client = Mock()
        api = client.gmail.users.return_value.messages.return_value
        api.list.return_value.execute.return_value = {"messages": [{"id": "m1", "threadId": "t1"}]}
        api.get.return_value.execute.return_value = {"id": "m1", "threadId": "t1", "payload": {"headers": [{"name": "From", "value": "billing@example.com"}]}}
        threads = EmailProcessor(client, self.cfg).get_receipt_threads()
        self.assertEqual([m.id for m in threads[0]["messages"]], ["m1"])
        client.gmail.users.return_value.threads.assert_not_called()
        api.get.assert_called_once_with(userId="me", id="m1", format="full")

    def test_mixed_thread_only_successful_message_is_marked(self):
        processor, storage, resolver = Mock(), Mock(), Mock()
        processor.get_receipt_threads.return_value = [{"thread_id": "t1", "messages": [message(), message("m2")]}]
        storage.save_receipt.return_value = ("receipt.pdf", "file-id")
        resolver.resolve.side_effect = [[{"name": "receipt.pdf", "data": PDF, "content_type": "application/pdf"}], []]
        with patch("src.main.extract_attachments", return_value=[]):
            _run(processor, storage, ErrorHandler(self.cfg), self.cfg, False, resolver)
        storage.save_receipt.assert_called_once()
        processor.mark_message_as_processed.assert_called_once_with("m1")

    def test_duplicate_only_thread_is_completed(self):
        processor, storage, resolver = Mock(), Mock(), Mock()
        processor.get_receipt_threads.return_value = [{"thread_id": "t1", "messages": [message()]}]
        resolver.resolve.return_value = [{"name": "receipt.pdf", "data": PDF, "content_type": "application/pdf"}]
        storage.save_receipt.return_value = None
        with patch("src.main.extract_attachments", return_value=[]):
            _run(processor, storage, ErrorHandler(self.cfg), self.cfg, False, resolver)
        processor.mark_message_as_processed.assert_called_once_with("m1")
        self.assertEqual(storage.save_receipt.call_count, 1)

    def test_unresolved_discovery_continues_without_marking_message(self):
        processor, resolver = Mock(), Mock()
        processor.get_receipt_threads.return_value = [{"thread_id": "t1", "messages": [message()]}]
        resolver.resolve.side_effect = DiscoveryRequired("approval required")
        with patch("src.main.extract_attachments", return_value=[]):
            _run(processor, Mock(), ErrorHandler(self.cfg), self.cfg, False, resolver)
        processor.mark_message_as_processed.assert_not_called()

    def test_validation_cli_includes_vendor_files(self):
        result = CliRunner().invoke(cli, ["validate-config"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Vendor flows", result.output)


class NetworkTests(unittest.TestCase):
    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_https_only_script_inspection_blocks_http_redirect(self, send):
        send.return_value = http_response(302, {"Location": "http://example.com:443/app.js"})
        with self.assertRaisesRegex(ValueError, "HTTP is blocked"):
            download_script("https://example.com/app.js", ["example.com"], 1, require_https=True)
        send.assert_called_once()

    def test_https_only_browser_blocks_http_urls_and_api_redirects(self):
        with FlowSession(message(), ["receipts.example.com"], require_https=True) as session:
            route = Mock()
            route.request.url = "http://receipts.example.com:443/receipt"
            session._route(route)
            route.abort.assert_called_once()
            route.continue_.assert_not_called()

            session.context = Mock()
            response = session.context.request.get.return_value
            response.status = 302
            response.headers = {"location": route.request.url}
            with self.assertRaisesRegex(ValueError, "HTTP is blocked"):
                session.execute(Step(action="request", value="https://receipts.example.com/receipt"))
            session.context.request.get.assert_called_once()
            response.dispose.assert_called_once()

    def test_https_only_proxy_requires_tls_before_dialing(self):
        host = "receipts.example.com"
        request = b"\x05\x01\x00\x03" + bytes((len(host),)) + host.encode("ascii") + b"\x01\xbb"
        blocked = Mock()
        upstream, peer = socket.socketpair()
        peer.settimeout(2)
        with upstream, peer, browser_proxy([host], 2, blocked, require_https=True) as proxy, \
             patch("src.vendors.browser_proxy.connect_public", return_value=upstream) as connect:
            proxy_address = urlsplit(proxy)
            outgoing = ssl.MemoryBIO()
            tls = ssl.create_default_context().wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=host)
            with self.assertRaises(ssl.SSLWantReadError):
                tls.do_handshake()
            hello = outgoing.read()

            for payload in (b"GET / HTTP/1.1\r\n\r\n", hello):
                with socket.create_connection((proxy_address.hostname, proxy_address.port), 2) as client, \
                     client.makefile("rb") as reader:
                    client.sendall(b"\x05\x01\x00")
                    self.assertEqual(reader.read(2), b"\x05\x00")
                    client.sendall(request)
                    self.assertEqual(reader.read(10)[:2], b"\x05\x00")
                    client.sendall(payload)
                    if payload == hello:
                        with peer.makefile("rb") as forwarded:
                            self.assertEqual(forwarded.read(len(hello)), hello)
                    else:
                        self.assertEqual(reader.read(1), b"")
                        connect.assert_not_called()
            connect.assert_called_once_with(host, 443, 2)
            blocked.assert_called_once_with(host)

    def test_script_size_and_redirect_scope_are_bounded(self):
        response = http_response(chunks=[b"abcd", b"efgh"])
        with patch("src.vendors.network.requests.adapters.HTTPAdapter.send", return_value=response):
            with self.assertRaisesRegex(ValueError, "size limit"):
                download_script("https://example.com/app.js", ["example.com"], 1, max_bytes=5)
        response = http_response(302, {"Location": "https://private.example/app.js"})
        with patch("src.vendors.network.requests.adapters.HTTPAdapter.send", return_value=response) as send:
            with self.assertRaisesRegex(ValueError, "outside approved"):
                download_script("https://example.com/app.js", ["example.com"], 1)
            send.assert_called_once()

    @patch("src.vendors.network.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])
    def test_host_scope_schemes_credentials_and_ports(self, dns):
        self.assertEqual(check_url("https://pdf.example.com/a", ["*.example.com"]), "https://pdf.example.com/a")
        for url in ["https://example.com/a", "https://fakeexample.com/a", "file:///etc/passwd",
                    "https://u:p@pdf.example.com/a", "https://pdf.example.com:8080/a"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_url(url, ["*.example.com"])

    @patch("src.vendors.network.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))])
    def test_private_dns_is_blocked(self, dns):
        with self.assertRaisesRegex(ValueError, "Non-public"):
            check_url("https://receipts.example.com/a", ["receipts.example.com"])

    def test_html_or_empty_download_is_not_a_receipt(self):
        for data in [b"", b"<html>Sign in</html>", PDF * 10]:
            with self.assertRaises(ValueError):
                validate_pdf(data, len(PDF) + 1)

    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_redirect_is_checked_before_second_request(self, send):
        response = http_response(302, {"Location": "https://pdf.example.com/result"})
        send.return_value = response
        with self.assertRaisesRegex(ValueError, "outside approved"):
            download_pdf("https://example.com/a", {}, ["example.com"], 1, 1000)
        send.assert_called_once()
        response.raw.stream.assert_not_called()
        response.raw.close.assert_called_once()

    @patch("src.vendors.network.socket.socket")
    @patch("src.vendors.network.socket.getaddrinfo", side_effect=[PUBLIC_DNS, AssertionError("Unexpected second lookup")])
    def test_requests_dials_the_validated_address(self, dns, socket_factory):
        sock = socket_factory.return_value
        sock.connect.side_effect = OSError("End test at the TCP dial")
        with self.assertRaisesRegex(OSError, "End test at the TCP dial"):
            download_pdf("https://example.com/a", {}, ["example.com"], 1, 1000)
        dns.assert_called_once_with("example.com", 443, type=socket.SOCK_STREAM)
        sock.connect.assert_called_once_with(("93.184.216.34", 443))

    @patch("src.vendors.network.socket.socket")
    @patch("src.vendors.network.socket.getaddrinfo",
           return_value=PUBLIC_DNS + [(2, 1, 6, "", ("127.0.0.1", 443))])
    def test_requests_rejects_mixed_dns_answers_before_dialing(self, dns, socket_factory):
        with self.assertRaisesRegex(ValueError, "Non-public"):
            download_script("https://example.com/app.js", ["example.com"], 1)
        socket_factory.assert_not_called()

    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_json_pdf_wrapper_supported(self, send):
        wrapped = json.dumps({"pdf": "data:application/pdf;base64," + base64.b64encode(PDF).decode()}).encode()
        send.return_value = http_response(headers={"Content-Type": "application/json"}, chunks=[wrapped])
        self.assertEqual(download_pdf("https://example.com/a", {}, ["example.com"], 1, 1000), PDF)

    @patch("src.vendors.network.requests.adapters.HTTPAdapter.send")
    def test_compressed_receipt_is_rejected_without_reading_body(self, send):
        send.return_value = http_response(headers={"Content-Encoding": "gzip"})
        with self.assertRaisesRegex(ValueError, "compressed"):
            download_pdf("https://example.com/a", {}, ["example.com"], 1, 1000)
        self.assertEqual(send.call_args.args[0].headers["Accept-Encoding"], "identity")
        send.return_value.raw.stream.assert_not_called()


@unittest.skipUnless(os.environ.get("RUN_BROWSER_TESTS") == "1", "Set RUN_BROWSER_TESTS=1 to run headless Chromium fixtures")
class BrowserTests(unittest.TestCase):
    def session(self, *, require_https=False):
        session = FlowSession(message(), ["receipts.example.com"], timeout=5, require_https=require_https)
        self.addCleanup(session.__exit__, None, None, None)
        session._open_browser()
        return session

    def test_headless_navigation_observation_and_download(self):
        session = self.session()
        session.max_bytes = len(PDF)
        def fixture(route):
            if route.request.url.endswith("/receipt.pdf"):
                route.fulfill(status=200, content_type="application/pdf", body=PDF,
                              headers={"Content-Disposition": 'attachment; filename="receipt.pdf"'})
            else:
                route.fulfill(status=200, content_type="text/html", body='<a id="receipt" href="/receipt.pdf">Download receipt</a>')
        session.page.route("**/*", fixture)
        session.execute(Step(action="extract", pattern=r'(https://[^"\s]+)'))
        session.execute(Step(action="navigate", value="{url}"))
        self.assertIn("Download receipt", session.observe()["accessibility"])
        session.execute(Step(action="extract", source="page_html", pattern=r'href="([^"]+)"', target="pdf_path"))
        self.assertEqual(session.values["pdf_path"], "/receipt.pdf")
        self.assertEqual(session._render("{page_url}"), session.page.url)
        session.execute(Step(action="wait_for", selector="#receipt"))
        self.assertEqual(session.execute(Step(action="download", selector="#receipt")), PDF)

    def test_oversized_download_is_canceled_before_response_finishes(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Event, Thread

        release_response = Event()
        response_finished = Event()

        class ReceiptHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="receipt.pdf"')
                self.end_headers()
                self.wfile.write(PDF + b" " * (256 * 1024))
                release_response.wait(8)
                response_finished.set()

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), ReceiptHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                session = self.session()
                session.max_bytes = 64 * 1024
                session.page.set_content('<a id="receipt" href="http://receipts.example.com/">PDF</a>')

                def connect_fixture(host, port, timeout):
                    self.assertEqual((host, port), ("receipts.example.com", 80))
                    return socket.create_connection(server.server_address, timeout)

                with patch("src.vendors.browser_proxy.connect_public", side_effect=connect_fixture):
                    with self.assertRaisesRegex(ValueError, "exceeds configured size limit"):
                        session.execute(Step(action="download", selector="#receipt"))
                self.assertFalse(response_finished.is_set())
            finally:
                release_response.set()
                server.shutdown()
                thread.join()

    def test_browser_route_blocks_unapproved_requests(self):
        session = self.session()
        route = Mock()
        route.request.url = "http://127.0.0.1/private"
        session._route(route)
        route.abort.assert_called_once()
        route.continue_.assert_not_called()

    def test_https_only_proxy_blocks_a_native_chromium_redirect(self):
        from playwright.sync_api import Error as PlaywrightError

        session = self.session(require_https=True)
        # Let Chromium follow the redirect without the URL-level route guard
        # so this exercises enforcement at the proxy.
        session.context.unroute("**/*")
        start = "https://receipts.example.com/start"
        session.page.route(start, lambda route: route.fulfill(
            status=302, headers={"Location": "http://receipts.example.com:443/receipt"}
        ))
        with patch("src.vendors.browser_proxy.connect_public") as dial:
            with self.assertRaisesRegex(PlaywrightError, "ERR_EMPTY_RESPONSE|ERR_CONNECTION_RESET"):
                session.execute(Step(action="navigate", value=start))
            dial.assert_not_called()
        self.assertIn("receipts.example.com", session.observe()["blocked_hosts"])

    def test_browser_and_cookie_aware_request_validate_redirect_connections(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        from playwright.sync_api import Error as PlaywrightError

        requests_seen = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests_seen.append((self.headers["Host"], self.headers.get("Cookie")))
                self.send_response(302)
                target = "http://private.example.com/receipt.pdf"
                if self.path == "/loopback":
                    target = f"http://127.0.0.1:{self.server.server_port}/receipt.pdf"
                self.send_header("Location", target)
                self.end_headers()

            def log_message(self, *_args):
                pass

        original_connect = socket.socket.connect

        def resolve(host, port, *, type):
            address = {"receipts.example.com": "93.184.216.34", "private.example.com": "127.0.0.1"}[host]
            return [(socket.AF_INET, type, socket.IPPROTO_TCP, "", (address, port))]

        def connect(sock, address):
            self.assertEqual(address, ("93.184.216.34", 80))
            return original_connect(sock, server.server_address)

        with ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = "http://receipts.example.com/"
                session = self.session()
                session.allowed_hosts.append("private.example.com")
                with patch("src.vendors.network.socket.getaddrinfo", side_effect=resolve) as dns, \
                     patch.object(socket.socket, "connect", connect):
                    with self.assertRaisesRegex(PlaywrightError, "SOCKS_CONNECTION_FAILED"):
                        session.execute(Step(action="navigate", value=url))
                    with self.assertRaisesRegex(PlaywrightError, "SOCKS_CONNECTION_FAILED"):
                        session.execute(Step(action="navigate", value=url + "loopback"))
                    session.context.add_cookies([{"name": "receipt", "value": "session", "url": url}])
                    with self.assertRaises(PlaywrightError):
                        session.execute(Step(action="request", value=url))
                    looked_up = [call.args[0] for call in dns.call_args_list]
                    self.assertGreaterEqual(looked_up.count("receipts.example.com"), 2)
                    self.assertGreaterEqual(looked_up.count("private.example.com"), 2)
                self.assertEqual(requests_seen, [
                    ("receipts.example.com", None),
                    ("receipts.example.com", None),
                    ("receipts.example.com", "receipt=session"),
                ])
                self.assertEqual(session.observe()["blocked_hosts"], ["127.0.0.1", "private.example.com"])
            finally:
                server.shutdown()
                thread.join()

    def test_inspection_requires_observed_script_and_reuses_bounded_cache(self):
        session = self.session()
        session.page.route("**/*", lambda route: route.fulfill(content_type="text/html", body='<script src="/app.js"></script>'))
        session.page.goto("https://receipts.example.com/")
        with patch("src.vendors.engine.download_script", return_value='fallback="https://fallback.example.net/invoice"') as read:
            with self.assertRaisesRegex(ValueError, "observed script"):
                session.inspect_script("https://receipts.example.com/invented.js")
            session.inspect_script("https://receipts.example.com/app.js", "fallback")
            session.inspect_script("https://receipts.example.com/app.js", "invoice")
            read.assert_called_once()
        self.assertIn("fallback.example.net", session.observe()["observed_hosts"])

    def test_discovery_recovers_inspects_bundle_approves_fallback_and_replays(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"}, "vendors": {"directory": directory}})
            registry = VendorRegistry(directory)
            original_open = FlowSession._open_browser
            opened = []
            def open_fixture(session):
                if session.page:
                    return
                original_open(session)
                opened.append(session)
                def fixture(route):
                    url = route.request.url
                    if url.endswith("receipt.pdf"):
                        route.fulfill(content_type="application/pdf", body=PDF,
                                      headers={"Content-Disposition": "attachment; filename=receipt.pdf"})
                    elif url.endswith("app.js"):
                        route.fulfill(content_type="application/javascript", body='console.error("Rendering failed");')
                    elif "fallback.example.net" in url:
                        route.fulfill(content_type="text/html", body='<a id="pdf" href="/receipt.pdf">Download</a>')
                    else:
                        route.fulfill(content_type="text/html", body='<script src="/app.js"></script>')
                session.context.route("**/*", fixture)
            planner = Mock()
            planner.next_step.side_effect = [
                {"step": {"action": "extract", "pattern": r'/invoice/([^"\s]+)', "target": "token"}},
                {"step": {"action": "navigate", "value": "https://receipts.example.com/invoice/{token}"}},
                {"stop": "No download visible"},
                {"inspect_script": {"url": "https://receipts.example.com/app.js", "query": "fallback"}},
                {"approve_host": {"host": "fallback.example.net"}},
                {"step": {"action": "navigate", "value": "https://fallback.example.net/invoice/{token}"}},
                {"step": {"action": "download", "selector": "#pdf"}},
            ]
            approve = Mock(return_value=True)
            with patch.object(FlowSession, "_open_browser", open_fixture), \
                 patch("src.vendors.discovery.check_url"), \
                 patch("src.vendors.engine.download_script", return_value='const fallback="https://fallback.example.net/invoice/";'):
                vendor, files, path = VendorLearner(cfg, registry, planner).learn(message(),
                    vendor_id="example", vendor_name="Example", approve_host=approve)
            self.assertEqual(len(opened), 2)
            self.assertEqual(files[0]["data"], PDF)
            self.assertTrue(path.exists())
            self.assertEqual(len(vendor.steps), 4, "Investigations must not become replay steps")
            self.assertIn("fallback.example.net", vendor.allowed_hosts)
            approve.assert_called_once_with(unittest.mock.ANY, "fallback.example.net")
            contexts = [call.args[0] for call in planner.next_step.call_args_list]
            self.assertTrue(any(c["observation"]["console_errors"] for c in contexts))
            self.assertTrue(any(c["observation"]["network"] for c in contexts))
            self.assertTrue(any(any("recovery" in h for h in c["history"]) for c in contexts))

    def test_browser_learning_and_fresh_replay_promote_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"},
                                           "vendors": {"directory": directory}})
            registry = VendorRegistry(directory)
            original_open = FlowSession._open_browser
            opened = []
            def open_fixture(session):
                if session.page:
                    return
                original_open(session)
                opened.append(session)
                def fixture(route):
                    if route.request.url.endswith("receipt.pdf"):
                        route.fulfill(status=200, content_type="application/pdf", body=PDF,
                                      headers={"Content-Disposition": "attachment; filename=receipt.pdf"})
                    else:
                        route.fulfill(status=200, content_type="text/html", body='<a id="pdf" href="/receipt.pdf">Download receipt</a>')
                session.context.route("**/*", fixture)
            planner = Mock()
            planner.next_step.side_effect = [
                {"step": {"action": "extract", "pattern": r'(https://[^"\s]+)'}},
                {"step": {"action": "navigate", "value": "{url}"}},
                {"step": {"action": "download", "selector": "#pdf"}},
            ]
            with patch.object(FlowSession, "_open_browser", open_fixture):
                vendor, files, path = VendorLearner(cfg, registry, planner).learn(message(), vendor_id="example", vendor_name="Example")
            self.assertEqual(len(opened), 2, "Learning and replay must use distinct browser contexts")
            self.assertEqual(files[0]["data"], PDF)
            self.assertTrue(path.exists())
            self.assertEqual(registry.match(message()).id, vendor.id)


if __name__ == "__main__":
    unittest.main()
