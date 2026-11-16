from __future__ import annotations

import os
import re
import shutil
import tempfile
from email.utils import parseaddr
from pathlib import Path

import yaml

from .schema import Vendor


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
        sender = parseaddr(message.get_from())[1].lower()
        matches = []
        for vendor in self.vendors.values():
            rule = vendor.match
            if rule.senders and not any(
                sender == s.lower() or (s.startswith("@") and sender.endswith(s.lower()))
                for s in rule.senders
            ):
                continue
            if rule.subject_pattern and not re.search(rule.subject_pattern, message.get_subject(), re.I):
                continue
            if rule.body_pattern and not re.search(rule.body_pattern, message.get_body(), re.I):
                continue
            matches.append(vendor)
        if len(matches) > 1:
            raise ValueError("Ambiguous vendor match: " + ", ".join(v.id for v in matches))
        return matches[0] if matches else None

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
                yaml.safe_dump(vendor.model_dump(exclude_none=True), stream, sort_keys=False, allow_unicode=True)
            if path.exists():
                shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self.reload()
        return path
