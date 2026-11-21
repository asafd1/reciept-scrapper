from datetime import date
import unittest

from src.bill_parsing import cellcom_service, identify_vendor, parse_page
from src.bill_report import anomaly_flags, chartable_bills, trend_series


class BillVendorTests(unittest.TestCase):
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
