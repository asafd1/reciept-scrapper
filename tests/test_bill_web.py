from datetime import date
from pathlib import Path
import unittest
from unittest.mock import patch

from werkzeug.exceptions import BadRequest

from src.bill_web import create_app, selected_dates


class DashboardDateTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(Path('unused.sqlite3'))

    def test_presets_use_rolling_calendar_dates(self):
        cases = (
            ('/', date(2028, 2, 29), '2027-02-28', '1y'),
            ('/?range=3y', date(2028, 2, 29), '2025-02-28', '3y'),
            ('/?range=6m', date(2028, 8, 31), '2028-02-29', '6m'),
        )
        for url, today, start, preset in cases:
            with self.subTest(url=url), self.app.test_request_context(url), \
                    patch('src.bill_web.date', wraps=date) as clock:
                clock.today.return_value = today
                self.assertEqual(selected_dates(), (start, today.isoformat(), {'range': preset}))

    def test_custom_dates_and_existing_bookmarks_keep_their_bounds(self):
        for query, end in (('range=custom&start=2024-01-01&end=2024-01-31', '2024-01-31'),
                           ('start=2024-01-01', None)):
            with self.subTest(query=query), self.app.test_request_context('/?' + query):
                self.assertEqual(selected_dates(), ('2024-01-01', end, {
                    'range': 'custom', 'start': '2024-01-01', 'end': end,
                }))

    def test_rejects_unknown_ranges_and_invalid_custom_dates(self):
        queries = ('range=unknown', 'range=custom', 'range=custom&start=2024-02-30',
                   'range=custom&start=2024-02-01&end=2024-01-31')
        for query in queries:
            with self.subTest(query=query), self.app.test_request_context('/?' + query):
                with self.assertRaises(BadRequest):
                    selected_dates()
