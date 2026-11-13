"""
Auto-detection extraction — tries a set of vendor-agnostic rules against every
email that has no standard attachment.

Each rule in cfg.auto_detection.rules is tested in order; the first match wins.

Rule flow
---------
1. Search the email body with url_pattern (regex) → capture group 1.
2. If url_is_base64: Base64-decode the captured string.
3. If api_endpoint is set (url-to-api flow):
     a. Extract UUID via uuid_pattern (required).
     b. Optionally extract subdomain via subdomain_pattern.
     c. Build API URL substituting {UUID} / {SUBDOMAIN}.
     d. GET request → PDF bytes.
   Else (direct-URL flow):
     Use the captured / decoded value as the PDF URL directly.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from typing import Optional

import requests as http

from config.config_schema import AppConfig, AutoDetectionRule
from src.gmail.processor import EmailMessage
from src.utils.filename import generate_filename_for_custom_extraction, extract_sender_name

logger = logging.getLogger(__name__)


def _try_rule(message: EmailMessage, body: str, rule: AutoDetectionRule) -> list[dict] | None:
    """
    Try a single auto-detection rule against *body*.

    Returns a list of attachment dicts on success, or None if the rule did not
    match (so the caller can try the next rule).  An empty list means the rule
    matched but extraction failed (caller should stop trying further rules).
    """
    match = re.search(rule.url_pattern, body, re.IGNORECASE)
    if not match:
        return None

    captured = match.group(1) if (match.lastindex and match.lastindex >= 1) else match.group(0)
    logger.debug("[auto:%s] Captured (first 80 chars): %s", rule.name, captured[:80])

    if rule.url_is_base64:
        decoded = _base64_decode(captured)
        if not decoded:
            logger.error("[auto:%s] Base64 decode failed", rule.name)
            return []
        logger.debug("[auto:%s] Decoded: %s", rule.name, decoded[:120])
        processed = decoded
    else:
        processed = captured

    if rule.api_endpoint:
        # --- url-to-api flow ---
        if not rule.uuid_pattern:
            logger.error("[auto:%s] api_endpoint set but uuid_pattern missing", rule.name)
            return []

        uuid = _extract_uuid(processed, rule.uuid_pattern)
        if not uuid:
            return []
        logger.info("[auto:%s] UUID: %s", rule.name, uuid)

        subdomain = ""
        if rule.subdomain_pattern:
            m = re.search(rule.subdomain_pattern, processed, re.IGNORECASE)
            if m:
                subdomain = m.group(1)
                logger.debug("[auto:%s] Subdomain: %s", rule.name, subdomain)
            else:
                logger.warning("[auto:%s] subdomain_pattern not found in: %s", rule.name, processed[:100])

        api_url = rule.api_endpoint.replace("{UUID}", uuid).replace("{SUBDOMAIN}", subdomain)
        headers = {
            k: v.replace("{UUID}", uuid).replace("{SUBDOMAIN}", subdomain)
            for k, v in rule.headers.items()
        }
        identifier = uuid
        pdf_bytes = _download_from_api(
            api_url, headers,
            rule.expected_content_type,
            rule.timeout, rule.max_retries, rule.retry_delay,
        )
    else:
        # --- direct-URL flow ---
        url = processed  # decoded or captured string IS the URL
        identifier = captured if (match.lastindex and match.lastindex >= 1) else ""
        logger.info("[auto:%s] Direct PDF URL: %s", rule.name, url)
        pdf_bytes = _download_from_api(
            url, {},
            rule.expected_content_type,
            rule.timeout, rule.max_retries, rule.retry_delay,
        )

    if not pdf_bytes:
        return []

    from email.utils import parsedate_to_datetime
    try:
        msg_date = parsedate_to_datetime(message.get_date_str())
    except Exception:
        from datetime import datetime
        msg_date = datetime.now()

    sender = message.get_from()
    # sender_domain = extract_sender_name(sender, use_domain=True)
    filename = generate_filename_for_custom_extraction(msg_date, sender, identifier)
    logger.info("[auto:%s] Extracted: %s (%d bytes)", rule.name, filename, len(pdf_bytes))

    return [
        {
            "name": filename,
            "content_type": rule.expected_content_type,
            "data": pdf_bytes,
            "size": len(pdf_bytes),
            "custom_extracted": True,
        }
    ]


def _base64_decode(encoded: str) -> Optional[str]:
    """Decode a (possibly unpadded) Base64 string to UTF-8."""
    padding = len(encoded) % 4
    if padding:
        encoded += "=" * (4 - padding)
    try:
        return base64.b64decode(encoded).decode("utf-8")
    except Exception as exc:
        logger.error("[custom] Base64 decode failed: %s", exc)
        return None


def _extract_uuid(text: str, pattern: str) -> Optional[str]:
    m = re.search(pattern, text, re.IGNORECASE)
    if not m:
        logger.error("[custom] UUID pattern '%s' not found in: %s", pattern, text[:100])
        return None
    return m.group(1)


def _extract_bytes_from_response(resp: http.Response, expected_ct: str) -> Optional[bytes]:
    """
    Extract raw bytes from an API response.

    Handles three formats:
    1. Raw bytes with correct Content-Type (e.g. application/pdf).
    2. JSON body with a 'pdf' (or any single-value) field containing a
       data-URL:  {"pdf": "data:application/pdf;base64,<b64>"}
    3. Raw bytes with missing/empty Content-Type — accepted as-is.
    """
    ct = resp.headers.get("Content-Type", "")

    # Case 1: content-type matches
    if expected_ct in ct:
        return resp.content

    # Case 2: JSON wrapper with base64 data-URL
    if "json" in ct or (ct == "" and resp.content[:1] == b"{"):
        try:
            payload = resp.json()
        except Exception:
            payload = None

        if isinstance(payload, dict):
            # Find the first string value that looks like a data-URL
            for key, val in payload.items():
                if isinstance(val, str) and val.startswith("data:"):
                    # data:<mime>;base64,<data>
                    try:
                        header, b64data = val.split(",", 1)
                        decoded = base64.b64decode(b64data)
                        logger.debug(
                            "[custom] Decoded %d bytes from JSON data-URL (key='%s')",
                            len(decoded), key,
                        )
                        return decoded
                    except Exception as exc:
                        logger.error("[custom] Failed to decode data-URL: %s", exc)
                        return None

    # Case 3: No Content-Type at all — accept raw bytes with a warning
    if ct == "":
        logger.warning(
            "[custom] Content-Type missing — accepting raw response of %d bytes",
            len(resp.content),
        )
        return resp.content

    logger.warning(
        "[custom] Unexpected content-type — expected '%s', got '%s'",
        expected_ct, ct,
    )
    return None


def _download_from_api(url: str, headers: dict, expected_ct: str, timeout: int, max_retries: int, retry_delay: int) -> Optional[bytes]:
    for attempt in range(1, max_retries + 1):
        try:
            logger.info("[custom] API request (attempt %d): %s", attempt, url)
            resp = http.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if resp.status_code == 200:
                result = _extract_bytes_from_response(resp, expected_ct)
                if result is not None:
                    return result
            else:
                logger.warning("[custom] HTTP %d from API", resp.status_code)
        except http.exceptions.RequestException as exc:
            logger.warning("[custom] Request failed (attempt %d): %s", attempt, exc)

        if attempt < max_retries:
            time.sleep(retry_delay)

    return None


def extract_from_email_body(message: EmailMessage, cfg: AppConfig) -> list[dict]:
    """
    Try every auto-detection rule in order against the email body.
    Returns a list in the same dict format as extract_attachments().
    Stops at the first rule that matches (even if extraction then fails).
    """
    if not cfg.auto_detection or not cfg.auto_detection.enabled:
        return []

    body = message.get_body()
    if not body:
        logger.debug("[auto] Empty email body")
        return []

    for rule in cfg.auto_detection.rules:
        logger.debug("[auto] Trying rule '%s'", rule.name)
        result = _try_rule(message, body, rule)
        if result is not None:
            if result:
                logger.info("[auto] Rule '%s' succeeded", rule.name)
            else:
                logger.info("[auto] Rule '%s' matched but extraction failed", rule.name)
            return result

    logger.debug("[auto] No rule matched for this email")
    return []
