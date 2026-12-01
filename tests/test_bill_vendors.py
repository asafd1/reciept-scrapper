from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from click.testing import CliRunner

from src.bill_parsing import PARSER_VERSION, ParsedDocument, cellcom_service, identify_vendor, parse_page
from src.bill_report import FOLDER, anomaly_flags, chartable_bills, recurring_bill_warnings, sync_drive, trend_series
from src.bill_store import BillStore
from src.main import cli


class BillVendorTests(unittest.TestCase):
    def test_drive_import_defaults_to_year_to_date_and_can_backfill(self):
        def folder(file_id, year):
            return {'id': file_id, 'name': str(year), 'mimeType': FOLDER}

        def pdf(file_id, **metadata):
            return {'id': file_id, 'name': f'Cellcom_{file_id}.pdf',
                    'mimeType': 'application/pdf', 'version': '1', **metadata}

        folders = {
            'root': [folder('prior-year', 2025), folder('current-year', 2026), pdf('legacy')],
            'prior-year': [pdf('prior')],
            'current-year': [
                pdf('today'),
                pdf('future'),
                pdf('undated', createdTime='2026-01-01T00:00:00Z'),
                pdf('tagged', appProperties={'receiptDate': '2025-11-30', 'receiptDateSource': 'document'}),
            ],
        }
        issue_dates = {
            'today': date(2026, 6, 1), 'future': date(2026, 6, 2), 'undated': None,
            'legacy': date(2025, 12, 31), 'prior': date(2025, 5, 1), 'tagged': None,
        }
        drive = Mock()
        files = drive.files.return_value
        files.list.side_effect = lambda **args: Mock(
            execute=Mock(return_value={'files': folders[args['q'].split("'")[1]]}),
        )
        files.get_media.side_effect = lambda fileId: Mock(execute=Mock(return_value=fileId.encode()))
        with TemporaryDirectory() as directory, closing(BillStore(Path(directory) / 'db.sqlite')) as store, \
                patch('src.bill_report.date', wraps=date) as clock, patch('src.bill_store.parse_pdf') as parser:
            clock.today.return_value = date(2026, 6, 1)
            parser.side_effect = lambda vendor, data, tessdata: ParsedDocument(
                'statement', issue_date=issue_dates[data.decode()], billed=100,
            )
            self.assertEqual(sync_drive(drive, 'root', store), (2, 0, 0))
            self.assertEqual({row['filename'] for row in store.report_rows()},
                             {'Cellcom_today.pdf', 'Cellcom_undated.pdf'})
            self.assertNotIn('prior-year', [call.kwargs['q'].split("'")[1] for call in files.list.call_args_list])
            self.assertNotIn('tagged', [call.kwargs['fileId'] for call in files.get_media.call_args_list])
            files.list.reset_mock()
            files.get_media.reset_mock()
            self.assertEqual(sync_drive(drive, 'root', store, year=2025), (2, 0, 0))
            self.assertEqual([call.kwargs['q'].split("'")[1] for call in files.list.call_args_list],
                             ['root', 'prior-year'])
            self.assertEqual({call.kwargs['fileId'] for call in files.get_media.call_args_list}, {'prior', 'legacy'})
            self.assertEqual(sync_drive(drive, 'root', store, all_years=True), (2, 4, 0))
            self.assertEqual(sync_drive(drive, 'root', store), (0, 4, 0))
            self.assertEqual(len(store.report_rows()), 6)

    def test_bill_report_accepts_one_year_and_rejects_conflicting_flags(self):
        runner = CliRunner()
        with (TemporaryDirectory() as directory,
              patch('src.main.load_config') as load_config,
              patch('src.main.VendorRegistry'),
              patch('src.main.GmailClient'),
              patch('src.bill_report.sync_drive', return_value=(0, 0, 0)) as sync):
            options = ['bill-report', '--no-html', '--data-dir', directory, '--year', '2025']
            result = runner.invoke(cli, options)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn('Drive files (2025)', result.output)
            self.assertEqual(sync.call_args.kwargs['year'], 2025)
            for flags, scope in (([], 'year to date'), (['--all-years'], 'all years')):
                result = runner.invoke(cli, [*options[:-2], *flags])
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(f'Drive files ({scope})', result.output)
            load_config.reset_mock()
            for extra in ('--all-years', '--offline'):
                self.assertEqual(runner.invoke(cli, [*options, extra]).exit_code, 2)
            load_config.assert_not_called()

    def test_cellcom_service_uses_subscriber_details(self):
        self.assertEqual(cellcom_service('050-1234567 פירוט למנוי'), 'Mobile')
        self.assertEqual(cellcom_service('TV פירוט למנוי סלקום'), 'Home Internet & TV')
        self.assertIsNone(cellcom_service('מגוון טאבלטים ומכשירים סלולריים'))
        self.assertIsNone(cellcom_service('050-1234567 פירוט למנוי\nTV פירוט למנוי סלקום'))

    def test_cellcom_bills_are_compared_within_each_service(self):
        rows = [
            {'vendor': 'cellcom', 'account': 'same-account', 'service': service, 'reference': month,
             'issue_date': f'2026-{month}-01', 'period_end': None, 'review_reason': None,
             'billed_minor': amount, 'due_minor': amount}
            for month in ('01', '02')
            for service, amount in (('Mobile', 5000), ('Home Internet & TV', 15000))
        ]
        bills, duplicates = chartable_bills(rows)
        self.assertEqual(len(bills), 4)
        self.assertEqual(duplicates, [])
        self.assertEqual(anomaly_flags(bills), [])
        self.assertEqual(len(list(trend_series(bills))), 2)

    def test_recognizes_drive_names(self):
        for name, expected in {
            'בזק_2026_11.pdf': 'bezeq',
            'חשבון_ארנונה_כללית.pdf': 'arnona-tel-aviv',
            'Icon-Fitness_2026_08.pdf': 'icon-fitness',
            '019mobile.co.il_2026_11.pdf': '019',
        }.items():
            with self.subTest(name=name):
                self.assertEqual(identify_vendor(name), expected)

    def test_bezeq_annual_summary_is_not_a_bill(self):
        text = '01/03/26 : תאריך\n2025 פירוט חיובים בגין שירותי בזק לשנת\nסיכום שנתי\nש"ח 295.24'
        result = parse_page('bezeq', text, text)
        self.assertEqual(result.kind, 'annual summary')
        self.assertIsNone(result.billed)

    def test_arnona_does_not_count_previous_payment_as_a_charge(self):
        text = ('חשבון ארנונה כללית לתקופה 30.04.2026-01.03.2026\n'
                'פירוט החיוב/זיכוי\n550.00\n61\n30.04.26-01.03.26\n'
                '450.00\n61 30.04.26-01.03.26\nהכול-סך\n'
                '1,000.00 החשבון יוצג לחברת האשראי בסוף חודש מרץ סך הכל לתשלום בש"ח\n'
                '.1234 ש"ח בכרטיס אשראי שמסתיים בספרות900.00 נוכה סכום של26.01.26-ב')
        result = parse_page('arnona-tel-aviv', text, text)
        self.assertEqual((result.billed, result.due, result.paid), (100000, 100000, 90000))
        self.assertEqual(result.payment_date, date(2026, 1, 26))
        result = parse_page('arnona-tel-aviv', text.replace('450.00', '400.00'), text)
        self.assertIsNone(result.billed)
        self.assertEqual(result.due, 100000)

    def test_arnona_portal_bill_uses_period_for_year_boundary_import(self):
        raw = 'חשבון ארנונה לתקופה\n.1234 ש"ח בכרטיס אשראי שמסתיים בספרות900.00 נוכה סכום של-26.11.25ב'
        ordered = ('28.02.2026 - 01.01.2026 לתקופה ארנונה חשבון\n'
                   '12345678 הלקוח חשבון מספר\n1234567890 השובר מספר\n'
                   '16.12.2025 החשבון עריכת תאריך    1234567891 הנכס מספר\n'
                   '550.00  59  28.02.26-01.01.26  ארנונה\n'
                   '450.00  59  28.02.26-01.01.26  ארנונה\n'
                   '1,000.00    לתשלום    ח"בש לתשלום הכל-סך    תאריך עד')
        parsed = parse_page('arnona-tel-aviv', raw, ordered)
        self.assertEqual((parsed.account, parsed.property_id, parsed.reference),
                         ('12345678', '1234567891', '1234567890'))
        self.assertEqual((parsed.billed, parsed.due, parsed.paid), (100000, 100000, 90000))
        self.assertEqual(parsed.payment_date, date(2025, 11, 26))
        with TemporaryDirectory() as directory, closing(BillStore(Path(directory) / 'bills.sqlite3')) as store, \
                patch('src.bill_store.parse_pdf', return_value=parsed):
            self.assertFalse(store.import_file('file', 'January.pdf', 'url', '1', 'arnona-tel-aviv', b'portal',
                                               date_range=(date(2026, 1, 1), date(2026, 12, 31)),
                                               allow_period_carryover=False))
            self.assertTrue(store.import_file('file', 'January.pdf', 'url', '1', 'arnona-tel-aviv', b'portal',
                                              date_range=(date(2026, 1, 1), date(2026, 11, 28))))
            row, = store.report_rows()
            self.assertEqual((row['issue_date'], row['period_start'], row['property_id']),
                             ('2025-12-16', '2026-01-01', '1234567891'))

    def test_mei_avivim_redesigned_header(self):
        raw = ('  DB-123456-T12345\n4/2026\n26/05/2026\n - \n26/07/2026\n16/08/2026\n62\n'
               '87654321\n1234567890\n234567891\nלא קיים\nמגורים\nName One\nName Two\n'
               'Address 12\n987654\n4\n0\nמשולם בהו"ק253.59\n₪')
        parsed = parse_page('mei-avivim', raw, '')
        self.assertEqual((parsed.account, parsed.property_id, parsed.reference), ('987654', '987654', '234567891'))
        self.assertEqual((parsed.issue_date, parsed.period_start, parsed.period_end),
                         (date(2026, 8, 16), date(2026, 5, 26), date(2026, 7, 26)))
        self.assertEqual(parsed.due, 25359)
        self.assertIsNone(parse_page('mei-avivim', raw.replace('DB-', 'XX-'), '').property_id)

    def test_cadence_and_extraction_warnings(self):
        row = {'vendor': 'mei-avivim', 'kind': 'statement', 'issue_date': '2026-11-01',
               'period_start': '2026-09-01', 'period_end': '2026-10-31', 'reference': '12345678',
               'property_id': '987654', 'parser_version': PARSER_VERSION,
               'billed_minor': None, 'due_minor': 12345, 'filename': 'bill.pdf'}
        limits = {'mei-avivim': 75}
        self.assertEqual(recurring_bill_warnings([row], {}, limits, date(2027, 1, 15)), [])
        newer_payment = dict(row, kind='receipt', issue_date='2027-01-15')
        warnings = recurring_bill_warnings([row, newer_payment], {}, limits, date(2027, 1, 16))
        self.assertEqual(len(warnings), 1)
        self.assertIn('76 days ago', warnings[0])
        warnings = recurring_bill_warnings([dict(row, property_id=None)], {}, limits, date(2026, 11, 28))
        self.assertEqual(warnings, ['Warning: mei-avivim could not extract property number from bill.pdf.'])

    def test_legacy_arnona_row_predates_property_number_extraction(self):
        legacy = {'vendor': 'arnona-tel-aviv', 'kind': 'statement', 'issue_date': '2026-02-17',
                  'period_start': '2026-03-01', 'period_end': '2026-04-30', 'reference': '12345678',
                  'property_id': None, 'parser_version': 2, 'billed_minor': 12345, 'due_minor': 12345,
                  'filename': 'old.pdf'}
        current = dict(legacy, parser_version=PARSER_VERSION, property_id='987654', filename='current.pdf')
        limits = {'arnona-tel-aviv': 75}
        today = date(2026, 3, 1)
        self.assertEqual(recurring_bill_warnings([legacy, current], {}, limits, today), [])
        self.assertEqual(recurring_bill_warnings([dict(legacy, reference=None)], {}, limits, today),
                         ['Warning: arnona-tel-aviv could not extract bill reference from old.pdf.'])
