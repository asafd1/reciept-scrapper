"""
Error tracking and notifications — port of ErrorHandler.gs.
"""
from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path
from typing import Optional

import requests

from config.config_schema import AppConfig
from src.secrets.connection import ConnectionCheckError, get_secret

logger = logging.getLogger(__name__)


class NotificationError(Exception):
    """A sanitized notification failure, safe to include in logs."""


@dataclass
class ErrorRecord:
    context: str
    message: str
    stack_trace: str
    timestamp: datetime = field(default_factory=datetime.now)


class ErrorHandler:
    """
    Tracks successes, failures, and skips across a processing run.
    Implements a circuit-breaker pattern and sends email notifications.
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.total_processed = 0
        self.successful = 0
        self.failed = 0
        self.skipped = 0
        self.consecutive_errors = 0
        self.errors: list[ErrorRecord] = []
        self.scanned = 0
        self.duplicates = 0
        self.unresolved = []
        self.identity_alerts = {}

    def record_identity_alert(self, vendor, sender, subject):
        key = (vendor, sender)
        self.identity_alerts.setdefault(key, set()).add(subject)
        logger.warning('Possible vendor match: %s | %s | %s', vendor, sender, subject)

    def _identity_alert_lines(self):
        lines = []
        for (vendor, sender), subjects in sorted(self.identity_alerts.items()):
            lines.append(f'Possible vendor match: {vendor} | {sender}')
            lines.extend(f'  Subject: {subject}' for subject in sorted(subjects))
        return lines

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def record_success(self) -> None:
        self.total_processed += 1
        self.successful += 1
        self.consecutive_errors = 0

    def record_failure(self, context: str, exc: Exception) -> None:
        self.total_processed += 1
        self.failed += 1
        self.consecutive_errors += 1
        self.errors.append(
            ErrorRecord(
                context=context,
                message=str(exc),
                stack_trace=traceback.format_exc(),
            )
        )
        logger.error("[ErrorHandler] %s: %s", context, exc)

    def record_skipped(self, reason: str = "") -> None:
        self.total_processed += 1
        self.skipped += 1
        self.consecutive_errors = 0  # skips don't count as errors

    # ------------------------------------------------------------------
    # Circuit breaker
    # ------------------------------------------------------------------

    def should_stop(self) -> bool:
        max_err = self.cfg.errors.max_consecutive_errors
        if self.consecutive_errors >= max_err:
            logger.critical(
                "[ErrorHandler] Circuit breaker triggered after %d consecutive errors",
                self.consecutive_errors,
            )
            return True
        return False

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def summary(self) -> str:
        return (
            f"Processing complete: {self.successful} successful, "
            f"{self.failed} failed, {self.skipped} skipped "
            f"(total {self.total_processed})"
        )

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    def send_notification(self, critical_error: Optional[Exception] = None, unattended: bool = False) -> bool:
        if not self.cfg.errors.send_notifications:
            return False

        recipient = self.cfg.errors.notification_email
        if not recipient:
            logger.warning("[ErrorHandler] Notification email not configured")
            return False

        subject = (
            "Receipt Scraper: Critical Error"
            if critical_error
            else f"Receipt Scraper: Processing Complete ({self.failed} errors)"
        )
        body = self._unattended_body(critical_error) if unattended else self._build_body(critical_error)

        try:
            self._send_email(recipient, subject, body)
            logger.info("[ErrorHandler] Notification accepted by Resend for %s", recipient)
            return True
        except NotificationError as exc:
            logger.warning("[ErrorHandler] Failed to send notification: %s", exc)
        except Exception:
            # Third-party errors can include authorization headers or message data.
            logger.warning("[ErrorHandler] Failed to send notification; diagnostic details withheld")

        return False

    def _unattended_body(self, critical_error: Optional[Exception]) -> str:
        lines = ["Receipt Scraper unattended run", f"Scanned: {self.scanned}",
                 f"Saved: {self.successful}", f"Duplicates: {self.duplicates}",
                 f"Unresolved: {len(self.unresolved)}", f"Failed: {self.failed}",
                 f"Stopped early: {'yes' if critical_error else 'no'}"]
        if critical_error:
            phase = str(critical_error)
            if phase not in {"configuration", "Google authentication", "Drive validation", "message processing"}:
                phase = "processing"
            lines.append(f"Stopped during {phase}.")
        if critical_error or self.failed:
            lines.append("An operational failure occurred; inspect service logs.")
        for message_id, sender in self.unresolved:
            lines.append(f"Unresolved message {message_id} ({sender}): vendor flow requires review")
            lines.append("  python -m src.main process")
        lines.extend(self._identity_alert_lines())
        return "\n".join(lines)

    def _build_body(self, critical_error: Optional[Exception]) -> str:
        lines = ["=== Receipt Scraper Processing Summary ===\n"]

        if critical_error:
            lines.append(f"CRITICAL ERROR:\n{critical_error}\n")
            lines.append(f"Stack Trace:\n{traceback.format_exc()}\n---\n")

        lines.extend(self._identity_alert_lines())
        lines += [
            "Summary:",
            f"  Total Processed : {self.total_processed}",
            f"  Successful      : {self.successful}",
            f"  Failed          : {self.failed}",
            f"  Skipped         : {self.skipped}",
            f"  Consec. Errors  : {self.consecutive_errors}",
            "",
        ]

        if self.errors:
            lines.append(f"Error Details ({len(self.errors)}):\n---")
            for i, err in enumerate(self.errors, 1):
                lines += [
                    f"{i}. {err.context}",
                    f"   Error : {err.message}",
                    f"   Time  : {err.timestamp.isoformat()}",
                    f"   Stack : {err.stack_trace[:300]}...",
                    "",
                ]

        lines += [
            "---",
            f"Time: {datetime.now().isoformat()}",
            "Receipt Scraper - Python",
        ]
        return "\n".join(lines)

    def _send_email(self, recipient: str, subject: str, body: str) -> None:
        settings = self.cfg.errors.resend
        sender = settings.from_email.strip()
        if not sender:
            raise NotificationError("Set errors.resend.from_email to a Resend-verified sender")
        for address in (sender, recipient):
            parsed = parseaddr(address)[1]
            if "@" not in parsed or any(c in address for c in "\r\n"):
                raise NotificationError("Notification sender or recipient address is invalid")
        try:
            api_key = get_secret(settings.api_key_secret, Path(settings.bws_config_file)).strip()
        except ConnectionCheckError:
            raise NotificationError("Could not load the Resend API key from BWS; check errors.resend.api_key_secret and BWS access") from None
        if not api_key or any(c.isspace() for c in api_key):
            raise NotificationError("The BWS Resend API key must be a nonempty plain API key")
        try:
            with requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"from": sender, "to": [recipient], "subject": subject, "text": body},
                timeout=settings.timeout, allow_redirects=False,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise NotificationError(f"Resend rejected the notification (HTTP {response.status_code}); check API key permissions and sender domain verification")
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not payload["id"].strip():
                    raise NotificationError("Resend returned no email ID; notification acceptance could not be confirmed")
        except requests.RequestException:
            raise NotificationError("Resend request failed or timed out; notification acceptance could not be confirmed") from None
