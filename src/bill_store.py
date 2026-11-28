"""SQLite persistence and read models for the bill dashboard."""
from contextlib import closing
from datetime import date
import hashlib
from pathlib import Path
import sqlite3

from src.bill_parsing import PARSER_VERSION, VENDORS, parse_pdf
from src.bill_queries import DOCUMENT_DATE, document_rows


SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors (slug TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, vendor TEXT NOT NULL REFERENCES vendors,
    kind TEXT NOT NULL, reference TEXT, account TEXT, issue_date TEXT,
    period_start TEXT, period_end TEXT, parser_version INTEGER NOT NULL,
    evidence TEXT NOT NULL, review_reason TEXT, service TEXT, property_id TEXT
);
CREATE TABLE IF NOT EXISTS drive_files (
    id TEXT PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents,
    name TEXT NOT NULL, url TEXT NOT NULL, version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS drive_files_document ON drive_files(document_id);
CREATE TABLE IF NOT EXISTS bills (
    document_id INTEGER PRIMARY KEY REFERENCES documents,
    billed_minor INTEGER, due_minor INTEGER, currency TEXT NOT NULL DEFAULT 'ILS'
);
CREATE TABLE IF NOT EXISTS payments (
    document_id INTEGER PRIMARY KEY REFERENCES documents,
    paid_minor INTEGER NOT NULL, paid_on TEXT, related_invoice TEXT,
    currency TEXT NOT NULL DEFAULT 'ILS'
);
CREATE TABLE IF NOT EXISTS bill_sync_status (
    id INTEGER PRIMARY KEY CHECK (id = 1), failed INTEGER NOT NULL
);
"""


class BillStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        ocr_dir = path.parent / 'tessdata'
        self.tessdata = str(ocr_dir.resolve()) if (ocr_dir / 'eng.traineddata').is_file() else None
        self.connection = sqlite3.connect(path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute('PRAGMA foreign_keys = ON')
        self.connection.executescript(SCHEMA)
        with self.connection:
            self.connection.execute('BEGIN IMMEDIATE')
            columns = {column['name'] for column in self.connection.execute('PRAGMA table_info(documents)')}
            if 'service' not in columns:
                self.connection.execute('ALTER TABLE documents ADD COLUMN service TEXT')
            if 'property_id' not in columns:
                self.connection.execute('ALTER TABLE documents ADD COLUMN property_id TEXT')
            self.connection.executemany('INSERT OR IGNORE INTO vendors VALUES (?, ?)',
                                        [(slug, name) for slug, (name, _) in VENDORS.items()])

    def close(self):
        self.connection.close()

    def update_vendor_names(self, names: dict[str, str]):
        with self.connection:
            self.connection.executemany('UPDATE vendors SET name = ? WHERE slug = ?',
                                        [(name, slug) for slug, name in names.items()])

    def vendor_names(self) -> dict[str, str]:
        return dict(self.connection.execute('SELECT slug, name FROM vendors'))

    def is_current(self, file_id: str, version: str, name: str, url: str) -> bool:
        return self.connection.execute('''
            SELECT 1 FROM drive_files f JOIN documents d ON d.id = f.document_id
            WHERE f.id = ? AND f.version = ? AND f.name = ? AND f.url = ? AND d.parser_version = ?
                  AND d.kind != 'ocr unavailable'
        ''', (file_id, version, name, url, PARSER_VERSION)).fetchone() is not None

    def import_file(self, file_id: str, name: str, url: str, version: str, vendor: str, data: bytes, *,
                    date_range: tuple[date, date] | None = None, fallback_date: date | None = None,
                    allow_period_carryover: bool = True) -> bool:
        digest = hashlib.sha256(data).hexdigest()
        with self.connection:
            # Reserve the writer before looking up content identity, so concurrent imports
            # cannot both treat the same hash as a new document.
            self.connection.execute('BEGIN IMMEDIATE')
            document = self.connection.execute(f'''
                SELECT d.*, {DOCUMENT_DATE} AS effective_date
                FROM documents d LEFT JOIN payments p ON p.document_id = d.id
                WHERE d.sha256 = ?
            ''', (digest,)).fetchone()
            if document and document['vendor'] != vendor:
                raise ValueError('Identical PDF matched conflicting vendor names')
            parsed = None
            if document is None or document['parser_version'] != PARSER_VERSION or document['kind'] == 'ocr unavailable':
                parsed = parse_pdf(vendor, data, self.tessdata)
            if date_range:
                if parsed is not None:
                    effective_date = (parsed.payment_date if parsed.kind == 'receipt'
                                      else parsed.issue_date or parsed.period_end)
                    period_start = parsed.period_start
                else:
                    effective_date = date.fromisoformat(document['effective_date']) if document['effective_date'] else None
                    period_start = date.fromisoformat(document['period_start']) if document['period_start'] else None
                effective_date = effective_date or fallback_date
                # A bill issued in December can cover the first period of the new year.
                covers_start = (allow_period_carryover and vendor == 'arnona-tel-aviv' and period_start is not None
                                and date_range[0] <= period_start <= date_range[1]
                                and effective_date is not None and effective_date < date_range[0])
                if not covers_start and (effective_date is None or not date_range[0] <= effective_date <= date_range[1]):
                    return False
            if parsed is not None:
                review = None
                if parsed.kind == 'annual summary':
                    pass
                elif parsed.kind == 'ocr unavailable':
                    review = 'Install Tesseract English language data to read this scanned invoice'
                elif parsed.billed is None and parsed.due is None and parsed.paid is None:
                    review = 'No unambiguous amount found'
                elif parsed.kind != 'receipt' and parsed.issue_date is None and parsed.period_end is None:
                    review = 'No bill date or period end found'
                else:
                    effective_date = parsed.issue_date or parsed.period_end
                    if parsed.kind != 'receipt' and effective_date and effective_date > date.today():
                        review = 'Bill date is in the future'
                document_id = self.connection.execute('''
                    INSERT INTO documents (sha256, vendor, kind, reference, account, issue_date,
                                           period_start, period_end, parser_version, evidence, review_reason,
                                           service, property_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sha256) DO UPDATE SET kind=excluded.kind, reference=excluded.reference,
                        account=excluded.account, issue_date=excluded.issue_date, period_start=excluded.period_start,
                        period_end=excluded.period_end, parser_version=excluded.parser_version,
                        evidence=excluded.evidence, review_reason=excluded.review_reason,
                        service=excluded.service, property_id=excluded.property_id RETURNING id
                ''', (digest, vendor, parsed.kind, parsed.reference, parsed.account,
                      iso(parsed.issue_date), iso(parsed.period_start), iso(parsed.period_end),
                      PARSER_VERSION, parsed.evidence, review, parsed.service, parsed.property_id)).fetchone()[0]
                self.connection.execute('DELETE FROM bills WHERE document_id = ?', (document_id,))
                self.connection.execute('DELETE FROM payments WHERE document_id = ?', (document_id,))
                if parsed.billed is not None or parsed.due is not None:
                    self.connection.execute('INSERT INTO bills (document_id, billed_minor, due_minor) VALUES (?, ?, ?)',
                                            (document_id, parsed.billed, parsed.due))
                if parsed.paid is not None:
                    self.connection.execute('INSERT INTO payments (document_id, paid_minor, paid_on, related_invoice) VALUES (?, ?, ?, ?)',
                                            (document_id, parsed.paid, iso(parsed.payment_date), parsed.related_invoice))
            else:
                document_id = document['id']
            self.connection.execute('''
                INSERT INTO drive_files VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET document_id=excluded.document_id, name=excluded.name,
                    url=excluded.url, version=excluded.version
            ''', (file_id, document_id, name, url, version))
        return True

    def report_rows(self):
        return document_rows(self.connection)

    def record_sync(self, failed: int):
        with self.connection:
            self.connection.execute('INSERT OR REPLACE INTO bill_sync_status (id, failed) VALUES (1, ?)', (failed,))

    def backup(self, target: Path):
        target.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(target)) as destination:
            self.connection.backup(destination)


def iso(value: date | None) -> str | None:
    return value.isoformat() if value else None
