from __future__ import annotations

import logging

from .discovery import VendorLearner, discovery_hosts
from .engine import VendorEngine
from .registry import VendorRegistry, matching_flow, vendor_with_flow

logger = logging.getLogger(__name__)


class DiscoveryRequired(RuntimeError):
    """Discovery did not produce an approved recipe for the message."""


class DiscoveryDeclined(DiscoveryRequired):
    """The user explicitly declined discovery for this message."""


class ReceiptResolver:
    def __init__(self, cfg, approve, allow_discovery=True, vendor_identity=None, approve_host=None,
                 review_amendment=None, on_recipe_saved=None):
        self.cfg, self.approve, self.allow_discovery = cfg, approve, allow_discovery
        self.vendor_identity = vendor_identity
        self.approve_host = approve_host
        self.review_amendment = review_amendment
        self.on_recipe_saved = on_recipe_saved
        self.registry = VendorRegistry(cfg.vendors.directory) if cfg.vendors.enabled else None
        self.engine = VendorEngine(cfg)

    def discover(self, message, vendor=None):
        """Run the shared approved discovery and replay path for one message."""
        if not self.registry or not self.allow_discovery or not self.cfg.discovery.enabled:
            raise DiscoveryRequired("Vendor discovery is disabled")
        vendor = vendor or self.registry.match(message)
        if vendor is None:
            candidates = self.registry.sender_name_candidates(message)
            if len(candidates) > 1:
                keys = ", ".join(candidate.id for candidate in candidates)
                raise DiscoveryRequired(f"Sender name matches multiple vendors ({keys}). Use learn-vendor with --vendor-id.")
            if candidates:
                vendor = candidates[0]
        if vendor:
            flow = matching_flow(vendor, message)
            if flow is not None and flow is not vendor:
                vendor = vendor_with_flow(vendor, flow)
        hosts = discovery_hosts(message, vendor)
        approved = self.approve(message, vendor, hosts)
        if approved is False:
            raise DiscoveryDeclined("Discovery declined")
        if not approved:
            raise DiscoveryRequired("Interactive discovery approval is required")
        if not self.vendor_identity and not (vendor and self.review_amendment):
            raise DiscoveryRequired("Interactive vendor approval is required")
        try:
            _, attachments, path = VendorLearner(self.cfg, self.registry).learn(
                message, vendor, hosts, review=self.vendor_identity, approve_host=self.approve_host,
                review_amendment=self.review_amendment)
        except Exception as exc:
            raise DiscoveryRequired(f"Discovery failed for message {message.id}: {exc}") from exc
        if path is not None:
            logger.info("Verified vendor config saved: %s", path)
            if self.on_recipe_saved:
                self.on_recipe_saved(path)
        return attachments

    def resolve(self, message, dry_run=False):
        vendor = self.registry.match(message) if self.registry else None
        try:
            if vendor and vendor.steps:
                result = self.engine.run(vendor, message)
                if result:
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
        except DiscoveryRequired:
            raise
        except Exception as exc:
            raise DiscoveryRequired(f"Discovery failed for message {message.id}: {exc}") from exc
