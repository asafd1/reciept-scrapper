"""
Filename generation — port of FileNamer.gs
"""
import re
import logging
from datetime import datetime

from config.config_schema import NamingConfig
from .string_utils import get_extension, truncate_with_extension

logger = logging.getLogger(__name__)


def extract_sender_name(email_address: str, use_domain: bool) -> str:
    """
    Extract sender identifier from a full email address.
    Handles 'Display Name <user@domain.com>' format.
    Returns domain (e.g. 'iec.co.il') when use_domain=True,
    otherwise the bare email address.
    """
    # Strip display name → extract email inside < >
    match = re.search(r"<(.+?)>", email_address)
    email = match.group(1) if match else email_address.strip()

    if use_domain:
        domain_match = re.search(r"@(.+)$", email)
        if domain_match:
            return domain_match.group(1)

    return email


def sanitize_filename_part(s: str, pattern: str) -> str:
    """Remove disallowed characters, collapse spaces/hyphens."""
    if not s:
        return "Unnamed"
    result = re.sub(pattern, "-", s)
    result = re.sub(r"\s+", "-", result)
    result = re.sub(r"-+", "-", result)
    result = result.strip("-")
    return result or "Unnamed"


def generate_filename(
    date: datetime,
    sender: str,
    subject: str,
    original_filename: str,
    cfg: NamingConfig,
) -> str:
    """
    Build a standardised filename from email metadata.
    Port of generateFileName() in FileNamer.gs.
    """
    try:
        template = cfg.template

        # Date placeholders
        filename = template.replace("{YYYY}", str(date.year))
        filename = filename.replace("{MM}", date.strftime("%m"))
        filename = filename.replace("{DD}", date.strftime("%d"))

        # Sender placeholder
        sender_name = extract_sender_name(sender, cfg.sender_domain)
        sender_clean = sanitize_filename_part(sender_name, cfg.sanitize_pattern)
        filename = filename.replace("{SENDER}", sender_clean)

        # Subject placeholder
        subject_clean = sanitize_filename_part(subject or "NoSubject", cfg.sanitize_pattern)
        filename = filename.replace("{SUBJECT}", subject_clean)

        # Use the real extension from the attachment
        original_ext = get_extension(original_filename)
        template_ext = get_extension(filename)
        if template_ext:
            filename = filename[: -len(template_ext)]

        # Final sanitization of the whole base name
        filename = sanitize_filename_part(filename, cfg.sanitize_pattern)
        filename = filename + original_ext

        # Enforce max length
        if len(filename) > cfg.max_length:
            filename = truncate_with_extension(filename, cfg.max_length, original_ext)

        return filename

    except Exception:
        logger.exception("Error generating filename, falling back to original")
        return original_filename


def generate_filename_for_custom_extraction(
    date: datetime,
    rule_name: str,
    identifier: str,
) -> str:
    """
    Build filename for custom-extracted files.
    Port of generateFilenameForCustomExtraction() in AttachmentHandler.gs.
    """
    try:
        sanitized_name = re.sub(r"[^a-zA-Z0-9-]", "-", rule_name).lower()
        sanitized_name = re.sub(r"-+", "-", sanitized_name).strip("-")
        return f"{date.year}-{date.strftime('%m')}-{date.strftime('%d')}-{sanitized_name}-{identifier}.pdf"
    except Exception:
        logger.exception("Error generating custom extraction filename")
        return f"custom-extraction-{int(datetime.now().timestamp())}.pdf"
