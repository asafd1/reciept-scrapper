"""
Gmail search query builder — port of buildGmailQuery() / buildDateRangeQuery()
in EmailProcessor.gs and DateUtils.gs.
"""
import logging

from config.config_schema import AppConfig
from src.utils.date_utils import build_date_range_query

logger = logging.getLogger(__name__)


def build_gmail_query(cfg: AppConfig) -> str:
    """
    Construct the Gmail search query from configuration.

    General filters apply together, with OR within each list. Explicitly included
    labels are an alternative to the general filters. Sender exclusions are
    applied outside that OR so they restrict both branches. Date, processed-label,
    and attachment restrictions also apply to the complete query.
    """
    email = cfg.email
    parts: list[str] = []
    general: list[str] = []

    # Labels — OR logic
    if email.labels:
        label_q = " OR ".join(f"label:{lbl}" for lbl in email.labels)
        general.append(f"({label_q})")

    # Senders — OR logic
    if email.senders:
        sender_q = " OR ".join(f"from:{s}" for s in email.senders)
        general.append(f"({sender_q})")

    # Subject keywords — OR logic
    if email.subject_keywords:
        kw_q = " OR ".join(f'subject:"{kw}"' for kw in email.subject_keywords)
        general.append(f"({kw_q})")

    if email.include_labels and general:
        label_q = " OR ".join(f'label:"{lbl}"' for lbl in email.include_labels)
        parts.append(f"(({' '.join(general)}) OR ({label_q}))")
    elif general:
        parts.extend(general)

    # Global exclusions also filter messages admitted by include_labels.
    for sender in email.exclude_senders:
        parts.append(f'-from:"{sender}"')

    # Date range
    date_parts = build_date_range_query(email.time_range)
    if date_parts:
        parts.extend(date_parts)
        logger.debug("Date range filters: %s", date_parts)

    # Exclude already-processed emails
    if email.mark_as_processed and email.processed_label:
        parts.append(f"-label:{email.processed_label}")

    # Require attachment only when custom extraction is disabled
    if not (cfg.auto_detection.enabled or cfg.vendors.enabled or cfg.discovery.enabled):
        parts.append("has:attachment")

    query = " ".join(parts)
    logger.debug("Gmail query: %s", query)
    return query
