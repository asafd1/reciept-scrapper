from __future__ import annotations

import base64
import hashlib
import html
import logging
import os
import re
from collections import deque
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import urlsplit, urljoin

from .browser_proxy import browser_proxy
from .network import decode_pdf, download_pdf, download_script, validate_pdf, validate_url
from .schema import Step, Vendor

logger = logging.getLogger(__name__)


class FlowSession(AbstractContextManager):
    """The same interpreter is used during learning and deterministic replay."""

    def __init__(
        self, message, allowed_hosts: list[str], timeout=30, max_bytes=25 * 1024 * 1024, headless=True,
        *, require_https=False,
    ):
        self.values = {"body": html.unescape(message.get_body()), "subject": message.get_subject(), "page_url": ""}
        self.allowed_hosts, self.timeout, self.max_bytes, self.headless = allowed_hosts, timeout, max_bytes, headless
        self.require_https = require_https
        self.playwright = self.browser = self.context = self.page = None
        self._browser_cleanup = ExitStack()
        self._oversized_downloads = set()
        self._blocked_hosts = set()
        self._blocked_hosts_lock = Lock()
        self._console_errors = deque(maxlen=20)
        self._network = deque(maxlen=40)
        self._script_urls = set()
        self._observed_hosts = set()
        self._scripts = {}
        self._script_findings = {}

    def __exit__(self, *args):
        self._browser_cleanup.close()

    def _open_browser(self):
        if self.page:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Install playwright and run: python -m playwright install chromium") from exc
        # Use the workspace browser installation when no explicit override is set.
        local_browsers = Path(__file__).resolve().parents[2] / ".playwright"
        use_local = "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and any(local_browsers.glob("chromium_headless_shell-*"))
        if use_local:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(local_browsers)
        try:
            self.playwright = sync_playwright().start()
        finally:
            if use_local:
                os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        self._browser_cleanup.callback(self.playwright.stop)
        downloads_path = self._browser_cleanup.enter_context(TemporaryDirectory())
        proxy = self._browser_cleanup.enter_context(
            browser_proxy(self.allowed_hosts, self.timeout, self._report_blocked_host,
                          require_https=self.require_https)
        )
        self.browser = self.playwright.chromium.launch(
            headless=self.headless, downloads_path=downloads_path,
            proxy={"server": proxy, "bypass": "<-loopback>"},
            args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        )
        self._browser_cleanup.callback(self.browser.close)
        self.context = self.browser.new_context(accept_downloads=True, service_workers="block")
        self._watch_download_sizes(downloads_path)
        self.context.set_default_timeout(self.timeout * 1000)
        self.context.route("**/*", self._route)
        self.page = self.context.new_page()
        self.context.on("page", self._new_page)
        self._attach_diagnostics(self.page)

    def _watch_download_sizes(self, downloads_path):
        from playwright.sync_api import Error as PlaywrightError

        cdp = self.browser.new_browser_cdp_session()
        # This browser has one non-default context, created above.
        context_id, = cdp.send("Target.getBrowserContexts")["browserContextIds"]

        def cancel_oversized(event):
            guid = event["guid"]
            if (event["state"] != "inProgress" or guid in self._oversized_downloads
                    or max(event["totalBytes"], event["receivedBytes"]) <= self.max_bytes):
                return
            self._oversized_downloads.add(guid)
            try:
                cdp.send("Browser.cancelDownload", {"guid": guid, "browserContextId": context_id})
            except PlaywrightError:
                # Fast downloads can finish before the cancellation arrives.
                logger.debug("Browser download cancellation failed", exc_info=True)

        cdp.on("Browser.downloadProgress", cancel_oversized)
        # Keep Playwright's GUID filenames so download.path() still resolves.
        cdp.send("Browser.setDownloadBehavior", {
            "behavior": "allowAndName", "browserContextId": context_id,
            "downloadPath": downloads_path, "eventsEnabled": True,
        })

    def _new_page(self, page):
        self.page = page
        self._attach_diagnostics(page)

    def _attach_diagnostics(self, page):
        page.on("console", lambda msg: self._console_errors.append(msg.text[:1000]) if msg.type in {"error", "warning"} else None)
        page.on("pageerror", lambda error: self._console_errors.append(str(error)[:1000]))
        page.on("response", lambda response: self._network.append({"url": response.url[:2048], "status": response.status}))
        page.on("requestfailed", lambda request: self._network.append({"url": request.url[:2048], "failure": request.failure}))
        page.on("request", self._record_request)

    def _record_request(self, request):
        self._discover_hosts(request.url)
        if request.resource_type == "script" and len(request.url) <= 2048 and len(self._script_urls) < 100:
            self._script_urls.add(request.url)

    def _discover_hosts(self, text):
        for url in re.findall(r'https?://[^\s<>"\'`\\]+', html.unescape(text))[:200]:
            try:
                host = urlsplit(url).hostname
                if host and len(self._observed_hosts) < 200:
                    self._observed_hosts.add(host.lower())
            except ValueError:
                continue

    def settle(self):
        """Bounded rendering wait; diagnostics never submit forms or solve challenges."""
        if not self.page or self.page.is_closed():
            return
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        try:
            self.page.wait_for_load_state("networkidle", timeout=min(self.timeout * 1000, 3000))
        except PlaywrightTimeout:
            pass
        placeholder = self.page.locator("flt-semantics-placeholder")
        if placeholder.count():
            # Flutter canvas apps expose their controls after accessibility activation.
            placeholder.first.dispatch_event("click", timeout=1000)

    def inspect_script(self, url, query=""):
        self.observe()  # Include scripts inserted after navigation.
        if url not in self._script_urls:
            raise ValueError("Only an observed script URL may be inspected")
        if url not in self._scripts:
            if len(self._scripts) >= 4:
                raise ValueError("Script inspection budget exhausted")
            self._scripts[url] = download_script(url, self.allowed_hosts, self.timeout,
                                                 require_https=self.require_https)
        text = self._scripts[url]
        lowered = text.lower()
        self._discover_hosts(text)
        terms = [query] if query else ["fallback", "invoice", "receipt", "download", "MailID", "https://"]
        excerpts, seen = [], set()
        for term in terms:
            start = 0
            for _ in range(8):
                index = lowered.find(term.lower(), start)
                if index < 0:
                    break
                start = index + max(1, len(term))
                bucket = index // 300
                if bucket not in seen:
                    excerpts.append(text[max(0, index - 200):index + 650])
                    seen.add(bucket)
        self._script_findings[url] = {"size": len(text), "query": query, "excerpts": "\n...\n".join(excerpts)[:24000]}

    def _route(self, route):
        try:
            validate_url(route.request.url, self.allowed_hosts, require_https=self.require_https)
        except ValueError:
            self._report_blocked_host(urlsplit(route.request.url).hostname or "unknown")
            route.abort()
        else:
            route.continue_()

    def _report_blocked_host(self, host):
        with self._blocked_hosts_lock:
            if host in self._blocked_hosts:
                return
            self._blocked_hosts.add(host)
        logger.warning("Browser request blocked: host=%r (outside allowed scope or unavailable)", host)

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
            return download_pdf(url, headers, self.allowed_hosts, self.timeout, self.max_bytes,
                                require_https=self.require_https)
        else:
            self._open_browser()
            if step.action == "navigate":
                url = validate_url(self._render(step.value), self.allowed_hosts, require_https=self.require_https)
                self.page.goto(url, wait_until="domcontentloaded")
            elif step.action == "click":
                self.page.locator(step.selector).click()
            elif step.action == "wait_for":
                self.page.locator(step.selector).wait_for(state="visible")
            elif step.action == "download":
                self._oversized_downloads.clear()
                with self.page.expect_download() as event:
                    self.page.locator(step.selector).click()
                download = event.value
                failure = download.failure()
                if failure:
                    if failure == "canceled" and self._oversized_downloads:
                        raise ValueError("Receipt exceeds configured size limit")
                    raise ValueError("Browser download failed")
                path = Path(download.path())
                if path.stat().st_size > self.max_bytes:
                    raise ValueError("Receipt exceeds configured size limit")
                return validate_pdf(path.read_bytes(), self.max_bytes)
            self.values["page_url"] = self.page.url
        return None

    def _browser_request(self, url: str, headers: dict) -> bytes:
        for _ in range(6):
            validate_url(url, self.allowed_hosts, require_https=self.require_https)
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
        with self._blocked_hosts_lock:
            observation["blocked_hosts"] = sorted(self._blocked_hosts)
        if self.page and not self.page.is_closed():
            observation["page_url"] = self.page.url
            observation["accessibility"] = self.page.locator("body").aria_snapshot()[:14000]
            # DOM is data only; never allow model-generated JavaScript execution.
            observation["html"] = self.page.locator("body").inner_html()[:18000]
            self._discover_hosts(self.page.locator("body").inner_html()[:250000])
            for src in self.page.locator("script[src]").evaluate_all("nodes => nodes.map(node => node.src).slice(0, 100)"):
                if len(src) <= 2048 and len(self._script_urls) < 100:
                    self._script_urls.add(urljoin(self.page.url, src))
                self._discover_hosts(src)
            observation["ready_state"] = self.page.evaluate("document.readyState")
        observation.update(console_errors=list(self._console_errors), network=list(self._network),
                           script_urls=sorted(self._script_urls), observed_hosts=sorted(self._observed_hosts),
                           inspected_scripts=self._script_findings)
        return observation


class VendorEngine:
    def __init__(self, cfg):
        self.cfg = cfg

    def run(self, vendor: Vendor, message) -> list[dict]:
        maximum = self.cfg.drive.max_file_size_mb * 1024 * 1024
        data = None
        with FlowSession(message, vendor.allowed_hosts, vendor.timeout, maximum, self.cfg.discovery.headless,
                         require_https=self.cfg.vendors.require_https) as session:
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
