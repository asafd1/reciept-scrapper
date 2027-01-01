"""Collect pension reports using a dedicated Gmail label and Drive tree."""
from dataclasses import dataclass, field
import hashlib
import io
import re
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path
from zoneinfo import ZoneInfo

import click
from bs4 import BeautifulSoup
from pypdf import PdfReader

from src.gmail.processor import EmailMessage, EmailProcessor
from src.secrets.connection import ConnectionCheckError, get_secret
from src.storage.drive import DriveStorage, _escape
from src.vendors.engine import VendorEngine
from src.vendors.network import _ManualRedirectSession, bounded_request, validate_url
from src.vendors.registry import VendorRegistry, _normalized_name, matching_flow, vendor_with_flow

RECIPES = Path(__file__).resolve().parents[1] / "config" / "finance_vendors"


def reserved(message):
    return (parseaddr(message.get_from())[1].lower() == "no-reply@roeto.co.il"
            and message.get_subject().strip() == "דוח ריכוז תוכניות תקופתי")


def match_report(registry, message):
    matches = []
    for vendor in registry.vendors.values():
        flow = matching_flow(vendor, message)
        if flow:
            matches.append(vendor_with_flow(vendor, flow))
    named = [vendor for vendor in matches if vendor.match.sender_names]
    choices = named or matches
    if len(choices) > 1:
        raise ReportError("Ambiguous broker")
    return choices[0] if choices else None


def recipient_for(message, vendor):
    if not vendor.recipient_pattern:
        raise ReportError("Missing vendor recipient pattern")
    text = BeautifulSoup(message.get_body(), "html.parser").get_text(" ", strip=True)
    names = re.findall(vendor.recipient_pattern, text)
    if len(names) != 1:
        raise ReportError("Missing or ambiguous greeting")
    name = _normalized_name(names[0])
    matches = [alias for alias, person in vendor.recipients.items()
               if any(_normalized_name(item) == name for item in person.greeting_names)]
    if len(matches) != 1:
        raise ReportError("Unknown or ambiguous recipient")
    return matches[0]


def folder(storage, parent, name, preview=False):
    if parent is None:
        return None
    matches = storage._list_files(
        f"trashed = false and '{_escape(parent)}' in parents and name = '{_escape(name)}' "
        "and mimeType = 'application/vnd.google-apps.folder'")
    if len(matches) > 1:
        raise ReportError("Ambiguous folder")
    if matches:
        return matches[0]["id"]
    if not preview:
        return storage._create_folder(name, parent)


def check_parent(drive, parent, forbidden):
    while parent:
        item = drive.files().get(fileId=parent, fields="id,parents,trashed,mimeType").execute()
        if item["id"] == forbidden or item.get("trashed") or item["mimeType"] != "application/vnd.google-apps.folder":
            raise ReportError("Invalid finance destination")
        parent = next(iter(item.get("parents", [])), None)


def candidates(client, settings):
    messages = client.gmail.users().messages()
    query = (f'from:no-reply@roeto.co.il subject:"דוח ריכוז תוכניות תקופתי" '
             f'newer_than:{settings.lookback_days}d -label:{settings.processed_label}')
    token = None
    while True:
        page = messages.list(userId="me", q=query, pageToken=token, maxResults=100).execute()
        for stub in page.get("messages", []):
            yield stub["id"]
        token = page.get("nextPageToken")
        if not token:
            break


class ReportError(ValueError):
    """Fixed diagnostics safe to display without portal content."""


def download_report(vendor, alias, message, cfg):
    if "app.roeto.co.il" not in vendor.allowed_hosts:
        engine = VendorEngine(cfg.model_copy(update={"vendors": cfg.vendors.model_copy(update={"require_https": True})}))
        return engine.run(vendor, message)[0]["data"]
    origin = "https://app.roeto.co.il"
    links = [a["href"] for a in BeautifulSoup(message.get_body(), "html.parser").select("a[href]")
             if a["href"].startswith(origin + "/report-download/")]
    if len(set(links)) != 1:
        raise ReportError("Missing or ambiguous report link")
    url = links[0]
    validate_url(url, vendor.allowed_hosts, require_https=True)
    maximum = cfg.drive.max_file_size_mb * 1024 * 1024
    with _ManualRedirectSession() as session:
        page = bounded_request(session, "GET", url, vendor.timeout, maximum)
        if page.startswith(b"%PDF-"):
            return page
        forms = BeautifulSoup(page, "html.parser").select("form")
        if len(forms) != 1 or not forms[0].select_one('input[type=password][name=password]'):
            raise ReportError("Report form unavailable or link expired")
        action = forms[0].get("action", "")
        if forms[0].get("method", "").lower() != "post" or not re.fullmatch(
                r"/api/getClientPublicReport/[a-fA-F0-9-]{36}", action):
            raise ReportError("Unexpected report form destination")
        endpoint = origin + action
        validate_url(endpoint, vendor.allowed_hosts, require_https=True)
        secret = vendor.recipients[alias].password_secret
        if not secret:
            raise ReportError("Missing recipient password_secret")
        password = get_secret(secret, Path(cfg.gmail.bws_config_file))
        data = bounded_request(session, "POST", endpoint, vendor.timeout, maximum, data={"password": password})
        if not data.startswith(b"%PDF-"):
            raise ReportError("Portal returned no PDF after password submission")
        return data


def archive(storage, root, vendor, alias, message, period, cfg):
    destination = root
    for part in (period[:4], vendor.name, alias):
        destination = folder(storage, destination, part)
    scope = hashlib.sha256(f"{root}/{vendor.id}/{alias}".encode()).hexdigest()
    files = storage._list_files(
        "trashed = false and appProperties has { key='financeScope' and value='" + scope + "' }")
    source = hashlib.sha256(message.id.encode()).hexdigest()
    if any((item.get("appProperties") or {}).get("financeSource") == source for item in files):
        return "duplicate"
    data = download_report(vendor, alias, message, cfg)
    pdf = PdfReader(io.BytesIO(data))
    secret = vendor.recipients[alias].password_secret
    if pdf.is_encrypted and secret:
        password = get_secret(secret, Path(cfg.gmail.bws_config_file))
        if not pdf.decrypt(password):
            raise ReportError("Invalid PDF password")
    if not pdf.is_encrypted or secret:
        if not len(pdf.pages):
            raise ReportError("Empty report")
    digest = hashlib.sha256(data).hexdigest()
    if any((item.get("appProperties") or {}).get("financeHash") == digest for item in files):
        return "duplicate"
    stem = f"{period} - {message.get_subject().strip()}"
    names = {item["name"] for item in storage._list_files(f"trashed = false and '{_escape(destination)}' in parents")}
    filename = stem + ".pdf"
    index = 1
    while filename in names:
        index += 1
        filename = f"{stem} ({index}).pdf"
    storage.save_file(destination, filename, data, "application/pdf",
                      {"financeSource": source, "financeHash": digest, "financeScope": scope,
                       "financePeriodSource": "gmail"})
    return "saved"


def validate_recipients(vendor):
    names = set()
    for alias, person in vendor.recipients.items():
        if not re.fullmatch(r"[\w -]+", alias) or not alias.strip():
            raise ReportError("Invalid recipient alias")
        for value in person.greeting_names:
            name = _normalized_name(value)
            if not name or name in names:
                raise ReportError("Invalid greeting mapping")
            names.add(name)


@dataclass
class FinanceResult:
    counts: dict[str, int] = field(default_factory=lambda: dict(saved=0, duplicate=0, preview=0, failed=0))
    errors: list[tuple[str, str, str]] = field(default_factory=list)

    def summary(self):
        return "Finance reports " + ", ".join(f"{k}={v}" for k, v in self.counts.items())


def collect(client, cfg, preview=False, limit=None):
    result = FinanceResult()
    try:
        _collect(client, cfg, preview, limit, result)
    except Exception as exc:
        result.errors.append(("Batch", "Setup or search", failure_reason(exc)))
        result.counts["failed"] += 1
    return result


def failure_reason(exc):
    if isinstance(exc, ReportError):
        return str(exc)
    if isinstance(exc, ConnectionCheckError):
        return "Check Bitwarden access and the configured secret name"
    return type(exc).__name__


def _collect(client, cfg, preview, limit, result):
    settings = cfg.finance_reports
    if settings.processed_label.casefold() == cfg.email.processed_label.casefold():
        raise ReportError("Choose a distinct finance label")
    registry = VendorRegistry(str(RECIPES))
    for vendor in registry.vendors.values():
        validate_recipients(vendor)
    if not any(vendor.recipients for vendor in registry.vendors.values()):
        raise ReportError("Configure recipients in the finance vendor recipe")
    storage = DriveStorage(client, cfg)
    target = settings.folder
    check_parent(client.drive, target.parent_id, cfg.drive.base_folder_id)
    root = folder(storage, target.parent_id, target.name, preview=True)
    if root:
        check_parent(client.drive, cfg.drive.base_folder_id, root)
    else:
        click.echo(f"Would create {target.name}" if preview else f"Creating {target.name}")
        if not preview:
            root = folder(storage, target.parent_id, target.name)
    processor = EmailProcessor(client, cfg.model_copy(update={
        "email": cfg.email.model_copy(update={"processed_label": settings.processed_label,
                                              "mark_as_processed": True})}))
    processor.strict_errors = True
    ids = list(candidates(client, settings))
    counts = result.counts
    messages = client.gmail.users().messages()
    for mid in ids[:limit]:
        stage = "Read Gmail message"
        try:
            message = EmailMessage(messages.get(userId="me", id=mid, format="full").execute())
            stage = "Match vendor and recipient"
            vendor = match_report(registry, message)
            if vendor is None or not vendor.recipients:
                continue
            alias = recipient_for(message, vendor)
            period = datetime.fromisoformat(message.get_received_date()).astimezone(
                ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m")
            if preview:
                click.echo(f"{target.name}/{period[:4]}/{vendor.name}/{alias}/{period} - {message.get_subject()}.pdf")
                counts["preview"] += 1
                continue
            stage = "Download and archive PDF"
            outcome = archive(storage, root, vendor, alias, message, period, cfg)
            counts[outcome] += 1
            stage = "Apply Gmail label"
            processor.mark_message_as_processed(mid)
        except Exception as exc:
            counts["failed"] += 1
            detail = failure_reason(exc)
            result.errors.append((mid, stage, detail))
            click.echo(f"Finance message {mid} requires review ({detail})", err=True)
