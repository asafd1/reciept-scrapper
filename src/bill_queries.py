"""Read-only dashboard queries for the existing bill database."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


DOCUMENT_DATE = "CASE WHEN d.kind = 'receipt' THEN p.paid_on ELSE coalesce(d.issue_date, d.period_end) END"
DOCUMENTS = '''
    FROM documents d JOIN vendors v ON v.slug = d.vendor
    JOIN drive_files f ON f.id = (SELECT min(id) FROM drive_files WHERE document_id = d.id)
    LEFT JOIN bills b ON b.document_id = d.id LEFT JOIN payments p ON p.document_id = d.id
'''
SELECT_DOCUMENTS = '''
    SELECT d.*, v.name AS vendor_name, b.billed_minor, b.due_minor, p.paid_minor, p.paid_on,
           f.name AS filename, f.url
''' + DOCUMENTS
ORDER_DOCUMENTS = f' ORDER BY {DOCUMENT_DATE} DESC, d.id DESC'
PAGE_SIZE = 50


@contextmanager
def read_dashboard(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('BEGIN')
        yield connection


def vendor_names(connection):
    return dict(connection.execute('SELECT slug, name FROM vendors ORDER BY name COLLATE NOCASE, slug'))


def document_rows(connection):
    return [dict(row) for row in connection.execute(SELECT_DOCUMENTS + ORDER_DOCUMENTS)]


def history_page(connection, vendor, start, end, page):
    filters, parameters = [], []
    if vendor:
        filters.append('d.vendor = ?')
        parameters.append(vendor)
    for operator, value in (('>=', start), ('<=', end)):
        if value:
            filters.append(f'{DOCUMENT_DATE} {operator} ?')
            parameters.append(value)
    where = (' WHERE ' + ' AND '.join(filters)) if filters else ''
    total = connection.execute('SELECT count(*) ' + DOCUMENTS + where, parameters).fetchone()[0]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    offset = (page - 1) * PAGE_SIZE
    rows = connection.execute(SELECT_DOCUMENTS + where + ORDER_DOCUMENTS + ' LIMIT ? OFFSET ?',
                              [*parameters, PAGE_SIZE, offset]).fetchall()
    return rows, total, page, pages, offset


def sync_status(connection):
    # Databases created before the live dashboard can still be opened read-only.
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bill_sync_status'").fetchone()
    if exists:
        return connection.execute('SELECT failed FROM bill_sync_status WHERE id = 1').fetchone()
    return None
