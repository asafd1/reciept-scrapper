"""Normalize all extractors into one vendor/date/naming and duplicate identity."""
from __future__ import annotations

import hashlib
import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import PurePath

from config.config_schema import AppConfig
from src.bill_parsing import parse_pdf

logger = logging.getLogger(__name__)


def safe_component(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    value = re.sub(r'[\x00-\x1f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]', "-", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return value or "Unknown"


def pdf_text(data: bytes) -> str:
    """Read text, never PDF creation metadata (which may be the download date)."""
    if not data.lstrip().startswith(b"%PDF-"):
        return ""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=False)
        text = []
        for page in reader.pages[:5]:
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > 10 * 1024 * 1024:
                continue
            text.append((page.extract_text() or "")[:40000])
        return "\n".join(text)
    except Exception:
        logger.debug("PDF text unavailable; using extractor metadata or email date")
        return ""


def _date(value, formats=()) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    for fmt in (*formats, "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            pass
    return None


def _capture(pattern: str | None, text: str) -> str | None:
    match = re.search(pattern, text, re.I) if pattern else None
    return match.group(1).strip() if match else None


def document_metadata(raw: dict, message, vendor=None) -> dict:
    text = pdf_text(raw["data"])
    rules = vendor.metadata if vendor else None
    source = message.get_body() if rules and rules.source == "body" else text
    issue_date = _date(raw.get("issue_date"))
    number = raw.get("document_number")
    if rules:
        issue_date = issue_date or _date(_capture(rules.issue_date_pattern, source), [rules.issue_date_format])
        number = number or _capture(rules.document_number_pattern, source)
    # Only explicitly labelled issue dates, never a due date or billing period.
    date_pattern = r"(?:issue\s+date|invoice\s+date|receipt\s+date|document\s+date|תאריך\s+(?:הפקה|הנפקה|חשבונית|קבלה))\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4})"
    issue_date = issue_date or _date(_capture(date_pattern, text))
    number = number or _capture(r"(?:invoice|receipt|document)\s*(?:number|no\.?|#)\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9/-]*)", text)
    return {"issue_date": issue_date, "document_number": str(number) if number else None,
            "document_type": raw.get("document_type") or (vendor.document_type if vendor else None)}


@dataclass(frozen=True)
class Receipt:
    vendor_id: str
    vendor_name: str
    date: date
    date_source: str
    document_number: str | None
    document_type: str | None
    filename: str
    data: bytes
    content_type: str
    sha256: str
    source_key: str
    max_name_length: int
    service: str | None = None
    previous_vendor_id: str | None = None

    @property
    def vendor_key(self) -> str:
        return hashlib.sha256(self.vendor_id.encode()).hexdigest()

    def properties(self, root_id: str) -> dict[str, str]:
        values = {"receiptRoot": root_id, "receiptVendor": self.vendor_key,
                  "receiptSha256": self.sha256, "receiptSource": self.source_key,
                  "receiptDate": self.date.isoformat(), "receiptDateSource": self.date_source}
        if self.document_type:
            values["receiptType"] = self.document_type
        if self.service:
            values["receiptService"] = self.service
        return values

    def collision_name(self, discriminator: str) -> str:
        suffix = PurePath(self.filename).suffix
        stem = self.filename[:-len(suffix)] if suffix else self.filename
        clean = safe_component(discriminator)
        limit = min(60, self.max_name_length - len(suffix) - 16)
        if len(clean) > limit:
            clean = clean[:limit - 17] + "_" + clean[-16:]
        tail = "_" + clean + suffix
        return stem[:self.max_name_length - len(tail)] + tail


def prepare_receipt(raw: dict, message, cfg: AppConfig, vendor=None, index=0) -> Receipt:
    sender_name, sender = parseaddr(message.get_from())
    sender = sender.lower()
    domain = sender.rsplit("@", 1)[-1] or "unknown"
    vendor_id = str(raw.get("vendor_id") or (vendor.vendor_key or vendor.id if vendor else domain))
    vendor_name = str(raw.get("vendor_name") or (vendor.display_name or vendor.name if vendor else domain))
    # Dynamic platform names are resolved by VendorEngine after extracting variables.
    if re.search(r"\{\w+\}", vendor_name):
        vendor_name = domain
    previous_vendor_id = None
    if (domain == "cardcom.co.il" or domain.endswith(".cardcom.co.il")) and _is_cardcom_name(vendor_name, domain):
        try:
            issuer = safe_component(str(make_header(decode_header(sender_name))))[:120]
        except (HeaderParseError, LookupError, UnicodeError):
            issuer = "Unknown"
        if issuer != "Unknown" and not _is_cardcom_name(issuer, domain):
            previous_vendor_id = vendor_id
            vendor_id = f"cardcom:{unicodedata.normalize('NFKC', issuer).casefold()}"
            vendor_name = issuer
    vendor_name = safe_component(vendor_name)[:120]
    metadata = document_metadata(raw, message, vendor)
    service = None
    bill_vendor = "cellcom" if domain in {"cellcominv.co.il", "cellcom.co.il"} else vendor_id
    if bill_vendor in {"cellcom", "mei-avivim", "arnona-tel-aviv"} and raw["data"].lstrip().startswith(b"%PDF-"):
        parsed = parse_pdf(bill_vendor, raw["data"])
        service = parsed.service
        metadata["issue_date"] = metadata["issue_date"] or parsed.issue_date
        metadata["document_number"] = metadata["document_number"] or parsed.reference
        metadata["document_type"] = metadata["document_type"] or "bill"
    doc_date = metadata["issue_date"]
    date_source = "document" if doc_date else "email"
    if not doc_date:
        try:
            doc_date = parsedate_to_datetime(message.get_date_str()).date()
        except (TypeError, ValueError):
            raise ValueError("Neither document issue date nor email date is available") from None
    extension = PurePath(raw.get("name", "receipt.pdf")).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension):
        extension = ".pdf"
    bill_name = f"{vendor_name} - {service}" if service else vendor_name
    replacements = {"VENDOR": bill_name, "SENDER": bill_name, "YYYY": f"{doc_date.year:04}",
                    "MM": f"{doc_date.month:02}", "DD": f"{doc_date.day:02}", "SUBJECT": message.get_subject()}
    template = cfg.naming.template
    for key, value in replacements.items():
        template = template.replace("{" + key + "}", value)
    if PurePath(template).suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".tiff"}:
        template = template[:-len(PurePath(template).suffix)]
    if service and "{VENDOR}" not in cfg.naming.template and "{SENDER}" not in cfg.naming.template:
        template = f"{service} - {template}"
    filename = safe_component(template)[:cfg.naming.max_length - len(extension)] + extension
    source_id = str(raw.get("source_id") or f"body:{index}")
    return Receipt(
        vendor_id=vendor_id, vendor_name=vendor_name, date=doc_date, date_source=date_source,
        document_number=metadata["document_number"], document_type=metadata["document_type"],
        filename=filename, data=raw["data"], content_type=raw["content_type"],
        sha256=hashlib.sha256(raw["data"]).hexdigest(),
        source_key=hashlib.sha256(f"{message.id}:{source_id}".encode()).hexdigest(),
        max_name_length=cfg.naming.max_length, service=service, previous_vendor_id=previous_vendor_id,
    )


def _is_cardcom_name(name: str, domain: str) -> bool:
    return re.sub(r"[\s.-]", "", name.casefold()) in {
        "cardcom", "cardom", "קארדקום", "קרדקום", "cardcomcoil", domain.replace(".", ""),
    }
