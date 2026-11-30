"""Read-only BWS access. Never log SDK responses or secret values."""
from __future__ import annotations

import json
import os
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from uuid import UUID

CREDENTIAL_TARGET = "receipt-scraper/bws/windows-runtime"
CREDENTIAL_ACCOUNT = "runtime"
DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "bws.json"
DEFAULT_GOOGLE_AUTH_CONFIG = DEFAULT_CONFIG.with_name("bws-google-auth.json")
PROVISIONING_TARGET = "receipt-scraper/bws/local/provisioning"
CANDIDATE_TARGET = CREDENTIAL_TARGET + "/candidate"
_ACCOUNT = ContextVar("bws_credential_account", default=CREDENTIAL_ACCOUNT)
_IN_WORKER = False
_SESSIONS = {}
ENDPOINTS = {
    "us": ("https://api.bitwarden.com", "https://identity.bitwarden.com"),
    "eu": ("https://api.bitwarden.eu", "https://identity.bitwarden.eu"),
}
_LOGIN_ERROR_HINTS = (
    ("stored access token is missing its decryption-key separator",
     ("doesn't contain a decryption key",)),
    ("credential rejected", ("invalid_client", "invalid_grant", "invalid client credentials")),
    ("token expired", ("token has expired", "token is expired", "token expired")),
    ("token revoked", ("token has been revoked", "token was revoked", "token revoked")),
    ("invalid token", ("invalid access token", "invalid token format", "failed to parse auth token",
                       "access token isn't associated with an organization")),
    ("DNS lookup failed", ("dns error", "name resolution", "no such host is known")),
    ("TLS error", ("certificate", "tls handshake", "ssl error")),
    ("request timed out", ("timed out", "timeout")),
    ("proxy error", ("proxy error", "proxy connect", "unsuccessful tunnel")),
    ("connection failed", ("error sending request", "connection refused", "connection reset",
                           "network unreachable", "host unreachable", "connect error")),
    ("SDK reported a decryption error", ("decrypt",)),
    ("could not decode identity response", ("error parsing identity response", "error decoding response body")),
)
_LOGIN_HTTP_STATUS = re.compile(
    r"\b(?:http(?: status(?: code)?)?|status(?: code)?|response status)"
    r"(?: (?:of|client error|server error))*[\s:(]+([45][0-9]{2})\b"
)


class ConnectionCheckError(Exception):
    """A diagnostic safe to display, with no underlying SDK response."""


@contextmanager
def credential_scope(account):
    if account not in {"runtime", "candidate", "provisioning"}:
        raise ConnectionCheckError("Unknown BWS credential account.")
    marker = _ACCOUNT.set(account)
    try:
        yield
    finally:
        _ACCOUNT.reset(marker)


def _request(operation, config_path, **payload):
    from .transport import worker
    return worker.request(operation, config_path, _ACCOUNT.get(), **payload)


def load_settings(path: Path) -> tuple[str, str]:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        region = settings["region"]
        project_id = str(UUID(settings["project_id"]))
        if region not in ENDPOINTS:
            raise ValueError
        return region, project_id
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ConnectionCheckError("BWS configuration must contain a valid region (us/eu) and project_id.") from None


def _read_token(account: str = CREDENTIAL_ACCOUNT) -> str:
    if sys.platform.startswith("linux"):
        if account != "runtime":
            raise ConnectionCheckError("Linux supports only the read-only runtime credential.")
        try:
            token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "bws-token").read_text(encoding="utf-8").strip()
            if not token or any(c.isspace() for c in token):
                raise ValueError
            return token
        except (KeyError, OSError, UnicodeError, ValueError):
            raise ConnectionCheckError("Linux BWS runtime credential is missing or inaccessible.") from None
    if sys.platform != "win32":
        raise ConnectionCheckError("This setup requires Windows Credential Manager.")
    stage = "backend setup"
    try:
        # Instantiate the Windows backend directly; ignore alternate configured backends.
        from keyring.backends.Windows import WinVaultKeyring

        target = {"runtime": CREDENTIAL_TARGET, "candidate": CANDIDATE_TARGET,
                  "provisioning": PROVISIONING_TARGET}[account]
        backend = WinVaultKeyring()
        stage = "credential read"
        token = backend.get_password(target, account)
    except Exception as exc:
        # An exception from the credential backend can include credential data.
        code = getattr(exc, "winerror", None)
        guidance = ""
        if type(code) is int:
            detail = f"Win32 error {code}"
        elif isinstance(exc, ModuleNotFoundError):
            detail = f"missing Python module {exc.name or 'unknown'}, Python: {sys.executable}"
            guidance = r" Run from the repo with .\.venv\Scripts\python.exe."
        else:
            detail = type(exc).__name__
        raise ConnectionCheckError(
            f"Could not read Windows Credential Manager under this Windows account "
            f"({stage}, {detail}).{guidance}"
        ) from None
    if not token:
        if account == "provisioning":
            raise ConnectionCheckError("Temporary BWS provisioning token is missing. Follow the Google renewal steps in README.md, then run scripts/Set-BwsCredential.ps1 -Provisioning.")
        raise ConnectionCheckError("BWS token is missing. Run scripts/Set-BwsCredential.ps1 under this Windows account.")
    return token


def _open_project(config_path: Path, account=None):
    region, project_id = load_settings(config_path)
    account = account or _ACCOUNT.get()
    client = _SESSIONS.get((region, account))
    if client is None:
        client = _login(region, account)
        _SESSIONS[(region, account)] = client
    try:
        project_response = client.projects().get(project_id)
        if not project_response.success or not project_response.data:
            raise ValueError
        project = project_response.data
        if str(project.id) != project_id:
            raise ValueError
        identifiers = client.secrets().list(str(project.organization_id))
        if not identifiers.success or not identifiers.data:
            raise ValueError
        items = [item for item in identifiers.data.data
                 if project_id in {str(value) for value in item.project_ids}]
    except Exception:
        raise ConnectionCheckError("BWS project check failed. Check the project ID and machine account read permission.") from None
    return client, project_id, items


def _login(region, account):
    token = _read_token(account)
    api_url, identity_url = ENDPOINTS[region]
    started = monotonic()
    stage = "SDK initialization"
    try:
        from bitwarden_sdk import BitwardenClient, DeviceType, client_settings_from_dict

        client = BitwardenClient(client_settings_from_dict({
            "apiUrl": api_url,
            "identityUrl": identity_url,
            "deviceType": DeviceType.SDK,
            "userAgent": "receipt-scraper-local",
        }))
        # None deliberately disables persistent authentication state files.
        stage = "identity login"
        login = client.auth().login_access_token(token, None)
        if not login.success or not login.data or not login.data.authenticated:
            raise ValueError(getattr(login, "error_message", None) or "login response was not authenticated")
    except Exception as exc:
        # The SDK can include server response bodies in exceptions. Emit only
        # fixed descriptions and an HTTP status recognized in the SDK message.
        message = str(exc).lower()
        hint = next((label for label, markers in _LOGIN_ERROR_HINTS
                     if any(marker in message for marker in markers)), None)
        status = _LOGIN_HTTP_STATUS.search(message)
        if hint is None:
            if stage == "SDK initialization":
                hint = "SDK import failed" if isinstance(exc, ImportError) else "SDK setup failed"
            elif message == "login response was not authenticated":
                hint = "SDK reported an unauthenticated response"
            else:
                hint = "unclassified SDK error"
        status_detail = f", HTTP {status[1]}" if status else ""
        elapsed_ms = (monotonic() - started) * 1000
        raise ConnectionCheckError(
            f"BWS authentication failed during {stage} ({hint}{status_detail}, "
            f"region={region}, account={account}, endpoint={identity_url}, elapsed={elapsed_ms:.0f} ms)."
        ) from None
    finally:
        token = None
    return client


def check_connection(config_path: Path = DEFAULT_CONFIG) -> dict:
    if not _IN_WORKER:
        return _request("check", config_path)
    _, project_id, items = _open_project(config_path)
    return {"project_id": project_id, "secret_names": sorted(item.key for item in items)}


def get_secret(name: str, config_path: Path = DEFAULT_CONFIG) -> str:
    """Read one uniquely named nonempty string secret from the configured project."""
    if not _IN_WORKER:
        return _request("get", config_path, name=name)
    client, project_id, items = _open_project(config_path)
    matches = [item for item in items if item.key == name]
    if len(matches) != 1:
        raise ConnectionCheckError("Expected exactly one matching secret in the configured BWS project.")
    identifier = matches[0]
    try:
        response = client.secrets().get(str(identifier.id))
        if not response.success or not response.data:
            raise ValueError
        secret = response.data
        if (str(secret.id) != str(identifier.id) or secret.key != name
                or str(secret.organization_id) != str(identifier.organization_id)
                or str(secret.project_id) != project_id):
            raise ValueError
        value = secret.value
        if not isinstance(value, str) or not value.strip():
            raise ValueError
        return value
    except Exception:
        raise ConnectionCheckError("Could not read a valid secret from the configured BWS project.") from None


def get_json_secret(name: str, config_path: Path = DEFAULT_CONFIG) -> dict:
    """Read and decode a JSON object without exposing its value in errors."""
    raw = get_secret(name, config_path)
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ConnectionCheckError("Could not read a valid JSON secret from the configured BWS project.") from None


def prepare_json_secret_update(name: str, config_path: Path):
    """Authenticate a temporary writer before consent; return a verified update action."""
    if not _IN_WORKER:
        with credential_scope("provisioning"):
            handle = _request("prepare-update", config_path, name=name)

        def save_remote(value):
            with credential_scope("provisioning"):
                _request("save-update", config_path, handle=handle, value=value)

        return save_remote
    client, project_id, items = _open_project(config_path, account="provisioning")
    matches = [item for item in items if item.key == name]
    if len(matches) != 1:
        raise ConnectionCheckError("Expected exactly one authorization secret in the BWS Google auth project.")
    identifier = matches[0]
    try:
        existing = client.secrets().get(str(identifier.id))
        if (not existing.success or not existing.data
                or str(existing.data.id) != str(identifier.id)
                or existing.data.key != name
                or str(existing.data.organization_id) != str(identifier.organization_id)
                or str(existing.data.project_id) != project_id):
            raise ValueError
        note = existing.data.note
    except Exception:
        raise ConnectionCheckError("Could not prepare the BWS Google authorization update.") from None

    def save(value: dict) -> None:
        try:
            response = client.secrets().update(
                str(identifier.organization_id), str(identifier.id), name,
                json.dumps(value), note, [UUID(project_id)],
            )
            if not response.success:
                raise ValueError
            verified = client.secrets().get(str(identifier.id))
            if (not verified.success or not verified.data
                    or str(verified.data.id) != str(identifier.id)
                    or verified.data.key != name
                    or str(verified.data.organization_id) != str(identifier.organization_id)
                    or str(verified.data.project_id) != project_id
                    or json.loads(verified.data.value) != value):
                raise ValueError
        except Exception:
            raise ConnectionCheckError("BWS Google authorization could not be saved and verified. Check the temporary account's write permission and retry explicit authorization.") from None

    return save


def remove_provisioning_token() -> None:
    """Remove only this project's temporary local writer credential."""
    try:
        from keyring.backends.Windows import WinVaultKeyring
        WinVaultKeyring().delete_password(PROVISIONING_TARGET, "provisioning")
    except Exception:
        raise ConnectionCheckError("Google authorization was saved, but the temporary local BWS credential could not be removed. Remove its provisioning entry in Windows Credential Manager and revoke it in BWS.") from None
