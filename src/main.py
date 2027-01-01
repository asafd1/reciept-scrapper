"""
Receipt Scraper — main entry point.
Port of Main.gs: processReceipts() workflow.

Usage:
  python -m src.main process [--config PATH] [--dry-run] [--limit N] [--verbose]
  python -m src.main test-gmail [--config PATH]
  python -m src.main validate-config [--config PATH]
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
import sys
from email.utils import parseaddr
from contextlib import closing
from difflib import unified_diff
from pathlib import Path

import click

from config.loader import load_config, save_sender_decision
from config.config_schema import AppConfig
from src.gmail.client import GmailClient
from src.secrets.connection import ConnectionCheckError
from google.auth.exceptions import RefreshError
from src.gmail.processor import EmailProcessor, EmailMessage
from src.gmail.query_builder import approved_sender_rules, sender_is_approved, sender_matches
from src.extractors.attachment import extract_attachments
from src.storage.drive import DriveStorage
from src.errors.handler import ErrorHandler
from src.errors.diagnostics import safe_exception_detail
from src.receipts import prepare_receipt
from src.utils.date_utils import build_date_range_query
from src.vendors.registry import VendorRegistry, format_vendor_yaml, matching_flow
from src.vendors.schema import Match, Vendor
from src.vendors.service import DiscoveryDeclined, DiscoveryRequired, ReceiptResolver



# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@click.group()
def cli() -> None:
    """Receipt Scraper — download Gmail receipts to Google Drive."""
    # A redirected Windows console may use a legacy encoding that cannot print
    # Hebrew subjects or filenames. Keep processing even in that environment.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


@cli.command("finance")
@click.option("--config", "-c", default="config/config.yaml")
@click.option("--dry-run", is_flag=True)
@click.option("--limit", type=click.IntRange(min=1))
def finance(config, dry_run, limit):
    """Preview or archive configured finance reports."""
    from src.finance import collect
    cfg = load_config(config)
    if not dry_run and not cfg.finance_reports.enabled:
        raise click.ClickException("Enable finance_reports.enabled for live collection")
    client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                         cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
    try:
        client.authenticate()
        summary, failed = collect(client, cfg, dry_run, limit)
    except Exception as exc:
        raise click.ClickException(f"Finance setup failed ({type(exc).__name__}). Check recipients and Drive access.") from None
    click.echo(summary)
    if failed:
        raise click.exceptions.Exit(1)


@cli.command()
@click.option("--config", "-c", default="config/config.yaml", show_default=True,
              help="Path to config.yaml")
@click.option("--dry-run", is_flag=True,
              help="Show what would be processed without saving anything")
@click.option("--limit", type=int, default=None,
              help="Maximum matching messages to process")
@click.option("--verbose", "-v", is_flag=True,
              help="Set log level to DEBUG")
@click.option("--discovery/--no-discovery", default=True, show_default=True,
              help="Ask before learning or repairing a vendor; never auto-approve discovery")
@click.option("--unattended", is_flag=True, help="Run without discovery and send one summary.")
def process(config: str, dry_run: bool, limit: int | None, verbose: bool, discovery: bool, unattended: bool) -> None:
    """Process receipt emails and save PDFs to Google Drive."""
    if unattended:
        _process_unattended(config, dry_run, limit, verbose)
        return
    cfg = _load_and_log(config, verbose, quiet_console=True)
    from src.secrets.rotation import rotation_notice
    notice = rotation_notice()
    if notice:
        click.echo(notice)
        logging.getLogger(__name__).warning(notice)
    if limit is not None and limit < 1:
        raise click.BadParameter("must be positive", param_hint="--limit")
    if limit:
        cfg.email.max_threads_per_run = limit

    client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                         cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
    try:
        client.authenticate()
    except RefreshError:
        click.echo("Google authorization could not be refreshed. Run: python -m src.main authorize-google", err=True)
        sys.exit(1)
    except (FileNotFoundError, ConnectionCheckError) as exc:
        diagnostic = f"Error: {exc}"
        click.echo(diagnostic, err=True)
        logging.getLogger(__name__).error(diagnostic)
        if not dry_run and not ErrorHandler(cfg).send_notification(ConnectionCheckError(diagnostic)):
            logging.getLogger(__name__).error("Startup failure notification delivery failed or is not configured")
        sys.exit(1)

    storage = DriveStorage(client, cfg)
    if not dry_run and not storage.validate():
        click.echo("Error: Cannot access the configured Google Drive folder.", err=True)
        sys.exit(1)

    error_handler = ErrorHandler(cfg)
    processor = EmailProcessor(client, cfg)
    resolver = ReceiptResolver(cfg, _approve_discovery, allow_discovery=discovery, vendor_identity=_review_vendor_identity,
                               approve_host=_approve_discovery_host, review_amendment=_review_vendor_amendment,
                               on_recipe_saved=_show_saved_recipe)

    critical_error: Exception | None = None
    try:
        _run(processor, storage, error_handler, cfg, dry_run, resolver, config_path=config)
    except DiscoveryRequired as exc:
        click.echo(str(exc), err=True)
        sys.exit(2)
    except Exception as exc:
        critical_error = exc
        logging.getLogger(__name__).critical("Critical error", exc_info=True)
    finally:
        logging.getLogger(__name__).info(error_handler.summary())
        if not dry_run and (error_handler.failed > 0 or critical_error):
            error_handler.send_notification(critical_error)

    sys.exit(1 if critical_error or error_handler.failed else 0)


def _process_unattended(config, dry_run, limit, verbose):
    handler = None
    critical = None
    bill_sync_failed = False
    phase = "configuration"
    try:
        if limit is not None and limit < 1:
            raise ValueError("Invalid limit")
        # Load first so notification can be attempted for subsequent startup failures.
        cfg = load_config(config)
        handler = ErrorHandler(cfg)
        _setup_logging(cfg, verbose)
        from src.secrets.rotation import rotation_notice
        notice = rotation_notice()
        if notice:
            handler.warnings.append(notice)
            logging.getLogger(__name__).warning(notice)
        if limit is not None:
            cfg.email.max_threads_per_run = limit
        phase = "Google authentication"
        client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                             cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
        client.authenticate()
        phase = "Drive validation"
        storage = DriveStorage(client, cfg)
        if not dry_run and not storage.validate():
            raise RuntimeError("Drive validation failed")
        processor = EmailProcessor(client, cfg)
        processor.strict_errors = True
        resolver = ReceiptResolver(cfg, None, allow_discovery=False)
        phase = "message processing"
        _run(processor, storage, handler, cfg, dry_run, resolver, unattended=True)
        if cfg.finance_reports.enabled:
            from src.finance import collect
            try:
                summary, failures = collect(client, cfg, dry_run, limit)
                handler.warnings.append(summary)
                if failures:
                    critical = RuntimeError("Finance messages require review")
            except Exception as exc:
                handler.warnings.append(f"Finance collection failed ({type(exc).__name__})")
                critical = RuntimeError("Finance collection failed")
        bill_data_dir = os.environ.get("BILL_DATA_DIR") or os.environ.get("STATE_DIRECTORY")
        if bill_data_dir and not dry_run:
            phase = "bill import"
            bill_sync_failed = _check_recurring_bills(client.drive, cfg, Path(bill_data_dir), handler)
        if cfg.notifications.send_notifications:
            phase = "sender review"
            _collect_new_senders(processor, handler, cfg)
    except ConnectionCheckError as exc:
        diagnostic = str(exc)
        logging.getLogger(__name__).error("%s", diagnostic)
        click.echo(diagnostic, err=True)
        if handler is not None:
            handler.warnings.append(diagnostic)
        critical = RuntimeError(phase)
    except Exception as exc:
        critical = RuntimeError(phase)
        diagnostic = f"Unattended run stopped during {phase}: {safe_exception_detail(exc)}"
        logging.getLogger(__name__).error("%s", diagnostic)
        if handler is not None:
            handler.warnings.append(diagnostic)
    if handler is None:
        click.echo("Unable to load configuration; summary delivery unavailable.", err=True)
        raise click.exceptions.Exit(1)
    click.echo(handler.summary())
    delivered = handler.send_notification(critical, unattended=True)
    if not delivered:
        logging.getLogger(__name__).error("Unattended summary delivery failed or is not configured")
    if critical or handler.failed or bill_sync_failed or not delivered:
        raise click.exceptions.Exit(1)


def _check_recurring_bills(drive, cfg, data_dir, handler) -> bool:
    from datetime import date
    from src.bill_report import recurring_bill_warnings, sync_drive
    from src.bill_store import BillStore

    registry = VendorRegistry(cfg.vendors.directory)
    logger = logging.getLogger(__name__)
    limits = cfg.notifications.recurring_bill_days
    if limits is None:
        limits = {slug: vendor.recurring_bill_days for slug, vendor in registry.vendors.items()
                  if vendor.recurring_bill_days is not None}
    else:
        logger.warning("Move notifications.recurring_bill_days into the vendor YAML files, then remove the legacy map.")
    with closing(BillStore(data_dir / 'bills.sqlite3')) as store:
        store.update_vendor_names({slug: vendor.display_name or vendor.name
                                   for slug, vendor in registry.vendors.items()})
        imported, unchanged, failed = sync_drive(drive, cfg.drive.base_folder_id, store,
                                                 lookback_days=max(limits.values(), default=0))
        store.record_sync(failed)
        logger.info("Bill import: %s imported, %s unchanged, %s failed", imported, unchanged, failed)
        if failed:
            handler.bill_import_failures = failed
            handler.warnings.append(f"Warning: {failed} Drive bill PDF(s) failed to import. Check service logs.")
        handler.warnings.extend(recurring_bill_warnings(store.report_rows(), store.vendor_names(), limits, date.today()))
    return bool(failed)


@cli.command('bill-report')
@click.option('--config', '-c', default='config/config.yaml', show_default=True)
@click.option('--data-dir', type=click.Path(path_type=Path, file_okay=False),
              default='bill-data', show_default=True)
@click.option('--offline', is_flag=True, help='Render from the existing database without reading Drive.')
@click.option('--no-html', is_flag=True, help='Update SQLite without writing an offline report.')
@click.option('--all-years', is_flag=True, help='Import all years from Drive. The default is year to date.')
@click.option('--year', type=click.IntRange(1, 9999), metavar='YYYY', help='Import a single calendar year from Drive.')
@click.option('--backup', type=click.Path(path_type=Path, dir_okay=False),
              help='Write a consistent SQLite snapshot to a new file.')
def bill_report(config: str, data_dir: Path, offline: bool, no_html: bool, all_years: bool,
                year: int | None, backup: Path | None) -> None:
    """Update the bill database and optionally generate an offline HTML report."""
    if all_years and year is not None:
        raise click.UsageError('Use either --year or --all-years.')
    if offline and year is not None:
        raise click.UsageError('--year requires a Drive import.')
    from src.bill_report import sync_drive, write_report
    from src.bill_store import BillStore

    database = data_dir / 'bills.sqlite3'
    report = data_dir / 'report.html'
    if offline and not database.is_file():
        raise click.ClickException('Run a Drive import before generating an offline report.')
    if backup and (backup.exists() or backup.resolve() in {database.resolve(), report.resolve()}):
        raise click.ClickException('Choose a new path for the backup.')
    failed = 0
    try:
        cfg = load_config(config) if not offline or Path(config).is_file() else None
        registry = VendorRegistry(cfg.vendors.directory) if cfg else None
    except (OSError, ValueError) as exc:
        raise click.ClickException(f'Could not load bill report configuration ({type(exc).__name__}).') from None
    with closing(BillStore(database)) as store:
        if registry:
            store.update_vendor_names({slug: vendor.display_name or vendor.name
                                       for slug, vendor in registry.vendors.items()})
        if not offline:
            try:
                gmail = cfg.gmail
                client = GmailClient(gmail.credentials_secret, gmail.token_secret,
                                     gmail.bws_config_file, gmail.token_bws_config_file).authenticate()
                imported, unchanged, failed = sync_drive(client.drive, cfg.drive.base_folder_id, store,
                                                          all_years=all_years, year=year)
            except ConnectionCheckError as exc:
                raise click.ClickException(str(exc)) from None
            except Exception as exc:
                raise click.ClickException(f'Drive import stopped ({type(exc).__name__}).') from None
            store.record_sync(failed)
            scope = 'all years' if all_years else 'year to date'
            if year is not None:
                scope = f'{year:04d}'
            click.echo(f'Drive files ({scope}): {imported} imported, {unchanged} unchanged, {failed} failed.')
        if not no_html:
            write_report(report, store.report_rows(), failed, vendor_names=store.vendor_names())
            click.echo(f'Report: {report.resolve()}')
        if backup:
            store.backup(backup)
            click.echo(f'Backup: {backup.resolve()}')
    if failed:
        raise click.ClickException('Some Drive files failed. Rerun to retry those files.')


@cli.command("validate-config")
@click.option("--config", "-c", default="config/config.yaml", show_default=True)
def validate_config(config: str) -> None:
    """Validate the configuration file."""
    try:
        cfg = load_config(config)
        registry = VendorRegistry(cfg.vendors.directory)
        click.echo(f"Configuration valid: {config}")
        click.echo(f"  Drive folder   : {cfg.drive.base_folder_id}")
        click.echo(f"  Max threads    : {cfg.email.max_threads_per_run}")
        click.echo(f"  Labels         : {len(cfg.email.labels)} configured")
        click.echo(f"  Included labels: {len(cfg.email.include_labels)} configured")
        click.echo(f"  Included senders: {len(cfg.email.include_senders)} configured")
        click.echo(f"  Excluded senders: {len(cfg.email.exclude_senders)} configured")
        click.echo(f"  Keywords       : {len(cfg.email.subject_keywords)} configured")
        click.echo(f"  Vendor flows   : {len(registry.vendors)} in {cfg.vendors.directory}")
    except Exception as exc:
        click.echo(f"Invalid configuration: {exc}", err=True)
        sys.exit(1)


@cli.command("authorize-google")
@click.option("--config", "-c", default="config/config.yaml", show_default=True)
def authorize_google(config: str) -> None:
    """Renew Google consent using the client configuration stored in BWS."""
    cfg = _load_and_log(config, False)
    client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                         cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
    try:
        client.authenticate(reauthorize=True)
    except ConnectionCheckError as exc:
        raise click.ClickException(str(exc)) from None
    except Exception:
        raise click.ClickException("Google authorization failed; retry authorization.") from None
    click.echo("Google authorization saved and verified in BWS. Temporary local provisioning credential removed.")
    click.echo("Revoke the temporary provisioning token in Bitwarden. No inbox reads or Drive operations performed.")


@cli.command("test-gmail")
@click.option("--config", "-c", default="config/config.yaml", show_default=True)
@click.option("--verbose", "-v", is_flag=True)
def test_gmail(config: str, verbose: bool) -> None:
    """Test Gmail and Drive authentication."""
    cfg = _load_and_log(config, verbose)
    client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                         cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
    try:
        client.authenticate()
    except RefreshError:
        click.echo("Google authorization could not be refreshed. Run: python -m src.main authorize-google", err=True)
        sys.exit(1)
    except (FileNotFoundError, ConnectionCheckError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    # Quick Gmail check
    try:
        result = client.gmail.users().getProfile(userId="me").execute()
        click.echo(f"Gmail OK — authenticated as: {result.get('emailAddress')}")
    except Exception as exc:
        click.echo(f"Gmail error: {exc}", err=True)
        sys.exit(1)

    # Quick Drive check
    storage = DriveStorage(client, cfg)
    if storage.validate():
        click.echo(f"Drive OK — base folder accessible: {cfg.drive.base_folder_id}")
    else:
        click.echo("Drive error — cannot access base folder", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Core workflow
# ---------------------------------------------------------------------------

def _show_saved_recipe(path):
    click.echo(f"Saved vendor recipe: {path.name}")


def _sender_domain(sender):
    return parseaddr(sender)[1].strip().casefold().rpartition("@")[2]


def _approve_discovery(message, vendor, hosts) -> bool | None:
    if vendor:
        click.echo(f"Known vendor: {vendor.display_name or vendor.name} ({vendor.id})")
        if matching_flow(vendor, message) is None:
            click.echo("This email doesn't match the saved rules. Discovery will try to add a rule for this format.")
        else:
            click.echo("The saved download steps didn't retrieve a PDF. Discovery will try to fix them.")
        click.echo("You'll review the changes before saving.")
    else:
        domain = _sender_domain(message.get_from())
        click.echo(f"Found a new vendor on sender domain: {domain}" if domain else "Found a new vendor.")
    click.echo("Discovery will send this email body and browser observations to Codex using your ChatGPT login "
               "and use a browser to inspect receipt links.")
    click.echo("Approved network hosts: " + ", ".join(hosts))
    click.echo("The vendor recipe is saved only after a fresh attempt downloads a valid PDF.")
    if not sys.stdin.isatty():
        click.echo("Discovery requires an interactive terminal; run python -m src.main process interactively.")
        return None
    return click.confirm("Approve discovery for this message?", default=True)


def _review_vendor_amendment(_message, existing, proposed):
    if not sys.stdin.isatty():
        return False
    click.echo(f"Discovery downloaded a PDF for {existing.display_name or existing.name} ({existing.id}).")
    click.echo("Proposed recipe changes")
    before = format_vendor_yaml(existing, exclude_defaults=True)
    after = format_vendor_yaml(proposed, exclude_defaults=True)
    diff = unified_diff(before.splitlines(), after.splitlines(), fromfile="Current recipe", tofile="Proposed recipe", lineterm="")
    click.echo("\n".join(diff))
    click.echo("After approval, a fresh replay must download a valid PDF before the recipe is saved.")
    return click.confirm(f"Approve amendment to {existing.id}?", default=False)


def _review_vendor_identity(_message, identity, registry, existing=None):
    if not sys.stdin.isatty():
        raise DiscoveryRequired("Vendor approval requires an interactive terminal")
    click.echo(f"Discovered vendor: {identity.get('vendor_name')} (key: {identity.get('vendor_id')})")
    while True:
        values = {}
        for field, label in (("vendor_id", "Vendor key"), ("vendor_name", "Vendor display name")):
            while True:
                value = click.prompt(label, default=identity.get(field) or "").strip()
                try:
                    if not value:
                        raise ValueError("Value cannot be empty")
                    if field == "vendor_id":
                        Vendor(id=value, name="Vendor", match=Match(senders=["placeholder"]))
                        if value in registry.vendors and (not existing or value != existing.id):
                            raise ValueError("Vendor key already exists")
                    values[field] = value
                    break
                except ValueError as exc:
                    click.echo(f"Invalid value: {exc}", err=True)
        pattern = identity.get("subject_pattern")
        Match(senders=["placeholder"], subject_pattern=pattern)
        values["subject_pattern"] = pattern
        if click.confirm(f"Save vendor {values['vendor_id']} as {values['vendor_name']}?", default=True):
            return values
        if not click.confirm("Modify vendor details?", default=True):
            return None
        identity = values


def _approve_discovery_host(_message, host):
    if not sys.stdin.isatty():
        return False
    click.echo(f"Discovery found an additional host: {host}")
    click.echo("Loading it may share receipt URLs, referrer and browser metadata with this host. Approval applies to this recipe and its replay.")
    return click.confirm("Allow this additional host?", default=False)


@cli.command("learn-vendor")
@click.option("--config", "config_path", default="config/config.yaml", show_default=True)
@click.option("--message-id", required=True, help="Gmail message ID containing a receipt link")
@click.option("--vendor-id", default=None, help="Vendor key to repair; otherwise infer from the message")
@click.option("--verbose", "verbose", is_flag=True)
def learn_vendor(config_path, message_id, vendor_id, verbose):
    """Run discovery for one message without processing a Gmail batch."""
    cfg = _load_and_log(config_path, verbose)
    client = GmailClient(cfg.gmail.credentials_secret, cfg.gmail.token_secret,
                         cfg.gmail.bws_config_file, cfg.gmail.token_bws_config_file)
    try:
        client.authenticate()
    except (ConnectionCheckError, RefreshError) as exc:
        raise click.ClickException(str(exc)) from None
    raw = client.gmail.users().messages().get(userId="me", id=message_id, format="full").execute()
    message = EmailMessage(raw)
    registry = VendorRegistry(cfg.vendors.directory)
    matched = registry.match(message)
    vendor = registry.vendors.get(vendor_id) if vendor_id else matched
    if vendor_id and vendor is None:
        raise click.ClickException(f"Unknown vendor key: {vendor_id}")
    if matched and vendor_id and matched.id != vendor_id:
        raise click.ClickException(f"Message already matches {matched.id}; use that vendor key to repair it")
    resolver = ReceiptResolver(cfg, _approve_discovery, vendor_identity=_review_vendor_identity,
                               approve_host=_approve_discovery_host, review_amendment=_review_vendor_amendment)
    _show_message(message, 1)
    try:
        resolver.discover(message, vendor)
    except DiscoveryDeclined:
        try:
            _offer_sender_blacklist(message.get_from(), config_path, cfg)
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"Could not save the sender blacklist: {exc}") from None
        click.echo("Skipped: discovery declined")
        return
    except DiscoveryRequired as exc:
        raise click.ClickException(str(exc)) from None
    click.echo("Vendor discovery completed and replay verified.")


def _offer_sender_blacklist(sender, config_path, cfg):
    address = parseaddr(sender)[1].strip().casefold()
    if "@" not in address:
        return
    domain = address.rsplit("@", 1)[1]
    if domain and click.confirm(f"Add sender domain {domain} to the blacklist?", default=False):
        save_sender_decision(config_path, "exclude_senders", domain)
        if domain not in cfg.email.exclude_senders:
            cfg.email.exclude_senders.append(domain)
        click.echo(f"Added {domain} to the sender blacklist.")


def _collect_new_senders(processor, handler, cfg):
    if cfg.finance_reports.enabled:
        from src.finance import reserved
    for thread in processor.get_receipt_threads(review=True, metadata_only=True):
        for message in thread["messages"]:
            if cfg.finance_reports.enabled and reserved(message):
                continue
            handler.record_new_sender(message)


def _review_sender(sender, decisions, config_path, cfg):
    address = parseaddr(sender)[1].strip().casefold()
    if "@" not in address:
        return "skip"
    domain = address.rsplit("@", 1)[1]
    if domain not in decisions:
        click.echo(f"New sender domain: {domain} ({address})")
        choice = click.prompt("Include, exclude, or skip", type=click.Choice(["include", "exclude", "skip"], case_sensitive=False), default="skip").lower()
        if choice != "skip":
            key = "include_senders" if choice == "include" else "exclude_senders"
            save_sender_decision(config_path, key, domain)
            getattr(cfg.email, key).append(domain)
            decision = "Included" if choice == "include" else "Excluded"
            click.echo(f"{decision} sender domain: {domain}")
        decisions[domain] = choice
    return decisions[domain]


def _count_label(count, noun):
    return f"{count} {noun}{'s' if count != 1 else ''}"


def _interactive_threads(approved, candidates, discovery):
    approved_count = sum(len(thread["messages"]) for thread in approved)
    pending = [message for thread in candidates for message in thread["messages"]]
    domains = {_sender_domain(message.get_from()) for message in pending}
    domains.discard("")
    thread_ids = {thread["thread_id"] for thread in approved + candidates}
    click.echo(f"Found {_count_label(approved_count + len(pending), 'message')} in {_count_label(len(thread_ids), 'thread')}")
    click.echo("\n── 1 of 2 · Process receipts from approved senders ──")
    click.echo(_count_label(approved_count, "message"))
    if approved_count and discovery:
        click.echo("If a receipt needs discovery, you can create a vendor or fix an existing vendor's download steps.")
    yield from approved

    click.echo("\n── 2 of 2 · Review new senders for approval ──")
    click.echo(f"{_count_label(len(pending), 'message')} from {_count_label(len(domains), 'domain')}")
    if pending:
        click.echo("Include processes matching messages now and in future runs.")
        click.echo("Exclude ignores the domain. Skip leaves it for later review.")
    yield from candidates


def _run(
    processor: EmailProcessor,
    storage: DriveStorage,
    error_handler: ErrorHandler,
    cfg: AppConfig,
    dry_run: bool,
    resolver: ReceiptResolver | None = None,
    unattended: bool = False,
    config_path: str | None = None,
) -> None:
    logger = logging.getLogger(__name__)
    resolver = resolver or ReceiptResolver(cfg, _approve_discovery,
        vendor_identity=_review_vendor_identity, approve_host=_approve_discovery_host,
        review_amendment=_review_vendor_amendment, on_recipe_saved=_show_saved_recipe)
    if not unattended:
        click.echo("Starting email processing (dry-mode)" if dry_run else "Starting email processing")
    error_handler.date_parts = build_date_range_query(cfg.email.time_range)
    processor.date_parts = error_handler.date_parts
    approved = processor.get_receipt_threads()
    if not unattended and config_path and sys.stdin.isatty():
        candidates = processor.get_receipt_threads(review=True)
        discovery = not dry_run and cfg.vendors.enabled and cfg.discovery.enabled and resolver.allow_discovery
        threads = _interactive_threads(approved, candidates, discovery)
        total = len(approved) + len(candidates)
    else:
        threads = approved
        total = len(approved)
        if not unattended:
            count = sum(len(thread["messages"]) for thread in approved)
            click.echo(f"Found {total} threads / {count} messages")
        elif not approved:
            click.echo("No emails found matching the configured criteria.")
    logger.info("Processing %d thread(s)", total)

    message_number = 0
    sender_decisions = {}
    for idx, thread in enumerate(threads, 1):
        thread_id = thread["thread_id"]
        messages: list[EmailMessage] = thread["messages"]
        logger.info("--- Thread %d/%d (id=%s) ---", idx, total, thread_id)

        try:
            for message in messages:
                if cfg.finance_reports.enabled:
                    from src.finance import reserved
                    if reserved(message):
                        continue
                message_number += 1
                if not unattended or dry_run:
                    _show_message(message, message_number)
                subject = message.get_subject()
                sender = message.get_from()
                if sender_matches(sender, cfg.email.exclude_senders) and not sender_is_approved(sender, approved_sender_rules(cfg.email)):
                    if not unattended:
                        click.echo("Skipped: sender excluded")
                    continue
                if idx > len(approved):
                    choice = _review_sender(sender, sender_decisions, config_path, cfg)
                    if choice != "include":
                        click.echo("Skipped: sender excluded" if choice == "exclude" else "Skipped: sender not included")
                        continue
                error_handler.scanned += 1
                logger.info('Message: "%s" from %s', subject, sender)
                if dry_run and unattended:
                    click.echo("Matched Gmail search")
                message_saved = False
                message_complete = True
                result = "Skipped: no receipt found"

                try:
                    if cfg.vendors.enabled and resolver.registry:
                        registry = resolver.registry
                        if registry.match(message) is None:
                            for candidate in registry.identity_candidates(message):
                                error_handler.record_identity_alert(candidate.display_name or candidate.name,
                                                                    parseaddr(sender)[1], subject)
                    # 1. Try standard attachments first
                    attachments = extract_attachments(message, processor, cfg)
                    direct_attachment = bool(attachments)
                    if direct_attachment and not unattended:
                        for attachment in attachments:
                            name = " ".join((attachment.get("name") or "attachment").split())
                            is_pdf = attachment.get("content_type") == "application/pdf" or name.lower().endswith(".pdf")
                            kind = "PDF " if is_pdf else ""
                            click.echo(f"Found {kind}attachment: {name}")

                    # 2. Fall back to custom extraction
                    if not attachments:
                        logger.info("No attachments — attempting custom extraction")
                        attachments = resolver.resolve(message, dry_run=dry_run)

                    if not attachments:
                        message_complete = False
                        logger.info("Nothing extracted, skipping message")
                        error_handler.record_skipped("No attachments or custom extraction result")
                        continue

                    # Reload after discovery so learned metadata also applies to attachments.
                    vendor = VendorRegistry(cfg.vendors.directory).match(message) if cfg.vendors.enabled else None
                    explained_filing = False
                    for attachment_index, attachment in enumerate(attachments):
                        try:
                            receipt = prepare_receipt(attachment, message, cfg, vendor, attachment_index)
                            logger.info("Receipt: %s/%s/%s (date from %s)", receipt.date.year,
                                        receipt.vendor_name, receipt.filename, receipt.date_source)

                            if dry_run:
                                if unattended:
                                    click.echo(f"  [dry-run] Would save: {receipt.date.year}/{receipt.vendor_name}/{receipt.filename} "
                                               f"(date from {receipt.date_source}; collision suffix may be added)")
                                error_handler.record_success()
                                message_saved = True
                                if message_complete:
                                    result = "Would save"
                                continue

                            saved_file = storage.save_receipt(receipt)

                            if not saved_file:
                                logger.info("Skipping duplicate source or content: %s", receipt.filename)
                                error_handler.record_skipped("Duplicate file")
                                error_handler.duplicates += 1
                                message_saved = True
                                if message_complete:
                                    result = "Skipped: duplicate"
                                continue

                            filename, file_id = saved_file
                            error_handler.saved.append((sender, subject, message.get_received_date(),
                                                        receipt.vendor_name, filename, file_id))
                            error_handler.record_success()
                            message_saved = True
                            if message_complete:
                                result = "Saved"
                            if not unattended:
                                click.echo(f"Saved: {receipt.date.year}/{receipt.vendor_name}/{filename}")
                                if (direct_attachment and not vendor and not explained_filing
                                        and receipt.vendor_name == _sender_domain(sender)):
                                    click.echo("Used the sender domain for filing. No vendor recipe was needed.")
                                    explained_filing = True

                        except Exception as exc:
                            message_complete = False
                            result = f"Failed: {str(exc)[:120] or type(exc).__name__}"
                            error_handler.record_failure(
                                f"Saving attachment '{attachment.get('name')}'", exc
                            )
                            if error_handler.should_stop():
                                raise RuntimeError("Circuit breaker: too many consecutive errors")

                    if not unattended and message_saved and message_complete and not dry_run:
                        processor.mark_message_as_processed(message.id)

                except DiscoveryDeclined:
                    result = "Skipped: discovery declined"
                    error_handler.record_skipped("Discovery declined")
                    if not dry_run and config_path:
                        try:
                            _offer_sender_blacklist(sender, config_path, cfg)
                        except (OSError, ValueError) as exc:
                            result = "Failed: could not save the sender blacklist"
                            error_handler.record_failure("Saving sender blacklist", exc)
                    continue
                except DiscoveryRequired as exc:
                    if not unattended:
                        click.echo(str(exc), err=True)
                    message_complete = False
                    result = "Skipped: discovery required"
                    error_handler.unresolved.append((message.id, sender, subject, message.get_received_date()))
                    continue
                except Exception as exc:
                    message_complete = False
                    result = f"Failed: {str(exc)[:120] or type(exc).__name__}"
                    error_handler.record_failure(f'Message "{subject}"', exc)
                    if not cfg.error_handling.skip_failed_emails:
                        raise
                    if error_handler.should_stop():
                        raise RuntimeError("Circuit breaker: too many consecutive errors")

                finally:
                    if not unattended and result != "Saved":
                        click.echo(result)

                if unattended and message_saved and message_complete and not dry_run:
                    processor.mark_message_as_processed(message.id)


        except (RuntimeError, click.Abort):
            raise
        except Exception as exc:
            error_handler.record_failure(f"Thread {thread_id}", exc)
            if not cfg.error_handling.skip_failed_emails:
                raise
            if error_handler.should_stop():
                raise RuntimeError("Circuit breaker: too many consecutive errors")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _reverse_hebrew_for_display(text: str) -> str:
    """Reverse Hebrew runs for terminals that render text left to right."""
    return re.sub(r"[\u0590-\u05ff]+(?: +[\u0590-\u05ff]+)*", lambda match: match.group()[::-1], text)


def _show_message(message, number: int) -> None:
    click.echo(f"\n------ {number} -------")
    fields = (message.get_from(), message.get_subject(), message.get_date_str())
    line = " | ".join(" ".join(str(field).split()) for field in fields)
    click.echo(_reverse_hebrew_for_display(line))


def _load_and_log(config_path: str, verbose: bool, quiet_console: bool = False) -> AppConfig:
    try:
        cfg = load_config(config_path)
        if cfg.vendors.enabled:
            VendorRegistry(cfg.vendors.directory)
    except Exception as exc:
        click.echo(f"Failed to load config: {exc}", err=True)
        sys.exit(1)

    _setup_logging(cfg, verbose, quiet_console)
    return cfg


def _setup_logging(cfg: AppConfig, verbose: bool, quiet_console: bool = False) -> None:
    level_name = "DEBUG" if verbose else cfg.logging.level.upper()
    level = getattr(logging, level_name, logging.INFO)

    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handlers: list[logging.Handler] = []

    if cfg.logging.console and not quiet_console:
        handlers.append(logging.StreamHandler())

    if cfg.logging.file.enabled:
        log_path = cfg.logging.file.path
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_path,
                maxBytes=cfg.logging.file.max_bytes,
                backupCount=cfg.logging.file.backup_count,
                encoding="utf-8",
            )
        )

    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(level=level, format=fmt, handlers=handlers)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
