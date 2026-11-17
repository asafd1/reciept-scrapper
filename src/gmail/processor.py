"""
Email processor — retrieves threads/messages from Gmail and marks processed ones.
Port of EmailProcessor.gs.
"""
from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from email import message_from_bytes
from email.header import decode_header
from email.utils import parseaddr
from typing import Any

from googleapiclient.errors import HttpError

from config.config_schema import AppConfig
from src.gmail.client import GmailClient
from src.gmail.query_builder import build_gmail_query

logger = logging.getLogger(__name__)


def sender_matches(sender: str, rules: list[str]) -> bool:
    address = parseaddr(sender)[1].casefold()
    if "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1]
    for raw in rules:
        rule = raw.strip().casefold()
        if rule.startswith("@"):
            rule = rule[1:]
        if not rule:
            continue
        if "@" in rule:
            if address == rule:
                return True
        elif domain == rule or domain.endswith("." + rule):
            return True
    return False


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

class EmailMessage:
    """Thin wrapper around a parsed Gmail API message."""

    def __init__(self, raw: dict):
        self.id: str = raw["id"]
        self.thread_id: str = raw.get("threadId", "")
        self._internal_date = raw.get("internalDate")
        self._headers: dict[str, str] = self._parse_headers(raw)
        self._parts: list[dict] = self._collect_parts(raw.get("payload", {}))
        self._payload: dict = raw.get("payload", {})

    # ------------------------------------------------------------------
    # Header helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_headers(raw: dict) -> dict[str, str]:
        headers = {}
        for h in raw.get("payload", {}).get("headers", []):
            headers[h["name"].lower()] = h["value"]
        return headers

    def get_subject(self) -> str:
        return self._decode_header_value(self._headers.get("subject", ""))

    def get_from(self) -> str:
        return self._headers.get("from", "")

    def get_date_str(self) -> str:
        return self._headers.get("date", "")

    def get_received_date(self) -> str:
        try:
            return datetime.fromtimestamp(int(self._internal_date) / 1000, timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            return self.get_date_str() or "Unknown"

    @staticmethod
    def _decode_header_value(value: str) -> str:
        parts = decode_header(value)
        decoded = []
        for chunk, charset in parts:
            if isinstance(chunk, bytes):
                decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
            else:
                decoded.append(chunk)
        return "".join(decoded)

    # ------------------------------------------------------------------
    # Body helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_parts(payload: dict) -> list[dict]:
        """Recursively collect all MIME parts."""
        parts: list[dict] = []
        if "parts" in payload:
            for p in payload["parts"]:
                parts.extend(EmailMessage._collect_parts(p))
        else:
            parts.append(payload)
        return parts

    def get_body(self) -> str:
        """Return HTML body, falling back to plain text."""
        for mime in ("text/html", "text/plain"):
            for part in self._parts:
                if part.get("mimeType") == mime:
                    data = part.get("body", {}).get("data", "")
                    if data:
                        return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
        return ""

    # ------------------------------------------------------------------
    # Attachment helpers
    # ------------------------------------------------------------------

    def get_attachments(self) -> list[dict]:
        """Return raw attachment part dicts (those with a filename)."""
        return [
            p for p in self._parts
            if p.get("filename") and p.get("body", {}).get("attachmentId")
        ]


# ---------------------------------------------------------------------------
# Processor
# ---------------------------------------------------------------------------

class EmailProcessor:
    """Fetches and iterates over receipt email threads."""

    def __init__(self, client: GmailClient, cfg: AppConfig):
        self.client = client
        self.cfg = cfg
        self.strict_errors = False
        self.date_parts = None

    def get_receipt_threads(self, review: bool = False) -> list[dict]:
        """
        Search individual messages, then group the matches by thread.
        The limit bounds matching messages, and thus also bounds threads.
        """
        if not review and not self.cfg.email.include_senders:
            return []
        query = build_gmail_query(self.cfg, review=review, date_parts=self.date_parts)
        logger.info("Gmail query: %s", query)

        try:
            response = (
                self.client.gmail
                .users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=self.cfg.email.max_threads_per_run,
                )
                .execute()
            )
        except HttpError as e:
            logger.error("Gmail API error listing threads: %s", e)
            raise

        stubs = response.get("messages", [])
        logger.info("Found %d matching message(s)", len(stubs))
        threads = {}
        for stub in stubs:
            try:
                raw = self.client.gmail.users().messages().get(
                    userId="me", id=stub["id"], format="full").execute()
                message = EmailMessage(raw)
                included = self.cfg.email.include_senders
                if review:
                    if sender_matches(message.get_from(), included + self.cfg.email.exclude_senders):
                        continue
                elif not sender_matches(message.get_from(), included):
                    continue
                group = threads.setdefault(message.thread_id, {"thread_id": message.thread_id, "messages": []})
                group["messages"].append(message)
            except Exception:
                if self.strict_errors:
                    raise
                logger.exception("Failed to fetch message %s", stub["id"])

        return list(threads.values())

    def _fetch_thread(self, thread_id: str) -> dict:
        """Fetch full thread and return parsed messages."""
        raw = (
            self.client.gmail
            .users()
            .threads()
            .get(userId="me", id=thread_id, format="full")
            .execute()
        )
        messages = [EmailMessage(m) for m in raw.get("messages", [])]
        return {"thread_id": thread_id, "messages": messages}

    def fetch_attachment_data(self, message_id: str, attachment_id: str) -> bytes:
        """Download attachment bytes from Gmail."""
        resp = (
            self.client.gmail
            .users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
            .execute()
        )
        data = resp.get("data", "")
        return base64.urlsafe_b64decode(data + "==")

    def mark_message_as_processed(self, message_id: str) -> None:
        """Label only a successfully processed matching message."""
        if not self.cfg.email.mark_as_processed:
            return

        label_name = self.cfg.email.processed_label
        label_id = self._get_or_create_label(label_name)
        if not label_id:
            if self.strict_errors:
                raise RuntimeError("Gmail label unavailable")
            return

        try:
            self.client.gmail.users().messages().modify(
                userId="me",
                id=message_id,
                body={"addLabelIds": [label_id]},
            ).execute()
            logger.debug("Message %s marked as processed", message_id)
        except HttpError as e:
            if self.strict_errors:
                raise
            logger.warning("Could not mark message as processed: %s", e)

    # ------------------------------------------------------------------
    # Label helpers
    # ------------------------------------------------------------------

    def _get_or_create_label(self, name: str) -> str | None:
        """Return label ID, creating it if it doesn't exist."""
        try:
            labels = self.client.gmail.users().labels().list(userId="me").execute()
            for lbl in labels.get("labels", []):
                if lbl["name"].lower() == name.lower():
                    return lbl["id"]

            # Create label
            new_label = (
                self.client.gmail
                .users()
                .labels()
                .create(userId="me", body={"name": name})
                .execute()
            )
            logger.info("Created Gmail label: %s", name)
            return new_label["id"]

        except HttpError as e:
            if self.strict_errors:
                raise
            logger.warning("Could not get/create label '%s': %s", name, e)
            return None
