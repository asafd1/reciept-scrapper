"""
Gmail search query builder — port of buildGmailQuery() / buildDateRangeQuery()
in EmailProcessor.gs and DateUtils.gs.
"""
import logging

from config.config_schema import AppConfig
from src.utils.date_utils import build_date_range_query

logger = logging.getLogger(__name__)


def build_gmail_query(cfg: AppConfig, review: bool = False, date_parts: list[str] | None = None) -> str:
    """
    Construct the Gmail search query from configuration.

    General filters apply together, with OR within each list. Explicitly included
    labels are an alternative to the general filters. Approved searches require
    an included sender; review searches exclude both known sender lists. Date,
    processed-label, and attachment restrictions apply to the complete query.
    """
    email = cfg.email
    parts: list[str] = []
    general: list[str] = []

    # Labels — OR logic
    if email.labels:
        label_q = " OR ".join(f"label:{lbl}" for lbl in email.labels)
        general.append(f"({label_q})")

    # Senders — OR logic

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
    included = email.include_senders
    if review:
        for sender in [*included, *email.exclude_senders]:
            parts.append(f'-from:"{sender.lstrip("@")}"')
    elif included:
        parts.append("(" + " OR ".join('from:"' + sender.lstrip('@') + '"' for sender in included) + ")")
    else:
        # Callers avoid executing the approved search when the whitelist is empty.
        parts.append('from:"__no_approved_sender__"')

    # Date range
    if date_parts is None:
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
