"""Serve the bill dashboard from SQLite with Flask and Jinja."""

import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta
import os
from pathlib import Path
import sqlite3

from dateutil.relativedelta import relativedelta
from flask import Flask, abort, redirect, render_template, request, url_for

from src.bill_queries import document_rows, history_page, read_dashboard, sync_status, vendor_names
from src.bill_report import FAVICON, amount, anomaly_flags, bill_date, bill_vendor_name, chartable_bills, trend_series


TABS = (
    ('summary', 'Monthly summary', 'summary'),
    ('vendors', 'Vendors over time', 'trend'),
    ('flags', 'Flags & anomalies', 'flag'),
    ('history', 'Bill history', 'history'),
)
DATE_RANGES = {'3y': (36, '3 years'), '1y': (12, '1 year'), '6m': (6, '6 months')}
DEFAULT_RANGE = '1y'


def month_summary(bills):
    totals = Counter()
    batches = defaultdict(Counter)
    counts = defaultdict(Counter)
    for row in bills:
        if row['billed_minor'] is not None:
            month = bill_date(row)[:7]
            totals[month] += row['billed_minor']
            batches[month][row['vendor']] += row['billed_minor']
            counts[month][row['vendor']] += 1
    scale = max(map(abs, totals.values()), default=0) or 1
    months = [(month, totals[month], batches[month], round(abs(totals[month]) * 100 / scale, 2))
              for month in sorted(totals, reverse=True)]
    if not months:
        return months, None
    latest, latest_total, _, _ = months[0]
    previous = (date.fromisoformat(latest + '-01') - timedelta(days=1)).strftime('%Y-%m')
    delta = latest_total - totals[previous] if previous in totals else None
    return months, (latest, latest_total, counts[latest], delta, latest == date.today().strftime('%Y-%m'))


def create_app(database: Path) -> Flask:
    app = Flask(__name__, template_folder='bill_templates', static_folder='bill_static', static_url_path='/assets')
    app.jinja_env.filters['money'] = amount
    app.jinja_env.filters['bill_vendor_name'] = bill_vendor_name
    app.jinja_env.globals['tabs'] = TABS
    app.jinja_env.globals['date_ranges'] = DATE_RANGES
    app.jinja_env.globals['default_range'] = DEFAULT_RANGE

    @app.after_request
    def response_headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = (
            "default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.errorhandler(sqlite3.Error)
    def database_unavailable(error):
        app.logger.warning('Bill database unavailable (%s)', type(error).__name__)
        return render_template('message.html', title='Dashboard unavailable',
                               message='The bill database could not be read. Check that the bill import has run.'), 503

    @app.errorhandler(400)
    def invalid_filter(error):
        return render_template('message.html', title='Check your filters', message=error.description), 400

    @app.get('/favicon.svg')
    def favicon():
        return app.response_class(FAVICON.read_bytes(), mimetype='image/svg+xml')

    @app.get('/report.html')
    def old_report():
        return redirect(url_for('summary'))

    def page_filters(connection):
        names = vendor_names(connection)
        vendor = request.args.get('vendor', '')
        if vendor and vendor not in names:
            abort(400, 'Choose a vendor from the dashboard.')
        return names, vendor

    def read_status(connection):
        result = sync_status(connection)
        return result['failed'] if result else 0

    @app.get('/')
    def summary():
        start, end, date_filters = selected_dates()
        with read_dashboard(database) as connection:
            bills, _ = chartable_bills(document_rows(connection))
            months, latest = month_summary([row for row in bills if within_dates(bill_date(row), start, end)])
            names = vendor_names(connection)
            failed = read_status(connection)
        return render_template('summary.html', active='summary', title='Monthly summary',
                               months=months, latest=latest, names=names, failed=failed, date_filters=date_filters)

    @app.get('/vendors')
    def vendors():
        start, end, date_filters = selected_dates()
        with read_dashboard(database) as connection:
            names, vendor = page_filters(connection)
            bills, _ = chartable_bills(document_rows(connection))
            failed = read_status(connection)
        bills = [row for row in bills if (not vendor or row['vendor'] == vendor)
                 and within_dates(bill_date(row), start, end)]
        series = []
        for slug, basis, points, coordinates in trend_series(bills):
            line = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coordinates)
            series.append((bill_vendor_name(names[slug], points[0][2].get('service')), basis, points, coordinates, line))
        return render_template('vendors.html', active='vendors', title='Vendors over time',
                               series=series, names=names, vendor=vendor, failed=failed, date_filters=date_filters)

    @app.get('/flags')
    def flags():
        start, end, date_filters = selected_dates()
        with read_dashboard(database) as connection:
            names, vendor = page_filters(connection)
            rows = document_rows(connection)
            failed = read_status(connection)
        bills, duplicates = chartable_bills(rows)
        flagged = [(row, reason, 'Amount changed') for row, reason in anomaly_flags(bills)]
        flagged += [(row, reason, 'Possible duplicate') for row, reason in duplicates]
        flagged += [(row, row['review_reason'], 'Needs review') for row in rows if row['review_reason']]
        flagged = [(row, reason, category, document_date(row)) for row, reason, category in flagged
                   if (not vendor or row['vendor'] == vendor)
                   and within_dates(document_date(row), start, end)]
        flagged.sort(key=lambda item: item[3] or '', reverse=True)
        return render_template('flags.html', active='flags', title='Flags & anomalies',
                               names=names, vendor=vendor, flagged=flagged, failed=failed, date_filters=date_filters)

    @app.get('/history')
    def history():
        start, end, date_filters = selected_dates()
        with read_dashboard(database) as connection:
            names, vendor = page_filters(connection)
            rows, total, page, pages, offset = history_page(connection, vendor, start, end,
                                                            request.args.get('page', 1, type=int))
            failed = read_status(connection)
        return render_template('history.html', active='history', title='Bill history', rows=rows, total=total,
                               page=page, pages=pages, offset=offset, names=names, vendor=vendor,
                               date_filters=date_filters, failed=failed)

    return app


def document_date(row):
    return row['paid_on'] if row['kind'] == 'receipt' else bill_date(row)


def within_dates(day, start, end):
    if not start and not end:
        return True
    return day is not None and (not start or day >= start) and (not end or day <= end)


def selected_dates():
    selected = request.args.get('range')
    if selected == 'custom' or (not selected and (request.args.get('start') or request.args.get('end'))):
        start, end = (parse_date_filter(request.args.get(key)) for key in ('start', 'end'))
        if not (start or end):
            abort(400, 'Choose dates for the custom range.')
        if start and end and start > end:
            abort(400, 'The start date must be on or before the end date.')
        return start, end, {'range': 'custom', 'start': start, 'end': end}

    selected = selected or DEFAULT_RANGE
    if selected not in DATE_RANGES:
        abort(400, 'Choose a time range from the dashboard.')
    today = date.today()
    start = today - relativedelta(months=DATE_RANGES[selected][0])
    return start.isoformat(), today.isoformat(), {'range': selected}


def parse_date_filter(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        abort(400, 'Enter a valid date.')


def main():
    from waitress import serve

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('bill-data'))
    parser.add_argument('--bind', default=os.getenv('BILL_WEB_BIND', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=8088)
    args = parser.parse_args()
    serve(create_app(args.data_dir / 'bills.sqlite3'), host=args.bind, port=args.port)


if __name__ == '__main__':
    main()
