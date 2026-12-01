"""Import recurring bills from Drive and render a self-contained HTML dashboard."""
from base64 import b64encode
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from html import escape
import os
from pathlib import Path
import tempfile
from urllib.parse import quote

from googleapiclient.errors import HttpError

from src.bill_parsing import PERIOD_VENDORS, PROPERTY_ID_FIRST_VERSION, VENDORS, identify_vendor


FOLDER = 'application/vnd.google-apps.folder'
FAVICON = Path(__file__).with_name('bill_favicon.svg')
SERVICE_LABELS = {
    'Mobile': 'סלולר',
    'Home Internet & TV': 'אינטרנט ביתי וטלוויזיה',
}


def sync_drive(drive, root: str, store, *, all_years: bool = False,
               lookback_days: int = 0, year: int | None = None) -> tuple[int, int, int]:
    today = date.today()
    if all_years:
        date_range = None
    elif year is not None:
        date_range = (date(year, 1, 1), date(year, 12, 31))
    else:
        start = min(today.replace(month=1, day=1), today - timedelta(days=lookback_days))
        date_range = (start, today)
    folders = [(root, None)]
    seen = set()
    imported = unchanged = failed = 0
    while folders:
        folder, inherited_vendor = folders.pop()
        if folder in seen:
            continue
        seen.add(folder)
        page_token = None
        while True:
            result = drive.files().list(
                q=f"'{folder}' in parents and trashed = false", pageSize=1000, pageToken=page_token,
                fields='nextPageToken,files(id,name,mimeType,md5Checksum,version,appProperties,createdTime)',
            ).execute(num_retries=3)
            for item in result.get('files', []):
                mime = item['mimeType']
                name = item['name']
                vendor = identify_vendor(name) or inherited_vendor
                if mime == FOLDER:
                    if (date_range and folder == root and len(name) == 4 and name.isascii()
                            and name.isdecimal() and not date_range[0].year <= int(name) <= date_range[1].year):
                        continue
                    folders.append((item['id'], vendor))
                elif vendor and (mime == 'application/pdf' or name.lower().endswith('.pdf')):
                    properties = item.get('appProperties', {})
                    receipt_date = drive_date(properties.get('receiptDate'))
                    allow_period_carryover = year is None and vendor == 'arnona-tel-aviv'
                    if (date_range and properties.get('receiptDateSource') == 'document' and receipt_date
                            and (receipt_date > date_range[1]
                                 or (receipt_date < date_range[0] and not allow_period_carryover))):
                        continue
                    file_id = item['id']
                    version = item.get('md5Checksum') or item.get('version') or ''
                    url = f'https://drive.google.com/file/d/{quote(file_id, safe="")}/view'
                    if version and store.is_current(file_id, version, name, url):
                        unchanged += 1
                        continue
                    try:
                        data = drive.files().get_media(fileId=file_id).execute(num_retries=3)
                        if store.import_file(file_id, name, url, version, vendor, data,
                                             date_range=date_range,
                                             allow_period_carryover=allow_period_carryover,
                                             fallback_date=receipt_date or drive_date(item.get('createdTime'))):
                            imported += 1
                    except (HttpError, ValueError):
                        failed += 1
            page_token = result.get('nextPageToken')
            if not page_token:
                break
    return imported, unchanged, failed


def drive_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def bill_date(row):
    return row['issue_date'] or row['period_end']


def recurring_bill_warnings(rows, vendor_names, limits, today: date) -> list[str]:
    warnings = []
    for vendor, days in limits.items():
        name = vendor_names.get(vendor, vendor)
        earliest = today - timedelta(days=days)
        review_start = min(earliest, today.replace(month=1, day=1)).isoformat()
        latest = None
        for row in rows:
            if row['vendor'] != vendor or row['kind'] in {'receipt', 'annual summary'}:
                continue
            date_text = bill_date(row)
            day = date.fromisoformat(date_text) if date_text else None
            if day and day <= today and (latest is None or day > latest):
                latest = day
            if date_text and date_text < review_start and (row['period_start'] or '') < review_start:
                continue
            missing = []
            if not row['issue_date']:
                missing.append('issue date')
            if row['billed_minor'] is None and row['due_minor'] is None:
                missing.append('bill amount')
            if vendor in {'mei-avivim', 'arnona-tel-aviv'}:
                if row['parser_version'] >= PROPERTY_ID_FIRST_VERSION and not row['property_id']:
                    missing.append('property number')
                if not row['reference']:
                    missing.append('bill reference')
                if not row['period_start'] or not row['period_end']:
                    missing.append('billing period')
            if missing:
                warnings.append(f"Warning: {name} could not extract {', '.join(missing)} from {row['filename']}.")
        if latest is None:
            warnings.append(f'Warning: {name} has no dated bill in Drive. Expected one within {days} days.')
        else:
            age = (today - latest).days
            if age > days:
                warnings.append(f'Warning: {name} is overdue. Latest bill {latest} was {age} days ago '
                                f'(limit {days} days).')
    return warnings


def chartable_bills(rows):
    """Select one version of each bill and flag other documents with the same reference."""
    bills, duplicates, seen = [], [], set()
    for row in rows:
        if row['review_reason'] or not bill_date(row) or (row['billed_minor'] is None and row['due_minor'] is None):
            continue
        key = (row['vendor'], row.get('service'), row['account'], row['reference'])
        if row['reference'] and key in seen:
            duplicates.append((row, 'Another PDF has the same bill reference. Check for a corrected or duplicate statement.'))
            continue
        if row['reference']:
            seen.add(key)
        bills.append(row)
    return bills, duplicates


def comparable_value(row):
    value = row['billed_minor'] if row['billed_minor'] is not None else row['due_minor']
    if row['vendor'] in PERIOD_VENDORS:
        if not (row['period_start'] and row['period_end']):
            return None
        days = (date.fromisoformat(row['period_end']) - date.fromisoformat(row['period_start'])).days + 1
        return Decimal(value) / days if days > 0 else None
    return Decimal(value)


def anomaly_flags(bills):
    previous = defaultdict(list)
    flags = []
    for row in sorted(bills, key=bill_date):
        vendor = row['vendor']
        basis = 'billed' if row['billed_minor'] is not None else 'due'
        key = (vendor, row.get('service'), row['account'], basis)
        value = comparable_value(row)
        if value is None:
            continue
        history = previous[key]
        if history:
            current_date = date.fromisoformat(row['period_end'] or bill_date(row))
            prior, baseline = history[-1]
            if vendor in PERIOD_VENDORS:
                seasonal = [(bill, amount) for bill, amount in history if
                            320 <= (current_date - date.fromisoformat(bill['period_end'] or bill_date(bill))).days <= 410]
                if seasonal:
                    prior, baseline = seasonal[-1]
            threshold = Decimal('0') if vendor in {'ituran', 'icon-fitness'} else Decimal('0.35') if vendor in PERIOD_VENDORS else Decimal('0.20')
            if value != baseline and (baseline == 0 or abs(value - baseline) / abs(baseline) >= threshold):
                delta = f'{(value - baseline) / abs(baseline):+.0%}' if baseline else 'changed from zero'
                metric = 'amount per billing day' if vendor in PERIOD_VENDORS else 'bill amount'
                flags.append((row, f'{delta} in {metric} vs. {bill_date(prior)} ({amount(value)} vs. {amount(baseline)})'))
        history.append((row, value))
    return flags


def trend_series(bills):
    series = defaultdict(list)
    for row in bills:
        basis = 'Billed' if row['billed_minor'] is not None else 'Amount due'
        value = row['billed_minor'] if basis == 'Billed' else row['due_minor']
        series[(row['vendor'], row.get('service'), row['account'], basis)].append((bill_date(row), value, row))
    for (vendor, _service, _account, basis), points in series.items():
        points.sort(key=lambda point: point[0])
        earliest, latest = (date.fromisoformat(points[index][0]) for index in (0, -1))
        days = (latest - earliest).days
        low = min(0, *(value for _, value, _ in points))
        high = max(0, *(value for _, value, _ in points))
        coordinates = [(20 + 320 * (date.fromisoformat(day) - earliest).days / days if days else 180,
                        78 - 62 * (value - low) / (high - low or 1)) for day, value, _ in points]
        yield vendor, basis, points, coordinates


def vendor_trends(bills, vendor_names):
    cards = []
    for vendor, basis, points, coordinates in trend_series(bills):
        line = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coordinates)
        dots = ''.join(f'<a {pdf_link_attributes(row)}><circle cx="{x:.1f}" cy="{y:.1f}" r="4">'
                       f'<title>{day} · {amount(value)} · Open PDF</title></circle></a>'
                       for (x, y), (day, value, row) in zip(coordinates, points))
        name = escape(bill_vendor_name(vendor_names[vendor], points[0][2].get('service')))
        cards.append(f'<article class="trend" data-vendor="{vendor}"><h3><bdi>{name}</bdi> · {basis}</h3>'
                     f'<svg viewBox="0 0 360 95" role="img" aria-label="{name} bill trend">'
                     f'<polyline points="{line}" fill="none" stroke="currentColor" stroke-width="2"/>{dots}</svg>'
                     f'<small>{points[0][0]} to {points[-1][0]} · Latest {amount(points[-1][1])}</small></article>')
    return ''.join(cards)


def bill_vendor_name(vendor_name, service):
    return f'{vendor_name} · {SERVICE_LABELS.get(service, service)}' if service else vendor_name


def amount(value):
    return '—' if value is None else f'₪{Decimal(value) / 100:,.2f}'


def render_html(rows, failed=0, *, vendor_names=None):
    if vendor_names is None:
        vendor_names = {row['vendor']: row['vendor_name'] for row in rows}
    vendor_names = {slug: vendor_names.get(slug, name) for slug, (name, _) in VENDORS.items()}
    bills, duplicates = chartable_bills(rows)
    flags = anomaly_flags(bills) + duplicates
    flags += [(row, row['review_reason']) for row in rows if row['review_reason']]
    monthly = defaultdict(int)
    for row in bills:
        if row['billed_minor'] is not None:
            monthly[(bill_date(row)[:7], row['vendor'])] += row['billed_minor']
    months = sorted({month for month, _ in monthly}, reverse=True)
    totals = [(month, sum(monthly.get((month, vendor), 0) for vendor in VENDORS)) for month in months]
    max_abs = max((abs(value) for _, value in totals), default=0) or 1
    month_rows = ''.join(
        f'<tr><th scope="row">{month}</th><td>{amount(total)}</td>'
        f'<td><div class="bar{" negative" if total < 0 else ""}" style="width:{abs(total) / max_abs:.2%}"></div></td>'
        + ''.join(f'<td>{amount(monthly.get((month, vendor)))}</td>' for vendor in VENDORS) + '</tr>'
        for month, total in totals
    )
    vendor_options = ''.join(f'<option value="{key}" dir="auto">{escape(name)}</option>' for key, name in vendor_names.items())
    vendor_headers = ''.join(f'<th><bdi>{escape(name)}</bdi></th>' for name in vendor_names.values())
    empty_months = f'<tr><td colspan="{3 + len(VENDORS)}">No billed totals available.</td></tr>'
    alert_rows = ''.join(
        f'<li data-vendor="{row["vendor"]}"><strong><bdi>'
        f'{escape(bill_vendor_name(vendor_names[row["vendor"]], row.get("service")))}</bdi></strong> '
        f'{escape(bill_date(row) or row["paid_on"] or "Undated")} · {escape(reason)} · {source_link(row)}</li>'
        for row, reason in sorted(flags, key=lambda entry: bill_date(entry[0]) or '', reverse=True)
    )
    detail_rows = ''.join(detail_row(row, vendor_names[row['vendor']]) for row in rows)
    warning = f'<p class="notice">{failed} Drive files could not be imported. Totals may be incomplete.</p>' if failed else ''
    icon = b64encode(FAVICON.read_bytes()).decode('ascii')
    return f'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Recurring bills</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,{icon}">
<style>
:root {{ color-scheme: light dark; font: 16px system-ui; }}
body {{ max-width: 74rem; margin: 2rem auto; padding: 0 1rem; }}
h1 {{ font-size: 2.5rem; margin-bottom: .3rem; }} h2 {{ margin-top: 2.2rem; }}
table {{ width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }}
th, td {{ border-bottom: 1px solid color-mix(in srgb, CanvasText 18%, Canvas); text-align: left; padding: .6rem; }}
.scroll {{ overflow-x: auto; }} td {{ white-space: nowrap; }} .bar {{ min-height: .75rem; background: #148376; border-radius: .2rem; }}
.negative {{ background: #bb5727; }} .bars {{ min-width: 7rem; }} select {{ font: inherit; padding: .35rem; }}
.notice {{ border-inline-start: .25rem solid #bb5727; padding-inline-start: .7rem; }} li {{ margin-bottom: .45rem; }}
.trends {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(17rem, 100%), 1fr)); gap: .85rem; margin: 1rem 0; }}
.trend {{ border: 1px solid color-mix(in srgb, CanvasText 18%, Canvas); padding: .8rem; border-radius: .5rem; }}
.trend h3 {{ margin: 0; font-size: 1rem; }} .trend svg {{ display: block; width: 100%; color: #148376; }}
.trend circle {{ fill: currentColor; }} .trend a:focus circle, .trend circle:hover {{ r: 6; }}
.pagination {{ display: flex; align-items: center; flex-wrap: wrap; gap: .65rem; margin: .85rem 0; }}
.pagination button {{ font: inherit; padding: .3rem .65rem; }}
.pagination[hidden] {{ display: none; }}
</style>
<main>
<h1>Recurring bills</h1>
<p>{len(rows)} distinct documents · {len(bills)} bills and statements · {len(flags)} flags for review</p>{warning}
<h2>Monthly billed totals</h2>
<p>Grouped by issue month, using period end where the issue date is unavailable. Payment receipts and statements with only an amount due are excluded.</p>
<div class="scroll"><table><thead><tr><th>Month</th><th>Total</th><th class="bars">Trend</th>{vendor_headers}</tr></thead>
<tbody>{month_rows or empty_months}</tbody></table></div>
<h2>Vendor history and anomalies</h2>
<label for="vendor">Vendor</label> <select id="vendor"><option value="">All vendors</option>{vendor_options}</select>
<div class="trends">{vendor_trends(bills, vendor_names)}</div>
<p>Flags compare bills on the same account when an account identifier is available. Utility comparisons use amount per billing day and prefer the previous year when available.</p>
<ul id="alerts">{alert_rows}</ul><p id="empty-alerts" {'hidden' if alert_rows else ''}>No anomalies or review flags for this selection.</p>
<h3>Document history</h3>
<nav class="pagination" aria-label="Document pages" hidden>
  <button id="previous-page" type="button">Previous</button>
  <button id="next-page" type="button">Next</button>
  <span id="page-status" role="status"></span>
</nav>
<div class="scroll"><table><thead><tr><th>Vendor</th><th>Bill / payment date</th><th>Billing period</th><th>Type</th><th>Billed</th><th>Due</th><th>Payment recorded</th><th>Source</th></tr></thead>
<tbody id="document-history">{detail_rows}
<tr id="empty-history" {'hidden' if rows else ''}><td colspan="8">No documents for this selection.</td></tr></tbody></table></div>
</main>
<script>
const filter = document.getElementById('vendor');
const historyRows = [...document.querySelectorAll('#document-history [data-vendor]')];
const pagination = document.querySelector('.pagination');
const previousButton = document.getElementById('previous-page');
const nextButton = document.getElementById('next-page');
const pageStatus = document.getElementById('page-status');
const pageSize = 50;
let page = 0;
let matchingRows = [];
const matchesVendor = (row) => !filter.value || row.dataset.vendor === filter.value;
function showPage() {{
  const start = page * pageSize;
  const end = Math.min(start + pageSize, matchingRows.length);
  for (const row of historyRows) row.hidden = true;
  for (const row of matchingRows.slice(start, end)) row.hidden = false;
  document.getElementById('empty-history').hidden = matchingRows.length > 0;
  pagination.hidden = matchingRows.length === 0;
  previousButton.disabled = page === 0;
  nextButton.disabled = end === matchingRows.length;
  pageStatus.textContent = `Showing ${{start + 1}}–${{end}} of ${{matchingRows.length}} documents`;
}}
function applyFilter() {{
  for (const row of document.querySelectorAll('.trends [data-vendor], #alerts [data-vendor]')) {{
    row.hidden = !matchesVendor(row);
  }}
  document.getElementById('empty-alerts').hidden = Boolean(document.querySelector('#alerts li:not([hidden])'));
  matchingRows = historyRows.filter(matchesVendor);
  page = 0;
  showPage();
}}
previousButton.addEventListener('click', () => {{ page -= 1; showPage(); }});
nextButton.addEventListener('click', () => {{ page += 1; showPage(); }});
filter.addEventListener('change', applyFilter);
applyFilter();
</script></html>'''


def pdf_link_attributes(row):
    return f'href="{escape(row["url"], quote=True)}" target="_blank" rel="noopener noreferrer"'


def source_link(row):
    return f'<a {pdf_link_attributes(row)} title="{escape(row["filename"], quote=True)}">PDF</a>'


def detail_row(row, vendor_name):
    vendor_name = bill_vendor_name(vendor_name, row.get('service'))
    period = ' – '.join(value for value in (row['period_start'], row['period_end']) if value) or '—'
    displayed_date = row['issue_date'] or (row['paid_on'] if row['kind'] == 'receipt' else row['period_end']) or '—'
    if row['kind'] != 'receipt' and not row['issue_date'] and row['period_end']:
        displayed_date += ' (period end)'
    paid = amount(row['paid_minor'])
    if row['paid_on'] and row['kind'] != 'receipt':
        paid += f' · {row["paid_on"]}'
    return (f'<tr data-vendor="{row["vendor"]}"><th scope="row"><bdi>{escape(vendor_name)}</bdi></th>'
            f'<td>{displayed_date}</td><td>{period}</td><td>{escape(row["kind"].title())}</td>'
            f'<td>{amount(row["billed_minor"])}</td><td>{amount(row["due_minor"])}</td><td>{paid}</td>'
            f'<td>{source_link(row)}</td></tr>')


def write_report(path: Path, rows, failed=0, *, vendor_names=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(render_html(rows, failed, vendor_names=vendor_names))
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
