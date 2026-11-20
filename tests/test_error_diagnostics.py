"""Unattended diagnostics must explain failures without copying secret data."""
import unittest

import requests
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from httplib2 import Response

from src.errors.diagnostics import safe_exception_detail


class SafeDiagnosticTests(unittest.TestCase):
    def test_google_refresh_error_uses_only_allowlisted_fields(self):
        exc = RefreshError('Bearer secret-token', {
            'error': 'invalid_grant',
            'error_description': 'Token has been expired or revoked.',
            'access_token': 'secret-token',
            'refresh_token': 'secret-refresh',
        })
        detail = safe_exception_detail(exc)
        self.assertIn('RefreshError: invalid_grant', detail)
        self.assertIn('expired or been revoked', detail)
        self.assertNotIn('secret', detail)
        self.assertNotIn('Bearer', detail)

    def test_freeform_description_and_unknown_oauth_fields_are_withheld(self):
        for payload in (
            {'error': 'invalid_grant', 'error_description': 'private-message', 'error_subtype': 'private-subtype'},
            {'error': 'private-code', 'error_description': 'private-message'},
            {'error': {'private': 'data'}},
            {'error': ['private']},
        ):
            with self.subTest(payload=payload):
                detail = safe_exception_detail(RefreshError('private-raw-response', payload))
                self.assertIn('RefreshError', detail)
                self.assertNotIn('private', detail)

    def test_reauthentication_subtype(self):
        detail = safe_exception_detail(RefreshError('hidden', {
            'error': 'invalid_grant', 'error_subtype': 'invalid_rapt',
        }))
        self.assertIn('requires reauthentication (invalid_rapt)', detail)

    def test_retryable_oauth_errors(self):
        for code in ('temporarily_unavailable', 'server_error'):
            with self.subTest(code=code):
                detail = safe_exception_detail(RefreshError('private', {'error': code}))
                self.assertIn(code, detail)
                self.assertIn('retry later', detail)
                self.assertNotIn('private', detail)

    def test_network_failures_hide_urls_and_chained_errors(self):
        for exc in (TransportError('https://private/?token=secret'), requests.Timeout('secret')):
            exc.__cause__ = RuntimeError('secret-cause')
            detail = safe_exception_detail(exc)
            self.assertIn('check connectivity', detail)
            self.assertNotIn('secret', detail)
            self.assertNotIn('private', detail)

    def test_http_error_exposes_only_status(self):
        exc = HttpError(Response({'status': '403'}), b'{"error": "private-response"}', uri='https://private/?token=secret')
        detail = safe_exception_detail(exc)
        self.assertEqual(detail, 'HttpError: Google API request failed (HTTP 403).')

    def test_unknown_exception_keeps_type_without_message_or_traceback(self):
        self.assertEqual(safe_exception_detail(RuntimeError('private-body')),
                         'RuntimeError: No safe diagnostic details available.')
        self.assertNotIn('secret', safe_exception_detail(RefreshError('secret')))


if __name__ == '__main__':
    unittest.main()
