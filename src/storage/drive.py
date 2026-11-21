"""
Google Drive storage — port of DriveManager.gs.
Saves files to a configured base folder with year-based subfolders.
"""
from __future__ import annotations

import hashlib
import io
import logging

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from config.config_schema import AppConfig
from src.gmail.client import GmailClient
from src.receipts import Receipt, safe_component

logger = logging.getLogger(__name__)


class DriveStorage:
    """Manages file uploads and folder structure on Google Drive."""

    def __init__(self, client: GmailClient, cfg: AppConfig):
        self.client = client
        self.cfg = cfg
        self._year_folder_cache: dict[int, str] = {}
        self._vendor_folder_cache: dict[tuple[int, str], str] = {}

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def validate(self) -> bool:
        """Check that the configured base folder exists and is accessible."""
        folder_id = self.cfg.drive.base_folder_id
        try:
            meta = (
                self.client.drive
                .files()
                .get(fileId=folder_id, fields="id, name")
                .execute()
            )
            logger.info("Base Drive folder validated: %s", meta.get("name"))
            return True
        except HttpError as e:
            logger.error("Cannot access Drive folder %s: %s", folder_id, e)
            return False

    def get_or_create_year_folder(self, year: int) -> str:
        """Return the ID of the year subfolder, creating it if necessary."""
        if year in self._year_folder_cache:
            return self._year_folder_cache[year]

        base_id = self.cfg.drive.base_folder_id

        if not self.cfg.drive.create_year_folders:
            return base_id

        year_name = str(year)
        folder_id = self._find_folder(year_name, base_id)

        if not folder_id:
            logger.info("Creating year folder: %s", year_name)
            folder_id = self._create_folder(year_name, base_id)

        self._year_folder_cache[year] = folder_id
        return folder_id

    def get_or_create_vendor_folder(self, year: int, vendor_name: str, vendor_key: str) -> str:
        key = (year, vendor_key)
        if key in self._vendor_folder_cache:
            return self._vendor_folder_cache[key]
        parent_id = self.get_or_create_year_folder(year)
        name = safe_component(vendor_name)
        prefix = f"'{_escape(parent_id)}' in parents and trashed = false and mimeType = 'application/vnd.google-apps.folder'"
        existing = self._list_files(prefix + f" and appProperties has {{ key='receiptVendor' and value='{_escape(vendor_key)}' }}")
        if not existing:
            existing = self._list_files(prefix + f" and name = '{_escape(name)}'")
            # Distinct vendors with the same display name must not share a folder.
            if existing and all(item.get("appProperties", {}).get("receiptVendor") not in (None, vendor_key) for item in existing):
                name = f"{name}_{vendor_key[:8]}"
                existing = self._list_files(prefix + f" and name = '{_escape(name)}'")
        folder_id = existing[0]["id"] if existing else self._create_folder(name, parent_id, {"receiptVendor": vendor_key})
        self._vendor_folder_cache[key] = folder_id
        return folder_id

    def _list_files(self, query: str) -> list[dict]:
        files, token = [], None
        while True:
            result = self.client.drive.files().list(
                q=query, fields="nextPageToken,files(id,name,md5Checksum,appProperties)",
                pageSize=1000, pageToken=token,
            ).execute()
            files.extend(result.get("files", []))
            token = result.get("nextPageToken")
            if not token:
                return files

    def find_duplicate(self, receipt: Receipt) -> bool:
        props = receipt.properties(self.cfg.drive.base_folder_id)
        terms = {key: f"appProperties has {{ key='{key}' and value='{_escape(value)}' }}" for key, value in props.items()}
        vendor = terms["receiptVendor"]
        if receipt.previous_vendor_id:
            previous = hashlib.sha256(receipt.previous_vendor_id.encode()).hexdigest()
            vendor = f"({vendor} or appProperties has {{ key='receiptVendor' and value='{previous}' }})"
        query = ("trashed = false and " + terms["receiptRoot"] + " and " + vendor
                 + " and (" + terms["receiptSha256"] + " or " + terms["receiptSource"] + ")")
        result = self.client.drive.files().list(q=query, fields="files(id)", pageSize=1).execute()
        return bool(result.get("files"))

    def save_receipt(self, receipt: Receipt) -> tuple[str, str] | None:
        """Return filename and file ID, or None for a confirmed duplicate."""
        if self.cfg.processing.duplicate_check and self.find_duplicate(receipt):
            return None
        folder_id = self.get_or_create_vendor_folder(receipt.date.year, receipt.vendor_name, receipt.vendor_key)
        existing = self._list_files(f"'{_escape(folder_id)}' in parents and trashed = false")
        if self.cfg.processing.duplicate_check:
            # Also recognize identical legacy/manual files with no app properties.
            md5 = hashlib.md5(receipt.data, usedforsecurity=False).hexdigest()
            if any(item.get("md5Checksum") == md5 for item in existing):
                return None
        filename = self.choose_filename(receipt, {item["name"] for item in existing})
        file_id = self.save_file(folder_id, filename, receipt.data, receipt.content_type,
                                 properties=receipt.properties(self.cfg.drive.base_folder_id))
        return filename, file_id

    @staticmethod
    def choose_filename(receipt: Receipt, existing_names: set[str]) -> str:
        if receipt.filename not in existing_names:
            return receipt.filename
        parts = [receipt.document_type] if receipt.document_type else []
        parts.append(safe_component(receipt.document_number)[:32] if receipt.document_number else receipt.sha256[:12])
        discriminator = "_".join(parts)
        candidate = receipt.collision_name(discriminator)
        if candidate not in existing_names:
            return candidate
        discriminator += "_" + receipt.sha256[:12]
        for number in range(1, 10000):
            candidate = receipt.collision_name(discriminator + (f"_{number}" if number > 1 else ""))
            if candidate not in existing_names:
                return candidate
        raise ValueError("Could not allocate a unique receipt filename")

    def save_file(self, folder_id: str, filename: str, data: bytes, mime_type: str,
                  properties: dict[str, str] | None = None) -> str:
        """Upload *data* to Drive as *filename* inside *folder_id*. Returns file ID."""
        logger.info("Saving to Drive: %s (%d bytes)", filename, len(data))

        file_metadata = {"name": filename, "parents": [folder_id]}
        if properties:
            file_metadata["appProperties"] = properties
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=False)

        created = (
            self.client.drive
            .files()
            .create(body=file_metadata, media_body=media, fields="id, name")
            .execute()
        )
        logger.info("Saved: %s (id=%s)", created.get("name"), created.get("id"))
        return created["id"]

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _find_folder(self, name: str, parent_id: str) -> str | None:
        q = (
            f"'{_escape(parent_id)}' in parents "
            f"and name = '{_escape(name)}' "
            f"and mimeType = 'application/vnd.google-apps.folder' "
            f"and trashed = false"
        )
        results = (
            self.client.drive
            .files()
            .list(q=q, fields="files(id)", pageSize=1)
            .execute()
        )
        files = results.get("files", [])
        return files[0]["id"] if files else None

    def _create_folder(self, name: str, parent_id: str, properties: dict[str, str] | None = None) -> str:
        meta = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        if properties:
            meta["appProperties"] = properties
        folder = (
            self.client.drive
            .files()
            .create(body=meta, fields="id")
            .execute()
        )
        return folder["id"]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")
