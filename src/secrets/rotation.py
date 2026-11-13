"""Manual BWS bootstrap-token replacement with verification and rollback."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import getpass
import json
from pathlib import Path
import subprocess
import sys

from .connection import (
    CANDIDATE_TARGET, CREDENTIAL_ACCOUNT, CREDENTIAL_TARGET,
    ConnectionCheckError, DEFAULT_CONFIG,
)

STATUS_FILE = DEFAULT_CONFIG.with_name("bws-token-status.json")


@contextmanager
def _rotation_lock():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, "Local\\ReceiptScraperBwsTokenRotation")
    if not handle:
        raise ConnectionCheckError("Could not acquire the local BWS rotation lock.")
    acquired = False
    try:
        acquired = kernel.WaitForSingleObject(handle, 0) in (0, 0x80)
        if not acquired:
            raise ConnectionCheckError("Another BWS rotation is running. Finish it before retrying.")
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def verify_runtime_access(app_config):
    from config.loader import load_config
    from .connection import get_secret
    from .google import get_google_authorization, get_google_client_config
    cfg = load_config(str(app_config))
    config = get_google_client_config(cfg.gmail.credentials_secret, Path(cfg.gmail.bws_config_file))
    info = config.get("installed", config.get("web"))
    get_google_authorization(info, cfg.gmail.token_secret, Path(cfg.gmail.token_bws_config_file))
    if cfg.errors.send_notifications:
        get_secret(cfg.errors.resend.api_key_secret, Path(cfg.errors.resend.bws_config_file))
    return {"runtime_access_valid": True}


def _verify_fresh(account, app_config):
    try:
        result = subprocess.run(
            [sys.executable, "-m", "src.secrets", "_check-runtime",
             "--credential-account", account, "--app-config", str(Path(app_config).resolve())],
            cwd=DEFAULT_CONFIG.parent.parent, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        report = json.loads(result.stdout)
        if result.returncode or report.get("runtime_access_valid") is not True:
            raise ValueError
    except Exception:
        raise ConnectionCheckError("Replacement token verification failed. Check expiry, server region, and read access to every configured secret.") from None


def _write_status(expires_on):
    today = date.today()
    rotate_on = today + timedelta(days=90)
    if expires_on:
        rotate_on = max(today, min(today + timedelta(days=75), expires_on - timedelta(days=15)))
    status = {
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expires_on": expires_on.isoformat() if expires_on else None,
        "rotate_on": rotate_on.isoformat(),
    }
    temporary = STATUS_FILE.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        temporary.replace(STATUS_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def replace_runtime_token(backend, replacement, expires_on, app_config):
    """The caller holds the rotation lock. Both token values stay in memory/CredMan."""
    previous = backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT)
    if not previous:
        raise ConnectionCheckError("The existing runtime credential is missing. Configure it before rotation.")
    if not replacement.strip() or replacement == previous:
        raise ConnectionCheckError("Provide a newly created replacement token.")
    staged = False
    promoted = False
    try:
        backend.set_password(CANDIDATE_TARGET, "candidate", replacement)
        staged = True
        _verify_fresh("candidate", app_config)
        if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != previous:
            raise ConnectionCheckError("The active token changed during verification. Rotation stopped before replacement.")
        backend.set_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT, replacement)
        promoted = True
        _verify_fresh("runtime", app_config)
        if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != replacement:
            raise ConnectionCheckError("The active credential changed during promotion.")
        _write_status(expires_on)
    except (Exception, KeyboardInterrupt):
        if promoted:
            try:
                if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != replacement:
                    raise ConnectionCheckError("The active credential was changed by another operation. Its value was preserved; verify runtime access before revoking any token.")
                backend.set_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT, previous)
            except ConnectionCheckError:
                raise
            except Exception:
                raise ConnectionCheckError("Replacement verification failed and local rollback also failed. Restore a working runtime token using Set-BwsCredential.ps1.") from None
        raise ConnectionCheckError("Rotation failed. The previous runtime token was retained or restored. Check the replacement's project permissions and retry.") from None
    finally:
        if staged:
            try:
                backend.delete_password(CANDIDATE_TARGET, "candidate")
            except Exception:
                raise ConnectionCheckError("Candidate credential cleanup failed. Inspect runtime status and remove receipt-scraper/bws/local/candidate in Windows Credential Manager.") from None


def rotate_interactively(app_config):
    if sys.platform != "win32" or not sys.stdin.isatty():
        raise ConnectionCheckError("Run rotate-token in an interactive Windows PowerShell terminal.")
    from keyring.backends.Windows import WinVaultKeyring
    print("Create a replacement in Bitwarden under the existing runtime machine account.")
    print("Keep the previous token active until this command reports success.")
    with _rotation_lock():
        replacement = getpass.getpass("Replacement BWS token (hidden): ")
        raw_expiry = input("Expiry set in Bitwarden (YYYY-MM-DD, blank for Never): ").strip()
        try:
            expires_on = date.fromisoformat(raw_expiry) if raw_expiry else None
            if expires_on and expires_on <= date.today():
                raise ValueError
        except ValueError:
            raise ConnectionCheckError("Enter a future expiry date matching the Bitwarden token setting.") from None
        try:
            replace_runtime_token(WinVaultKeyring(), replacement, expires_on, app_config)
        finally:
            replacement = None
    print("Replacement verified and active in Windows Credential Manager.")
    print("Revoke the previous token in Bitwarden, then restart running receipt-scraper processes.")
    print_status()


def rotation_notice():
    try:
        status = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        rotate_on = date.fromisoformat(status["rotate_on"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if rotate_on <= date.today():
        return "BWS token rotation is due. Run: python -m src.secrets rotate-token"
    return None


def print_status():
    try:
        status = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        rotate_on = date.fromisoformat(status["rotate_on"])
        expires_on = status["expires_on"] or "Never"
    except (OSError, ValueError, KeyError, TypeError):
        print("Rotation schedule has not been recorded. The existing token can still be used.")
        return
    print(f"Recorded expiry: {expires_on}. Next rotation: {rotate_on.isoformat()}.")
    notice = rotation_notice()
    if notice:
        print(notice)
