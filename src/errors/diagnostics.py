"""Small, allowlisted exception summaries for unattended logs and email.

Never copy raw exception messages, response bodies, URLs, or tracebacks here.
OAuth descriptions can contain sensitive data, so explanations are fixed text.
"""
import re

import requests
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError


_OAUTH_ERRORS = {
    "invalid_grant": "Google rejected the refresh authorization; it may be expired or revoked. Renew Google authorization if this persists.",
    "invalid_client": "Google rejected the OAuth client credentials; check the configured Google client.",
    "unauthorized_client": "The OAuth client is not authorized for this operation.",
    "invalid_scope": "Google rejected the requested OAuth scopes.",
    "invalid_request": "Google rejected the OAuth request as invalid.",
    "access_denied": "Google denied authorization.",
    "temporarily_unavailable": "Google authentication is temporarily unavailable; retry later.",
    "server_error": "Google reported an authentication server error; retry later.",
}


def safe_exception_detail(exc: Exception) -> str:
    """Return type and recognized operational details, never arbitrary text."""
    name = type(exc).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name):
        name = "Exception"
    if isinstance(exc, RefreshError):
        # google-auth supplies the structured OAuth response in its arguments.
        # Do not parse str(exc): it can include credentials and raw responses.
        for arg in exc.args:
            if not isinstance(arg, dict):
                continue
            code = arg.get("error")
            if isinstance(code, str) and code in _OAUTH_ERRORS:
                detail = f"{name}: {code}. {_OAUTH_ERRORS[code]}"
                if code == "invalid_grant":
                    if arg.get("error_description") == "Token has been expired or revoked.":
                        detail = f"{name}: {code}. Google reports that the token has expired or been revoked. Renew Google authorization."
                    if arg.get("error_subtype") == "invalid_rapt":
                        detail += " Google requires reauthentication (invalid_rapt)."
                return detail
        return f"{name}: Google token refresh failed; no recognized OAuth error code was supplied."
    if isinstance(exc, (TransportError, requests.RequestException)):
        return f"{name}: Network request failed or timed out; check connectivity and retry."
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", None)
        if type(status) is int and 100 <= status <= 599:
            return f"{name}: Google API request failed (HTTP {status})."
    return f"{name}: No safe diagnostic details available."
