"""
Error tracking and notifications — port of ErrorHandler.gs.
"""
from __future__ import annotations

import html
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
        self.saved = []
        self.date_parts = None
        self.identity_alerts = {}
        self.warnings = []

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
        max_err = self.cfg.error_handling.max_consecutive_errors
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
        if not self.cfg.notifications.send_notifications:
            return False

        recipient = self.cfg.notifications.email.to_email
        if not recipient:
            logger.warning("[ErrorHandler] Notification email not configured")
            return False

        if critical_error:
            subject = "Receipt Scraper: Critical Error"
        else:
            result = f"found {self.successful} receipts" if self.successful else "no receipts found"
            subject = f"Receipt Scraper: {result}"
            if self.failed:
                subject += f" ({self.failed} errors)"
        body = self._unattended_body(critical_error) if unattended else self._build_body(critical_error)
        body = f"Gmail date filters: {self._range_text()}\n\n" + body
        html_body = self._details_html(body)
        body += self._details_text()

        try:
            self._send_email(recipient, subject, body, html_body)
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
            if phase not in {"configuration", "Google authentication", "Drive validation", "message processing", "bill import"}:
                phase = "processing"
            lines.append(f"Stopped during {phase}.")
        if critical_error or self.failed:
            lines.append("An operational failure occurred; inspect service logs.")
        for message_id, sender, *_ in self.unresolved:
            lines.append(f"Unresolved message {message_id} ({sender}): vendor flow requires review")
            lines.append("  python -m src.main process")
        lines.extend(self.warnings)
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
            f"  Emails scanned  : {self.scanned}",
            f"  Duplicates      : {self.duplicates}",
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

    def _range_text(self) -> str:
        if self.date_parts is None:
            return "Unavailable (search not started)"
        return " ".join(self.date_parts) if self.date_parts else "All dates (no date filter)"

    def _details_text(self) -> str:
        lines = []
        if self.saved:
            lines.append("\nSaved:")
            for sender, subject, received, vendor, filename, file_id in self.saved:
                lines.append(f"  {sender} | {subject} | {received} | {vendor or '?'} | {filename}: https://drive.google.com/file/d/{file_id}/view")
        if self.unresolved:
            lines.append("\nDiscovery needed:")
            for message_id, sender, subject, received in self.unresolved:
                lines.append(f"  {sender} | {subject} | {received} | {message_id}")
        return "\n".join(lines)

    def _details_html(self, text: str) -> str:
        # Inline styles are supported by common email clients, including Gmail.
        result = [
            '<html><body style="margin:0;padding:24px;background:#f3f5f8;'
            'font-family:Arial,Helvetica,sans-serif;color:#243047">',
            '<div style="max-width:920px;margin:0 auto;background:#ffffff;'
            'border:1px solid #e2e8f0;border-radius:8px;padding:24px">',
            '<h1 style="margin:0 0 6px;font-size:22px;color:#172554">Receipt Scraper</h1>',
            '<p style="margin:0 0 20px;color:#64748b;font-size:14px">Processing summary</p>',
        ]
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("=== Receipt Scraper") or line == "---":
                continue
            safe_line = html.escape(line)
            if line.startswith("Gmail date filters:"):
                label, value = safe_line.split(":", 1)
                result.append(f'<p style="padding:12px;background:#eff6ff;border-radius:6px;'
                              f'font-size:14px;line-height:1.5"><strong>{label}:</strong>{value}</p>')
            elif line in ("Summary:", "Error Details:") or line.startswith("Error Details ("):
                result.append(f'<h2 style="margin:22px 0 10px;font-size:17px;color:#172554">{safe_line}</h2>')
            else:
                result.append(f'<p style="margin:6px 0;font-size:14px;line-height:1.5;'
                              f'overflow-wrap:anywhere">{safe_line}</p>')

        def table(title, headers, rows):
            result.append(f'<h2 style="margin:24px 0 10px;font-size:17px;color:#172554">{title}</h2>'
                          '<div style="overflow-x:auto"><table cellpadding="0" cellspacing="0" '
                          'style="width:100%;border-collapse:collapse;font-size:13px;text-align:left"><thead><tr>')
            result.extend(f'<th style="padding:10px;border-bottom:2px solid #cbd5e1;'
                          f'background:#f8fafc">{html.escape(h)}</th>' for h in headers)
            result.append("</tr></thead><tbody>")
            for row in rows:
                result.append("<tr>" + "".join(
                    f'<td style="padding:10px;border-bottom:1px solid #e2e8f0;'
                    f'vertical-align:top;overflow-wrap:anywhere">{cell}</td>' for cell in row) + "</tr>")
            result.append("</tbody></table></div>")
        if self.saved:
            rows = []
            for sender, subject, received, vendor, filename, file_id in self.saved:
                url = "https://drive.google.com/file/d/" + str(file_id) + "/view"
                rows.append([html.escape(str(v)) for v in (sender, subject, received, vendor or "?")] +
                            [f'<a href="{html.escape(url, quote=True)}">{html.escape(str(filename))}</a>'])
            table("Saved", ("Sender", "Subject", "Received date", "Vendor", "Saved file"), rows)
        if self.unresolved:
            rows = [[html.escape(str(v)) for v in (sender, subject, received, message_id)]
                    for message_id, sender, subject, received in self.unresolved]
            table("Discovery needed", ("Sender", "Subject", "Received date", "Message ID"), rows)
        result.append("</div></body></html>")
        return "".join(result)

    def _send_email(self, recipient: str, subject: str, body: str, html_body: str) -> None:
        settings = self.cfg.notifications.email
        sender = settings.from_email.strip()
        if not sender:
            raise NotificationError("Set notifications.email.from_email to a Resend-verified sender")
        for address in (sender, recipient):
            parsed = parseaddr(address)[1]
            if "@" not in parsed or any(c in address for c in "\r\n"):
                raise NotificationError("Notification sender or recipient address is invalid")
        try:
            api_key = get_secret(settings.api_key_secret, Path(settings.bws_config_file)).strip()
        except ConnectionCheckError:
            raise NotificationError("Could not load the Resend API key from BWS; check notifications.email.api_key_secret and BWS access") from None
        if not api_key or any(c.isspace() for c in api_key):
            raise NotificationError("The BWS Resend API key must be a nonempty plain API key")
        try:
            with requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"from": sender, "to": [recipient], "subject": subject, "text": body, "html": html_body},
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
