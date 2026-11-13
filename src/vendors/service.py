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
    def __init__(self, cfg, approve, allow_discovery=True, vendor_identity=None):
        self.cfg, self.approve, self.allow_discovery = cfg, approve, allow_discovery
        self.vendor_identity = vendor_identity
        self.registry = VendorRegistry(cfg.vendors.directory) if cfg.vendors.enabled else None
        self.engine = VendorEngine(cfg)

    def resolve(self, message, dry_run=False):
        vendor = self.registry.match(message) if self.registry else None
        try:
            if vendor and (vendor.steps or vendor.legacy_rule):
                return self.engine.run(vendor, message)
            result = extract_from_email_body(message, self.cfg)
            if result:
                for receipt in result:
                    validate_pdf(receipt["data"], self.cfg.drive.max_file_size_mb * 1024 * 1024)
                return result
        except Exception:
            logger.warning("Receipt extraction failed for message %s; discovery is required", message.id)
        if dry_run:
            return []
        if not self.registry or not self.allow_discovery or not self.cfg.discovery.enabled:
            raise DiscoveryRequired(f"Message {message.id} needs vendor discovery. Run learn-vendor to create or repair its config.")
        hosts = discovery_hosts(message, vendor)
        if not self.approve(message, vendor, hosts):
            raise DiscoveryRequired(f"Discovery declined for message {message.id}; stopped without marking it processed")
        identity = {}
        if not vendor:
            if not self.vendor_identity:
                raise DiscoveryRequired("A vendor ID and display name are required; use learn-vendor with --vendor-id and --vendor-name")
            identity = self.vendor_identity(message)
        try:
            _, attachments, path = VendorLearner(self.cfg, self.registry).learn(message, vendor, hosts, **identity)
        except Exception as exc:
            raise DiscoveryRequired(f"Discovery failed for message {message.id}: {exc}") from exc
        logger.info("Verified vendor config saved: %s", path)
        return attachments
