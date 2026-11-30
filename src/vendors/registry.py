from __future__ import annotations

import os
import re
import shutil
import tempfile
import unicodedata
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path

import yaml

from .schema import Match, Vendor, VendorFlow


def sender_display_name(message) -> str:
    name, _ = parseaddr(message.get_from())
    try:
        return str(make_header(decode_header(name)))
    except (HeaderParseError, LookupError, UnicodeError):
        return name


def _normalized_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def _matches(rule: Match, message) -> bool:
    sender = parseaddr(message.get_from())[1].lower()
    if rule.senders and not any(
        sender == entry.lower() or (entry.startswith("@") and sender.endswith(entry.lower()))
        for entry in rule.senders
    ):
        return False
    if rule.sender_names and _normalized_name(sender_display_name(message)) not in {
        _normalized_name(name) for name in rule.sender_names
    }:
        return False
    if rule.subject_pattern and not re.search(rule.subject_pattern, message.get_subject(), re.I):
        return False
    return not rule.body_pattern or bool(re.search(rule.body_pattern, message.get_body(), re.I))


def matching_flow(vendor: Vendor, message) -> VendorFlow | None:
    return next((flow for flow in (vendor, *vendor.variants) if _matches(flow.match, message)), None)


def vendor_with_flow(vendor: Vendor, flow: VendorFlow) -> Vendor:
    return vendor.model_copy(update=dict(match=flow.match, allowed_hosts=flow.allowed_hosts,
                                         steps=flow.steps, timeout=flow.timeout))


def format_vendor_yaml(vendor: Vendor, *, exclude_defaults: bool = False) -> str:
    fields = vendor.model_dump(exclude_none=True, exclude_defaults=exclude_defaults)
    field_order = (
        "id", "name", "display_name", "identity_domains", "vendor_key", "document_type",
        "recurring_bill_days", "metadata", "match", "allowed_hosts", "steps", "variants", "timeout", "version",
    )
    ordered = {key: fields[key] for key in field_order if key in fields}
    ordered.update(fields)
    return yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True)


class VendorRegistry:
    def __init__(self, directory: str):
        self.directory = Path(directory)
        self.vendors: dict[str, Vendor] = {}
        self.paths: dict[str, Path] = {}
        self.reload()

    def reload(self):
        vendors, paths = {}, {}
        for path in sorted([*self.directory.glob("*.yaml"), *self.directory.glob("*.yml")]):
            try:
                vendor = Vendor.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
                if vendor.id in vendors:
                    raise ValueError(f"Duplicate vendor id: {vendor.id}")
                vendors[vendor.id], paths[vendor.id] = vendor, path
            except Exception as exc:
                raise ValueError(f"Invalid vendor config {path}: {exc}") from exc
        self.vendors, self.paths = vendors, paths

    def match(self, message) -> Vendor | None:
        matches = []
        for vendor in self.vendors.values():
            flow = matching_flow(vendor, message)
            if flow is not None:
                matches.append(vendor if flow is vendor else vendor_with_flow(vendor, flow))
        if len(matches) > 1:
            raise ValueError("Ambiguous vendor match: " + ", ".join(v.id for v in matches))
        return matches[0] if matches else None

    def sender_name_candidates(self, message) -> list[Vendor]:
        name = _normalized_name(sender_display_name(message))
        if not name:
            return []
        return [vendor for vendor in self.vendors.values() if any(
            name == _normalized_name(alias)
            for alias in (vendor.name, vendor.display_name or "", *vendor.match.sender_names,
                          *(alias for flow in vendor.variants for alias in flow.match.sender_names))
        )]

    def identity_candidates(self, message) -> list[Vendor]:
        address = parseaddr(message.get_from())[1].lower()
        if '@' not in address:
            return []
        domain = address.rsplit('@', 1)[1].rstrip('.')
        return [vendor for vendor in self.vendors.values() if any(
            domain == owned.lower() or domain.endswith('.' + owned.lower())
            for owned in vendor.identity_domains)]

    def save(self, vendor: Vendor, previous_id: str | None = None) -> Path:
        """Atomically promote a replay-verified recipe, retaining the previous revision."""
        vendor = Vendor.model_validate(vendor.model_dump())
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.paths.get(previous_id or vendor.id, self.directory / f"{vendor.id}.yaml")
        fd, temporary = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(format_vendor_yaml(vendor))
            if path.exists():
                shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self.reload()
        return path
