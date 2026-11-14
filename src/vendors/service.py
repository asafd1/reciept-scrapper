from __future__ import annotations

import logging

from src.extractors.custom import extract_from_email_body
from .discovery import VendorLearner, discovery_hosts
from .engine import VendorEngine
from .network import validate_pdf
from .registry import VendorRegistry

logger = logging.getLogger(__name__)


class DiscoveryRequired(RuntimeError):
    """Stop the run without labeling the unresolved thread."""


class ReceiptResolver:
    def __init__(self, cfg, approve, allow_discovery=True, vendor_identity=None, approve_host=None):
        self.cfg, self.approve, self.allow_discovery = cfg, approve, allow_discovery
        self.vendor_identity = vendor_identity
        self.approve_host = approve_host
        self.registry = VendorRegistry(cfg.vendors.directory) if cfg.vendors.enabled else None
        self.engine = VendorEngine(cfg)

    def discover(self, message, vendor=None):
        """Run the shared approved discovery and replay path for one message."""
        if not self.registry or not self.allow_discovery or not self.cfg.discovery.enabled:
            raise DiscoveryRequired("Vendor discovery is disabled")
        vendor = vendor or self.registry.match(message)
        hosts = discovery_hosts(message, vendor)
        if not self.approve(message, vendor, hosts):
            raise DiscoveryRequired(f"Discovery declined for message {message.id}; no config changed")
        if not self.vendor_identity:
            raise DiscoveryRequired("Interactive vendor approval is required")
        try:
            _, attachments, path = VendorLearner(self.cfg, self.registry).learn(
                message, vendor, hosts, review=self.vendor_identity, approve_host=self.approve_host)
        except Exception as exc:
            raise DiscoveryRequired(f"Discovery failed for message {message.id}: {exc}") from exc
        logger.info("Verified vendor config saved: %s", path)
        return attachments

    def resolve(self, message, dry_run=False):
        vendor = self.registry.match(message) if self.registry else None
        try:
            if vendor and (vendor.steps or vendor.legacy_rule):
                result = self.engine.run(vendor, message)
                if result:
                    return result
            result = extract_from_email_body(message, self.cfg)
            if result:
                for receipt in result:
                    validate_pdf(receipt["data"], self.cfg.drive.max_file_size_mb * 1024 * 1024)
                return result
        except Exception as exc:
            if "BrowserType.launch" in str(exc) and "Executable doesn't exist" in str(exc):
                raise DiscoveryRequired("Playwright Chromium is not installed. Install it with python -m playwright install chromium, or set PLAYWRIGHT_BROWSERS_PATH to the installed browser directory.") from exc
            logger.warning("Receipt extraction failed for message %s; discovery is required", message.id)
        if dry_run:
            return []
        if not self.registry or not self.allow_discovery or not self.cfg.discovery.enabled:
            raise DiscoveryRequired(f"Message {message.id} needs vendor discovery. Run python -m src.main process interactively.")
        try:
            return self.discover(message, vendor)
        except Exception as exc:
            raise DiscoveryRequired(f"Discovery failed for message {message.id}: {exc}") from exc
