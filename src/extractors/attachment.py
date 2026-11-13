"""
Standard attachment extractor — port of extractAttachments() / validateAttachment()
in AttachmentHandler.gs.
"""
from __future__ import annotations

import logging

from config.config_schema import AppConfig
from src.gmail.processor import EmailMessage, EmailProcessor

logger = logging.getLogger(__name__)

_GENERIC_MIME_TYPES = {
    "application/octet-stream",
    "application/binary",
    "application/unknown",
    "text/plain",
}

_ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}


def _is_generic_content_type(content_type: str) -> bool:
    ct = content_type.lower()
    return any(g in ct for g in _GENERIC_MIME_TYPES)


def _extension_from_filename(filename: str) -> str:
    idx = filename.rfind(".")
    return filename[idx:].lower() if idx != -1 else ""


def _validate_attachment(filename: str, content_type: str, size: int, allowed_types: list[str], max_mb: int) -> bool:
    ct = content_type.lower()
    allowed = any(t.lower() in ct or ct == t.lower() for t in allowed_types)

    if not allowed and _is_generic_content_type(ct):
        ext = _extension_from_filename(filename)
        allowed = ext in _ALLOWED_EXTENSIONS
        if allowed:
            logger.debug("Accepted by extension: %s (%s)", filename, ext)

    if not allowed:
        logger.debug("Skipping invalid type: %s (%s)", filename, content_type)
        return False

    max_bytes = max_mb * 1024 * 1024
    if size > max_bytes:
        logger.debug("Skipping oversized file: %s (%d bytes)", filename, size)
        return False

    return True


def extract_attachments(
    message: EmailMessage,
    processor: EmailProcessor,
    cfg: AppConfig,
) -> list[dict]:
    """
    Download and validate PDF attachments from a Gmail message.
    Returns a list of dicts: {name, content_type, data (bytes), size}.
    """
    raw_parts = message.get_attachments()
    if not raw_parts:
        logger.debug("[attachment] No attachments in message")
        return []

    logger.debug("[attachment] %d attachment part(s) found", len(raw_parts))
    results = []

    for part in raw_parts:
        filename = part.get("filename", "attachment")
        content_type = part.get("mimeType", "application/octet-stream")
        size = part.get("body", {}).get("size", 0)
        attachment_id = part["body"]["attachmentId"]

        if not _validate_attachment(
            filename,
            content_type,
            size,
            cfg.drive.allowed_file_types,
            cfg.drive.max_file_size_mb,
        ):
            continue

        try:
            data = processor.fetch_attachment_data(message.id, attachment_id)
            logger.info("[attachment] Downloaded: %s (%d bytes)", filename, len(data))
            results.append(
                {
                    "name": filename,
                    "content_type": content_type,
                    "data": data,
                    "size": len(data),
                    "custom_extracted": False,
                    "source_id": attachment_id,
                }
            )
        except Exception:
            logger.exception("[attachment] Failed to download attachment: %s", filename)

    return results
