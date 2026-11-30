"""Bounded AI exploration: propose one DSL step, observe, replay, promote."""
from __future__ import annotations

import base64
import html
import logging
import re
from email.utils import parseaddr
from urllib.parse import parse_qs, unquote, urlsplit

from .codex_planner import CodexPlanner
from .engine import FlowSession, VendorEngine
from .registry import matching_flow, sender_display_name, vendor_with_flow
from .schema import Match, Step, Vendor, VendorFlow
from .network import UnapprovedHost, check_url

logger = logging.getLogger(__name__)


def _failure_category(error: Exception) -> str:
    """Classify failures without logging URLs, selectors, page content, or secrets."""
    detail = str(error).lower()
    for needle, category in (
        ("outside approved vendor scope", "host outside approved scope"),
        ("non-public network", "non-public host blocked"),
        ("pattern did not match", "extraction pattern did not match"),
        ("not a pdf", "download was not a PDF or exceeded size limit"),
        ("timeout", "operation timed out"),
        ("timed out", "operation timed out"),
        ("unknown flow variable", "unknown flow variable"),
        ("must use an extracted variable", "network URL was not extracted from email"),
    ):
        if needle in detail:
            return category
    return f"{type(error).__name__} (details withheld)"


def _stop_category(reason: str) -> str:
    text = reason.lower()
    reasons = []
    if any(word in text for word in ("authentication", "log in", "login", "personal account", "sign in", "captcha", "mfa")):
        reasons.append("authentication or verification may be required")
    if "outside" in text and ("host" in text or "scope" in text):
        reasons.append("host may be outside approved scope")
    if any(word in text for word in ("render", "initializ", "loading", "script", "blocked resource")):
        reasons.append("page rendering or resource loading failed")
    if any(word in text for word in ("no pdf", "no receipt", "no download", "no safe", "no usable", "no ... download", "download control", "pdf url")):
        reasons.append("no usable download control or PDF link observed")
    return "; ".join(reasons) if reasons else "planner could not find a safe flow (details withheld)"


def discovery_hosts(message, existing: Vendor | None = None) -> list[str]:
    """Show the approval scope before contacting any vendor or AI service."""
    hosts = set(existing.allowed_hosts if existing else [])
    sender = parseaddr(message.get_from())[1]
    if "@" in sender:
        hosts.add(sender.rsplit("@", 1)[1].lower())
    urls = re.findall(r'https?://[^\s<>"\']+', html.unescape(message.get_body()))
    for url in list(urls):
        # Recognize encoded redirect destinations without opening tracking links.
        for values in parse_qs(urlsplit(url).query).values():
            for value in values:
                decoded = unquote(value)
                if decoded.startswith(("https://", "http://")):
                    urls.append(decoded)
                try:
                    # Query parsing treats '+' as a space, but it is also a
                    # valid character in standard base64 tracking links.
                    encoded = value.replace(" ", "+")
                    decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
                    # Encoded tracking payloads may wrap the destination URL
                    # in other text rather than starting with the URL itself.
                    urls.extend(re.findall(r'https?://[^\s<>"\']+', decoded))
                except (ValueError, UnicodeError):
                    pass
    for url in urls:
        if host := urlsplit(url).hostname:
            hosts.add(host.lower())
    return sorted(hosts)


class VendorLearner:
    def __init__(self, cfg, registry, planner=None, engine=None):
        self.cfg, self.registry = cfg, registry
        self.planner = planner
        self.engine = engine or VendorEngine(cfg)

    def learn(self, message, existing=None, allowed_hosts=None, vendor_id=None, vendor_name=None,
              subject_pattern=None, review=None, approve_host=None, review_amendment=None):
        sender = parseaddr(message.get_from())[1].lower()
        if not sender or "@" not in sender:
            raise ValueError("Cannot learn a vendor without a valid sender address")
        hosts = list(allowed_hosts) if allowed_hosts is not None else discovery_hosts(message, existing)
        if existing:
            existing = self.registry.vendors.get(existing.id, existing)
        original_flow = matching_flow(existing, message) if existing else None
        active_vendor = vendor_with_flow(existing, original_flow or existing) if existing else None
        if not existing and not review and (not vendor_id or not vendor_name):
            raise ValueError("New vendor discovery requires a vendor ID and display name")
        identifier = existing.id if existing else vendor_id
        if not existing and identifier in self.registry.vendors:
            raise ValueError(f"Vendor id already exists: {identifier}; use an explicit vendor id")
        if not existing and vendor_id and vendor_name:
            Match(senders=[sender], subject_pattern=subject_pattern)
            Vendor(id=identifier, name=vendor_name, match=Match(senders=[sender], subject_pattern=subject_pattern))
        logger.info("Discovery started: vendor=%s message=%s approved_hosts=%s max_steps=%d",
                    identifier, message.id, ",".join(hosts), self.cfg.discovery.max_steps)
        planner = self.planner or CodexPlanner(self.cfg)
        steps, history = [], []
        maximum = self.cfg.drive.max_file_size_mb * 1024 * 1024
        candidate = None
        recovered = False
        denied_hosts = set()
        with FlowSession(message, hosts, self.cfg.discovery.timeout, maximum, self.cfg.discovery.headless,
                         require_https=self.cfg.vendors.require_https) as session:
            for attempt in range(1, self.cfg.discovery.max_steps + 1):
                context = {
                    "task": "Find and download this email's receipt, creating a reusable vendor recipe",
                    "email": {"sender": sender, "subject": message.get_subject(), "body": session.values["body"][:24000]},
                    "approved_hosts": hosts, "require_https": self.cfg.vendors.require_https,
                    "step_schema": Step.model_json_schema(),
                    "existing_vendor": active_vendor.model_dump(exclude_none=True) if active_vendor else None,
                    "successful_steps": [s.model_dump(exclude_none=True) for s in steps],
                    "history": history, "observation": session.observe(),
                }
                try:
                    proposal = planner.next_step(context)
                except Exception as exc:
                    logger.warning("Discovery planner failed: vendor=%s attempt=%d reason=%s",
                                   identifier, attempt, _failure_category(exc))
                    raise
                if "stop" in proposal:
                    # One read-only refresh gives the planner diagnostics before a final stop.
                    # It never interacts with authentication or verification controls.
                    if session.page and not recovered and attempt < self.cfg.discovery.max_steps:
                        recovered = True
                        session.settle()
                        history.append({"recovery": "Page diagnostics refreshed. Inspect rendering errors, blocked resources and observed scripts before stopping. If authentication or a challenge is actually present, stop again."})
                        continue
                    reason = _stop_category(proposal["stop"])
                    logger.warning("Discovery stopped: vendor=%s attempt=%d reason=%s", identifier, attempt, reason)
                    raise ValueError(f"Discovery stopped: {reason}")
                diagnostic = next((key for key in ("observe", "inspect_script", "approve_host") if key in proposal), None)
                if diagnostic:
                    logger.info("Discovery investigation: vendor=%s attempt=%d action=%s", identifier, attempt, diagnostic)
                    try:
                        payload = proposal[diagnostic]
                        if diagnostic == "observe":
                            session.settle()
                        elif diagnostic == "inspect_script":
                            session.inspect_script(payload["url"], payload.get("query", ""))
                        else:
                            host = payload["host"].lower()
                            observed = session.observe()["observed_hosts"]
                            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host) or host not in observed:
                                raise ValueError("Only exact observed hosts may be proposed")
                            check_url("https://" + host, [host])
                            if host in hosts:
                                raise ValueError("Host is already approved")
                            if host in denied_hosts or not approve_host or not approve_host(message, host):
                                denied_hosts.add(host)
                                raise ValueError("Host approval declined or unavailable; choose a flow within the approved scope")
                            hosts.append(host)
                            logger.info("Discovery host approved: host=%s", host)
                        history.append({"investigation": diagnostic, "result": "ok"})
                    except Exception as exc:
                        history.append({"investigation": diagnostic, "error": str(exc)[:1000]})
                        logger.warning("Discovery investigation failed: action=%s reason=%s", diagnostic, _failure_category(exc))
                    continue
                action = "invalid"
                try:
                    step = Step.model_validate(proposal["step"])
                    action = step.action
                    logger.info("Discovery step: vendor=%s attempt=%d action=%s", identifier, attempt, action)
                    if step.action in {"request", "navigate"} and not re.search(r"\{[A-Za-z_]\w*\}", step.value):
                        raise ValueError("Network steps must use an extracted variable, not a fixed receipt URL")
                    approvals = 0
                    while True:
                        try:
                            result = session.execute(step)
                            break
                        except UnapprovedHost as exc:
                            if step.action != "request":
                                raise
                            if approvals >= 6:
                                raise ValueError("Too many host approvals for one request") from exc
                            host = exc.host
                            # Validate public reachability before offering an exact-host approval.
                            check_url("https://" + host, [host])
                            if host in denied_hosts or not approve_host or not approve_host(message, host):
                                denied_hosts.add(host)
                                raise ValueError("Host approval declined or unavailable") from exc
                            hosts.append(host)
                            approvals += 1
                            logger.info("Discovery host approved: host=%s", host)
                    steps.append(step)
                    history.append({"action": step.action, "result": "PDF downloaded" if result else "ok"})
                    page_host = urlsplit(session.page.url).hostname if session.page else None
                    logger.info("Discovery step succeeded: vendor=%s attempt=%d action=%s page_host=%s pdf=%s",
                                identifier, attempt, action, page_host or "none", bool(result))
                except Exception as exc:
                    # Keep diagnostics in the bounded AI context, not persisted logs/configs.
                    history.append({"error": str(exc)[:1000]})
                    logger.warning("Discovery step failed: vendor=%s attempt=%d action=%s reason=%s",
                                   identifier, attempt, action, _failure_category(exc))
                    continue
                if result:
                    if not any(s.action == "extract" and s.source == "body" for s in steps):
                        raise ValueError("Learned recipe must extract its input from the email body")
                    if existing:
                        rule = original_flow.match if original_flow is not None else self._amendment_match(
                            planner, context, message, sender)
                        flow = VendorFlow(match=rule, allowed_hosts=hosts, steps=steps,
                                          timeout=original_flow.timeout if original_flow else self.cfg.discovery.timeout)
                        if original_flow is existing:
                            candidate = vendor_with_flow(existing, flow)
                        else:
                            variants = [flow if variant is original_flow else variant for variant in existing.variants]
                            if original_flow is None:
                                variants.append(flow)
                            candidate = existing.model_copy(update={"variants": variants})
                    else:
                        candidate = Vendor(
                            id=identifier or "pending-discovery", name=vendor_name or "Pending discovery",
                            display_name=vendor_name, match=Match(senders=[sender], subject_pattern=subject_pattern),
                            allowed_hosts=hosts, steps=steps, timeout=self.cfg.discovery.timeout)
                    if review and not (existing and review_amendment):
                        identity_context = dict(context, task="identify_vendor", observation=session.observe(),
                                                taken_vendor_ids=list(self.registry.vendors))
                        if existing:
                            identity = {"vendor_id": existing.id, "vendor_name": existing.display_name or existing.name,
                                        "subject_pattern": existing.match.subject_pattern}
                        else:
                            identity = planner.next_step(identity_context).get("identity")
                            if not isinstance(identity, dict):
                                raise ValueError("AI did not identify the receipt issuer")
                        approved = review(message, identity, self.registry, existing)
                        if not approved:
                            raise ValueError("Vendor approval declined; no config changed")
                        if not existing:
                            candidate.id = approved["vendor_id"]
                            candidate.name = candidate.display_name = approved["vendor_name"]
                            candidate.match.subject_pattern = approved.get("subject_pattern")
                            candidate = Vendor.model_validate(candidate.model_dump())
                            identifier = candidate.id
                    break
        if candidate is None:
            logger.warning("Discovery failed: vendor=%s reason=step budget exhausted", identifier)
            raise ValueError("Discovery exhausted its step budget; vendor config was not changed")
        replay_flow = matching_flow(candidate, message)
        if replay_flow is None:
            raise ValueError("Proposed rule does not match this message; no config changed")
        if existing and review_amendment and candidate != existing:
            if not review_amendment(message, existing, candidate):
                raise ValueError("Vendor amendment declined; no config changed")
        # A separate session proves that the saved recipe needs no discovery state.
        logger.info("Discovery replay started: vendor=%s steps=%d", identifier, len(steps))
        try:
            attachments = self.engine.run(vendor_with_flow(candidate, replay_flow), message)
        except Exception as exc:
            logger.warning("Discovery replay failed: vendor=%s reason=%s", identifier, _failure_category(exc))
            raise
        if not attachments:
            raise ValueError("Replay failed; vendor config was not changed")
        if existing and review_amendment and candidate == existing:
            return candidate, attachments, None
        path = self.registry.save(candidate, previous_id=existing.id if existing else None)
        logger.info("Discovery completed: vendor=%s verified_config=%s", identifier, path.name)
        return candidate, attachments, path

    @staticmethod
    def _amendment_match(planner, context, message, sender):
        proposal = planner.next_step(dict(context, task="amend_match")).get("match")
        pattern = proposal.get("subject_pattern") if isinstance(proposal, dict) else None
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("Discovery did not propose a subject rule for the new message format")
        name = sender_display_name(message)
        return Match(senders=[sender], sender_names=[name] if name else [], subject_pattern=pattern)
