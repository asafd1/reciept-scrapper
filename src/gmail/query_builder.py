"""
Gmail search query builder — port of buildGmailQuery() / buildDateRangeQuery()
in EmailProcessor.gs and DateUtils.gs.
"""
import logging
from email.utils import parseaddr

from config.config_schema import AppConfig, EmailConfig
from src.utils.date_utils import build_date_range_query

logger = logging.getLogger(__name__)


def _sender_rule(rule: str) -> str:
    return rule.strip().casefold().removeprefix("@")


def _covers(rule: str, address_or_domain: str) -> bool:
    if "@" in rule:
        return rule == address_or_domain
    domain = address_or_domain.rsplit("@", 1)[-1]
    return domain == rule or domain.endswith("." + rule)


def sender_matches(sender: str, rules: list[str]) -> bool:
    address = parseaddr(sender)[1].casefold()
    return "@" in address and any(_covers(rule, address) for raw in rules if (rule := _sender_rule(raw)))


def approved_sender_rules(email: EmailConfig) -> list[tuple[str, list[str]]]:
    """Keep explicit subdomain exceptions and apply exclusions within each included domain."""
    excluded = {_sender_rule(rule) for rule in email.exclude_senders}
    rules = []
    for raw in email.include_senders:
        include = _sender_rule(raw)
        domain = include.rsplit("@", 1)[-1]
        if include and include not in excluded and domain not in excluded:
            blockers = sorted(rule for rule in excluded if rule and _covers(include, rule))
            rules.append((include, blockers))
    return rules


def sender_is_approved(sender: str, rules: list[tuple[str, list[str]]]) -> bool:
    address = parseaddr(sender)[1].casefold()
    return "@" in address and any(
        _covers(include, address) and not any(_covers(rule, address) for rule in blockers)
        for include, blockers in rules
    )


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

    if review:
        for sender in [*email.include_senders, *email.exclude_senders]:
            parts.append(f'-from:"{sender.lstrip("@")}"')
    else:
        branches = []
        for include, blockers in approved_sender_rules(email):
            branch = f'from:"{include}"'
            if blockers:
                exclusions = " ".join(f'-from:"{sender}"' for sender in blockers)
                branch = f"({branch} {exclusions})"
            branches.append(branch)
        parts.append("(" + " OR ".join(branches) + ")" if branches else 'from:"__no_approved_sender__"')

    # Date range
    if date_parts is None:
        date_parts = build_date_range_query(email.time_range)
    if date_parts:
        parts.extend(date_parts)
        logger.debug("Date range filters: %s", date_parts)

    # Exclude already-processed emails
    if email.mark_as_processed and email.processed_label:
        parts.append(f"-label:{email.processed_label}")

    # Vendor flows and discovery can resolve messages without attachments.
    if not (cfg.vendors.enabled or cfg.discovery.enabled):
        parts.append("has:attachment")

    query = " ".join(parts)
    logger.debug("Gmail query: %s", query)
    return query
