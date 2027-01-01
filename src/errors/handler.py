"""
Error tracking and notifications — port of ErrorHandler.gs.
"""
from __future__ import annotations

import html
import logging
import re
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from typing import Optional

import requests

from config.config_schema import AppConfig
from src.utils.date_utils import parse_gmail_date_string
from src.secrets.connection import ConnectionCheckError, get_secret

logger = logging.getLogger(__name__)
_TELEGRAM_TOKEN_PATTERN = r"[0-9]+:[A-Za-z0-9_-]+"
_DISCOVERY_COMMAND = "python -m src.main process"
_UNRESOLVED_TITLE = "Unresolved Receipts From Approved Senders"


def _redact_telegram_token(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    redacted = re.sub(rf"/bot{_TELEGRAM_TOKEN_PATTERN}/sendMessage", "/bot[REDACTED]/sendMessage", message)
    if redacted != message:
        record.msg = redacted
        record.args = ()
    return True


# urllib3 includes the request path in DEBUG logs, and Telegram puts its token there.
logging.getLogger("urllib3.connectionpool").addFilter(_redact_telegram_token)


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
    Implements a circuit-breaker pattern and sends run notifications.
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.total_processed = 0
        self.successful = 0
        self.failed = 0
        self.bill_import_failures = 0
        self.skipped = 0
        self.consecutive_errors = 0
        self.errors: list[ErrorRecord] = []
        self.scanned = 0
        self.duplicates = 0
        self.unresolved = []
        self.new_senders = {}
        self.saved = []
        self.date_parts = None
        self.identity_alerts = {}
        self.warnings = []
        self.finance = None

    def record_new_sender(self, message):
        address = parseaddr(message.get_from())[1].strip().casefold()
        if "@" not in address:
            return
        domain = address.rsplit("@", 1)[1]
        if not domain:
            return
        received = message.get_received_date()
        count, subject, latest = self.new_senders.get(domain, (0, "", ""))
        if not count or received > latest:
            subject, latest = message.get_subject(), received
        self.new_senders[domain] = (count + 1, subject, latest)

    def _sender_rows(self):
        return sorted(((domain, *values) for domain, values in self.new_senders.items()),
                      key=lambda row: row[3], reverse=True)

    def _review_prompt(self):
        actions = []
        if self.unresolved:
            actions.append("resolve the unresolved receipt(s)")
        if self.new_senders:
            actions.append("include/exclude the new sender domains")
        return "Run this once to " + " and ".join(actions) + ":"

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
        settings = self.cfg.notifications
        if not settings.send_notifications:
            return False

        recipient = settings.email.to_email
        telegram_configured = settings.telegram.chat_id != ""
        if not recipient and not telegram_configured:
            logger.warning("[ErrorHandler] No notification channel configured")
            return False

        if critical_error:
            subject = "Receipt Scraper: Critical Error"
        else:
            items = []
            if self.successful:
                items.append(f"{self.successful} receipt{'s' if self.successful != 1 else ''}")
            reports = self.finance.counts["saved"] if self.finance else 0
            if reports:
                items.append(f"{reports} finance report{'s' if reports != 1 else ''}")
            result = "found " + " and ".join(items) if items else "no items found"
            subject = f"Receipt Scraper: {result}"
            errors = self.failed + (len(self.finance.errors) if self.finance else 0)
            if errors:
                subject += f" ({errors} error{'s' if errors != 1 else ''})"
        body = self._unattended_body(critical_error) if unattended else self._build_body(critical_error)
        filters = f"Gmail date filters: {self._range_text()}"
        body = f"{filters}\n\n" + body
        text_body = body + self._details_text()

        accepted = False
        if recipient:
            try:
                if unattended:
                    notes = "\n".join([filters, *self._unattended_notes(critical_error)])
                    html_body = self._details_html(notes, self._counts(critical_error))
                else:
                    html_body = self._details_html(body)
                self._send_email(recipient, subject, text_body, html_body)
                logger.info("[ErrorHandler] Notification accepted by Resend for %s", recipient)
                accepted = True
            except NotificationError as exc:
                logger.warning("[ErrorHandler] Failed to send Resend notification: %s", exc)
            except Exception:
                logger.warning("[ErrorHandler] Failed to send Resend notification; diagnostic details withheld")

        if telegram_configured:
            try:
                self._send_telegram(critical_error)
                logger.info("[ErrorHandler] Notification accepted by Telegram")
                accepted = True
            except NotificationError as exc:
                logger.warning("[ErrorHandler] Failed to send Telegram notification: %s", exc)
            except Exception:
                logger.warning("[ErrorHandler] Failed to send Telegram notification; diagnostic details withheld")

        return accepted

    def _counts(self, critical_error):
        return {"Scanned": self.scanned, "Saved": self.successful, "Duplicates": self.duplicates,
                "Unresolved": len(self.unresolved), "Failed": self.failed,
                "Stopped early": "yes" if critical_error else "no"}

    def _unattended_body(self, critical_error: Optional[Exception]) -> str:
        lines = ["Receipt Scraper unattended run"]
        lines.extend(f"{name}: {value}" for name, value in self._counts(critical_error).items())
        lines.extend(self._unattended_notes(critical_error))
        return "\n".join(lines)

    def _unattended_notes(self, critical_error):
        lines = []
        if critical_error:
            phase = str(critical_error)
            if phase not in {"configuration", "Google authentication", "Drive validation", "message processing", "sender review", "bill import"}:
                phase = "processing"
            lines.append(f"Stopped during {phase}.")
        if critical_error or self.failed:
            lines.append("An operational failure occurred; inspect service logs.")
        lines.extend(self.warnings)
        lines.extend(self._identity_alert_lines())
        return lines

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
        if self.finance:
            lines.append(self.finance.summary())
            lines.extend(f"Finance {mid} | {stage} | {reason}" for mid, stage, reason in self.finance.errors)
        if self.saved:
            lines.append("\nSaved:")
            for sender, subject, received, vendor, filename, file_id in self.saved:
                lines.append(f"  {sender} | {subject} | {received} | {vendor or '?'} | {filename}: https://drive.google.com/file/d/{file_id}/view")
        if self.unresolved:
            lines.append(f"\n\n{_UNRESOLVED_TITLE}")
            for message_id, sender, subject, received in self.unresolved:
                lines.append(f"  {sender} | {subject} | {received} | {message_id}")
        if self.new_senders:
            lines.append("\n\nNew Senders")
            for domain, count, subject, received in self._sender_rows():
                lines.append(f"  {domain} | {count} message(s) | {subject} | {received}")
        if self.unresolved or self.new_senders:
            lines.extend(("\n" + self._review_prompt(), _DISCOVERY_COMMAND))
        return "\n".join(lines)

    def _details_html(self, text: str, counts=None) -> str:
        # Inline styles are supported by common email clients, including Gmail.
        title = "Receipt Scraper unattended run" if counts else "Receipt Scraper"
        result = [
            '<html><body style="margin:0;padding:24px;background:#f3f5f8;'
            'font-family:Arial,Helvetica,sans-serif;color:#243047">',
            '<div style="max-width:920px;margin:0 auto;background:#ffffff;'
            'border:1px solid #e2e8f0;border-radius:8px;padding:24px">',
            f'<h1 style="margin:0 0 16px;font-size:22px;color:#172554">{title}</h1>',
        ]
        warning_lines = {line.strip() for warning in self.warnings for line in warning.splitlines()}

        def table(title, headers, rows, intro=""):
            if title:
                result.append(f'<h2 style="margin:24px 0 10px;font-size:17px;color:#172554">{title}</h2>')
            if intro:
                result.append(f'<p style="margin:0 0 12px;font-size:14px;line-height:1.5">{intro}</p>')
            result.append('<div style="overflow-x:auto"><table cellpadding="0" cellspacing="0" '
                          'style="width:100%;border-collapse:collapse;font-size:13px;text-align:left"><thead><tr>')
            result.extend(f'<th style="padding:10px;border-bottom:2px solid #cbd5e1;'
                          f'background:#f8fafc">{html.escape(h)}</th>' for h in headers)
            result.append("</tr></thead><tbody>")
            for row in rows:
                result.append("<tr>" + "".join(
                    f'<td style="padding:10px;border-bottom:1px solid #e2e8f0;'
                    f'vertical-align:top;overflow-wrap:anywhere">{cell}</td>' for cell in row) + "</tr>")
            result.append("</tbody></table></div>")

        if counts:
            table("", counts.keys(), [[str(v).capitalize() for v in counts.values()]])
        if self.finance:
            totals = self.finance.counts
            table("Finance reports", [key.title() for key in totals], [[str(v) for v in totals.values()]])
            if self.finance.errors:
                table("Finance errors", ("Message ID", "Step", "Reason"),
                      [[html.escape(value) for value in row] for row in self.finance.errors])
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("=== Receipt Scraper") or line == "---":
                continue
            safe_line = html.escape(line)
            if line in warning_lines:
                result.append(f'<p style="margin:12px 0;padding:12px;background:#fff4ce;'
                              f'border-left:4px solid #b45309;color:#78350f;font-size:14px;'
                              f'line-height:1.5;overflow-wrap:anywhere"><strong>{safe_line}</strong></p>')
            elif line.startswith("Gmail date filters:"):
                label, value = safe_line.split(":", 1)
                result.append(f'<p style="padding:12px;background:#eff6ff;border-radius:6px;'
                              f'font-size:14px;line-height:1.5"><strong>{label}:</strong>{value}</p>')
            elif line in ("Summary:", "Error Details:") or line.startswith("Error Details ("):
                result.append(f'<h2 style="margin:22px 0 10px;font-size:17px;color:#172554">{safe_line}</h2>')
            else:
                result.append(f'<p style="margin:6px 0;font-size:14px;line-height:1.5;'
                              f'overflow-wrap:anywhere">{safe_line}</p>')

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
            table(_UNRESOLVED_TITLE, ("Sender", "Subject", "Received date", "Message ID"), rows)
        if self.new_senders:
            rows = [[html.escape(str(value)) for value in row] for row in self._sender_rows()]
            total = sum(count for count, _, _ in self.new_senders.values())
            table("New Senders", ("Sender domain", "Messages", "Latest subject", "Received"), rows,
                  intro=f"{len(rows)} domain{'s' if len(rows) != 1 else ''} · {total} message{'s' if total != 1 else ''}")
        if self.unresolved or self.new_senders:
            result.append(f'<p>{self._review_prompt()}</p><pre style="padding:12px;background:#eff6ff">'
                          f'<code>{_DISCOVERY_COMMAND}</code></pre>')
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

    def _telegram_range(self):
        if self.date_parts is None:
            return "Unavailable"
        if not self.date_parts:
            return "All dates"
        dates = dict(part.split(":", 1) for part in self.date_parts)
        start = parse_gmail_date_string(dates["after"]) if "after" in dates else None
        # Gmail's before filter excludes the specified day.
        end = (parse_gmail_date_string(dates["before"]) - timedelta(days=1)
               if "before" in dates else datetime.now())
        end_label = f"{end:%b} {end.day}, {end.year}"
        if start is None:
            return f"Through {end_label}"
        return f"{start:%b} {start.day}, {start.year} – {end_label}"

    def _telegram_payload(self, critical_error):
        saved = len(self.saved)
        marker = "🟢" if saved else "🔘"
        lines = [f"<b>Time range</b> · {self._telegram_range()}",
                 f"{marker} <b>Saved receipts</b> · {saved}"]
        errors = self.failed + self.bill_import_failures + int(bool(critical_error))
        if self.finance:
            errors += len(self.finance.errors)
        if errors:
            lines.append(f"🔴 <b>Errors</b> · {errors}")
        payload = {"chat_id": self.cfg.notifications.telegram.chat_id,
                   "text": "\n".join(lines), "parse_mode": "HTML"}
        if self.unresolved or self.new_senders:
            button = {"text": "Discovery required · 📋 Copy Command",
                      "copy_text": {"text": _DISCOVERY_COMMAND}}
            payload["reply_markup"] = {"inline_keyboard": [[button]]}
        return payload

    def _send_telegram(self, critical_error: Optional[Exception]) -> None:
        settings = self.cfg.notifications.telegram
        try:
            token = get_secret(settings.bot_token_secret, Path(settings.bws_config_file)).strip()
        except ConnectionCheckError:
            raise NotificationError("Could not load the Telegram bot token from BWS; check notifications.telegram.bot_token_secret and BWS access") from None
        if not re.fullmatch(_TELEGRAM_TOKEN_PATTERN, token):
            raise NotificationError("The BWS Telegram secret must contain a bot token")

        try:
            with requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=self._telegram_payload(critical_error),
                timeout=settings.timeout, allow_redirects=False,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise NotificationError(f"Telegram rejected the notification (HTTP {response.status_code}); check the bot token and chat access")
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    raise NotificationError("Telegram did not confirm notification acceptance; check the bot and chat configuration")
        except requests.RequestException:
            raise NotificationError("Telegram request failed or timed out; notification acceptance could not be confirmed") from None
