from __future__ import annotations

import base64
import hashlib
import html
import logging
import re
from contextlib import AbstractContextManager
from pathlib import Path
from urllib.parse import urlsplit

from src.extractors.custom import _try_rule
from .network import check_url, decode_pdf, download_pdf, validate_pdf
from .schema import Step, Vendor

logger = logging.getLogger(__name__)


class FlowSession(AbstractContextManager):
    """The same interpreter is used during learning and deterministic replay."""

    def __init__(self, message, allowed_hosts: list[str], timeout=30, max_bytes=25 * 1024 * 1024, headless=True):
        self.values = {"body": html.unescape(message.get_body()), "subject": message.get_subject(), "page_url": ""}
        self.allowed_hosts, self.timeout, self.max_bytes, self.headless = allowed_hosts, timeout, max_bytes, headless
        self.playwright = self.browser = self.context = self.page = None
        self._blocked_hosts = set()

    def __exit__(self, *args):
        try:
            if self.browser:
                self.browser.close()
        finally:
            if self.playwright:
                self.playwright.stop()

    def _open_browser(self):
        if self.page:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Install playwright and run: python -m playwright install chromium") from exc
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=self.headless)
        self.context = self.browser.new_context(accept_downloads=True, service_workers="block")
        self.context.set_default_timeout(self.timeout * 1000)
        self.context.route("**/*", self._route)
        self.page = self.context.new_page()
        self.context.on("page", self._new_page)

    def _new_page(self, page):
        self.page = page

    def _route(self, route):
        try:
            check_url(route.request.url, self.allowed_hosts)
        except (ValueError, OSError):
            host = urlsplit(route.request.url).hostname or "unknown"
            if host not in self._blocked_hosts:
                self._blocked_hosts.add(host)
                logger.warning("Browser request blocked: host=%s (outside allowed scope or not publicly reachable)", host)
            route.abort()
        else:
            route.continue_()

    def _render(self, value: str) -> str:
        # Replace only named placeholders; CSS and regex braces remain literal.
        def replace(match):
            key = match.group(1)
            return self._source(key)
        return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, value)

    def _source(self, name: str) -> str:
        if self.page and name == "page_url":
            return self.page.url
        if self.page and name == "page_html":
            return self.page.locator("body").inner_html()
        if name not in self.values:
            raise ValueError(f"Unknown flow variable: {name}")
        return self.values[name]

    def execute(self, step: Step) -> bytes | None:
        if step.action == "extract":
            source = self._source(step.source)
            match = re.search(step.pattern, source, re.I)
            if not match:
                raise ValueError("Flow extraction pattern did not match")
            value = html.unescape(match.group(step.group))
            if step.decode_base64:
                value = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
            self.values[step.target] = value
        elif step.action == "template":
            self.values[step.target] = self._render(step.value)
        elif step.action == "request":
            url = self._render(step.value)
            headers = {k: self._render(v) for k, v in step.headers.items()}
            if self.context:
                # Use browser cookies for vendors whose download requires a session.
                return self._browser_request(url, headers)
            return download_pdf(url, headers, self.allowed_hosts, self.timeout, self.max_bytes)
        else:
            self._open_browser()
            if step.action == "navigate":
                url = check_url(self._render(step.value), self.allowed_hosts)
                self.page.goto(url, wait_until="domcontentloaded")
            elif step.action == "click":
                self.page.locator(step.selector).click()
            elif step.action == "wait_for":
                self.page.locator(step.selector).wait_for(state="visible")
            elif step.action == "download":
                with self.page.expect_download() as event:
                    self.page.locator(step.selector).click()
                download = event.value
                failure = download.failure()
                if failure:
                    raise ValueError("Browser download failed")
                path = Path(download.path())
                if path.stat().st_size > self.max_bytes:
                    raise ValueError("Receipt exceeds configured size limit")
                return validate_pdf(path.read_bytes(), self.max_bytes)
            self.values["page_url"] = self.page.url
        return None

    def _browser_request(self, url: str, headers: dict) -> bytes:
        from urllib.parse import urljoin
        for _ in range(6):
            check_url(url, self.allowed_hosts)
            response = self.context.request.get(url, headers=headers, timeout=self.timeout * 1000, max_redirects=0)
            try:
                if 300 <= response.status < 400:
                    url = urljoin(url, response.headers["location"])
                    continue
                if not response.ok:
                    raise ValueError(f"Receipt HTTP status: {response.status}")
                return decode_pdf(response.body(), response.headers.get("content-type", ""), self.max_bytes)
            finally:
                response.dispose()
        raise ValueError("Too many receipt redirects")

    def observe(self) -> dict:
        observation = {"variables": {k: v[:10000] for k, v in self.values.items() if k != "body"}}
        if self.page:
            observation["page_url"] = self.page.url
            observation["accessibility"] = self.page.locator("body").aria_snapshot()[:14000]
            # DOM is data only; never allow model-generated JavaScript execution.
            observation["html"] = self.page.locator("body").inner_html()[:18000]
        return observation


class VendorEngine:
    def __init__(self, cfg):
        self.cfg = cfg

    def run(self, vendor: Vendor, message) -> list[dict]:
        maximum = self.cfg.drive.max_file_size_mb * 1024 * 1024
        if vendor.legacy_rule:
            result = _try_rule(message, message.get_body(), vendor.legacy_rule)
            if not result:
                raise ValueError(f"Vendor flow failed: {vendor.id}")
            for receipt in result:
                validate_pdf(receipt["data"], maximum)
                receipt.update(name=self._filename(vendor, message), custom_extracted=True)
                self._metadata(receipt, vendor, {})
            return result
        data = None
        with FlowSession(message, vendor.allowed_hosts, vendor.timeout, maximum, self.cfg.discovery.headless) as session:
            for step in vendor.steps:
                data = session.execute(step)
            values = dict(session.values)
        validate_pdf(data, maximum)
        receipt = {"name": self._filename(vendor, message), "data": data,
                   "content_type": "application/pdf", "size": len(data), "custom_extracted": True}
        self._metadata(receipt, vendor, values)
        return [receipt]

    @staticmethod
    def _metadata(receipt, vendor, values):
        def render(template):
            return re.sub(r"\{(\w+)\}", lambda match: values[match.group(1)], template)
        receipt.update(vendor_id=render(vendor.vendor_key or vendor.id),
                       vendor_name=render(vendor.display_name or vendor.name),
                       source_id=f"vendor:{vendor.id}")
        if vendor.document_type:
            receipt["document_type"] = vendor.document_type
        for key in ("issue_date", "document_number"):
            if values.get(key):
                receipt[key] = values[key]

    @staticmethod
    def _filename(vendor, message):
        from datetime import datetime
        from email.utils import parsedate_to_datetime
        try:
            date = parsedate_to_datetime(message.get_date_str())
        except (ValueError, TypeError):
            date = datetime.now()
        identifier = hashlib.sha256(message.id.encode()).hexdigest()[:12]
        return f"{date:%Y-%m-%d}-{vendor.id}-{identifier}.pdf"
