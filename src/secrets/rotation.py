"""Manual BWS bootstrap-token replacement with verification and rollback."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import getpass
import json
import os
import tempfile
from pathlib import Path
import subprocess
import sys

from .connection import (
    CANDIDATE_TARGET, CREDENTIAL_ACCOUNT, CREDENTIAL_TARGET,
    ConnectionCheckError, DEFAULT_CONFIG,
)

STATUS_FILE = (Path("/var/lib/receipt-scraper/bws-token-status.json") if sys.platform.startswith("linux")
               else DEFAULT_CONFIG.with_name("bws-token-status.json"))
LINUX_CREDENTIAL = Path("/etc/receipt-scraper/bws-token")


@contextmanager
def _rotation_lock():
    if sys.platform.startswith("linux"):
        import fcntl
        lock_path = LINUX_CREDENTIAL.with_name(".bws-rotation.lock")
        try:
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
        except BlockingIOError:
            raise ConnectionCheckError("Another BWS rotation is running.") from None
        return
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
    notifications = cfg.notifications
    if notifications.send_notifications:
        if notifications.email.to_email:
            get_secret(notifications.email.api_key_secret, Path(notifications.email.bws_config_file))
        if notifications.telegram.chat_id != "":
            get_secret(notifications.telegram.bot_token_secret, Path(notifications.telegram.bws_config_file))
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
        if result.returncode and isinstance(report.get("error"), str):
            # _check-runtime emits only our sanitized ConnectionCheckError text.
            raise ConnectionCheckError(report["error"])
        if result.returncode or report.get("runtime_access_valid") is not True:
            raise ValueError
    except ConnectionCheckError:
        raise
    except Exception:
        raise ConnectionCheckError("Replacement token verification failed. Check expiry, server region, and read access to every configured secret.") from None


def _write_status(expires_on):
    status = {
        "installed_on": date.today().isoformat(),
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expires_on": expires_on.isoformat(),
    }
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("linux"):
        STATUS_FILE.parent.chmod(0o755)
    temporary = STATUS_FILE.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        if sys.platform.startswith("linux"):
            temporary.chmod(0o644)
        temporary.replace(STATUS_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def replace_runtime_token(backend, replacement, expires_on, app_config):
    """The caller holds the rotation lock. Both token values stay in memory/CredMan."""
    if not isinstance(expires_on, date) or expires_on <= date.today():
        raise ConnectionCheckError("Enter a future recorded expiry date.")
    previous = backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT)
    if not previous:
        raise ConnectionCheckError("The existing runtime credential is missing. Configure it before rotation.")
    if not replacement.strip() or replacement == previous:
        raise ConnectionCheckError("Provide a newly created replacement token.")
    staged = False
    promoted = False
    phase = "storing the candidate in Windows Credential Manager"
    try:
        backend.set_password(CANDIDATE_TARGET, "candidate", replacement)
        staged = True
        phase = "checking candidate BWS access"
        _verify_fresh("candidate", app_config)
        if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != previous:
            raise ConnectionCheckError("The active token changed during verification. Rotation stopped before replacement.")
        phase = "updating the Windows runtime credential"
        backend.set_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT, replacement)
        promoted = True
        phase = "checking installed runtime BWS access"
        _verify_fresh("runtime", app_config)
        if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != replacement:
            raise ConnectionCheckError("The active credential changed during promotion.")
        phase = "recording the token expiry"
        _write_status(expires_on)
    except (Exception, KeyboardInterrupt) as exc:
        if promoted:
            try:
                if backend.get_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT) != replacement:
                    raise ConnectionCheckError("The active credential was changed by another operation. Its value was preserved; verify runtime access before revoking any token.")
                backend.set_password(CREDENTIAL_TARGET, CREDENTIAL_ACCOUNT, previous)
            except ConnectionCheckError:
                raise
            except Exception:
                raise ConnectionCheckError("Replacement verification failed and local rollback also failed. Restore a working runtime token using Set-BwsCredential.ps1.") from None
        detail = str(exc) if isinstance(exc, ConnectionCheckError) else type(exc).__name__
        raise ConnectionCheckError(f"Rotation failed while {phase}. The previous runtime token was retained or restored. {detail}") from None
    finally:
        if staged:
            try:
                backend.delete_password(CANDIDATE_TARGET, "candidate")
            except Exception:
                raise ConnectionCheckError(f"Candidate credential cleanup failed. Inspect runtime status and remove {CANDIDATE_TARGET} in Windows Credential Manager.") from None


def _verify_linux(source, app_config):
    # A new systemd invocation receives a fresh credential snapshot.
    command = ["systemd-run", "--quiet", "--wait", "--collect", "--pipe",
               "--uid=receipt-scraper", "--gid=receipt-scraper",
               "--property=WorkingDirectory=" + str(DEFAULT_CONFIG.parent.parent),
               "--property=LoadCredential=bws-token:" + str(source),
               sys.executable, "-m", "src.secrets", "_check-runtime",
               "--app-config", str(Path(app_config).resolve())]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if result.returncode or json.loads(result.stdout).get("runtime_access_valid") is not True:
            raise ValueError
    except Exception:
        raise ConnectionCheckError("Replacement verification failed in a fresh systemd invocation.") from None


def replace_linux_token(replacement, expires_on, app_config):
    if not isinstance(expires_on, date) or expires_on <= date.today():
        raise ConnectionCheckError("Enter a future recorded expiry date.")
    if not replacement.strip() or any(c.isspace() for c in replacement):
        raise ConnectionCheckError("Provide a valid replacement token.")
    source = LINUX_CREDENTIAL
    try:
        previous = source.read_bytes()
    except OSError:
        raise ConnectionCheckError("Existing Linux credential is inaccessible; run rotation as root.") from None
    if replacement.encode() == previous.strip():
        raise ConnectionCheckError("Provide a newly created replacement token.")
    candidate = None
    promoted = False
    try:
        fd, name = tempfile.mkstemp(prefix=".bws-candidate-", dir=source.parent)
        candidate = Path(name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(replacement.encode())
            handle.flush()
            os.fsync(handle.fileno())
        _verify_linux(candidate, app_config)
        if source.read_bytes() != previous:
            raise ConnectionCheckError("Active credential changed during verification.")
        os.replace(candidate, source)
        promoted = True
        _verify_linux(source, app_config)
        _write_status(expires_on)
    except (Exception, KeyboardInterrupt):
        if promoted:
            try:
                if source.read_bytes() != replacement.encode():
                    raise ConnectionCheckError("Active credential changed; preserve it and recover manually.")
                fd, name = tempfile.mkstemp(prefix=".bws-rollback-", dir=source.parent)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(previous)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, source)
            except Exception:
                raise ConnectionCheckError("Rollback failed or credential changed. Restore the previous credential manually before revoking any token.") from None
        raise ConnectionCheckError("Rotation failed; the previous credential was retained or restored. Check access and retry.") from None
    finally:
        if candidate:
            candidate.unlink(missing_ok=True)


def rotation_command():
    if sys.platform.startswith("linux"):
        return "cd /opt/receipt-scraper && sudo .venv/bin/python -m src.secrets rotate-token"
    return r".\.venv\Scripts\python.exe -m src.secrets rotate-token"


def rotate_interactively(app_config):
    if not sys.stdin.isatty() or not (sys.platform == "win32" or sys.platform.startswith("linux")):
        raise ConnectionCheckError("Run rotate-token in an interactive Windows or Linux terminal.")
    print("Create a replacement in Bitwarden under the existing runtime machine account.")
    print("Keep the previous token active until this command reports success.")
    with _rotation_lock():
        replacement = getpass.getpass("Replacement BWS token (hidden): ")
        default_expiry = date.today() + timedelta(days=60)
        raw_expiry = input(
            f"Expiry set in Bitwarden (YYYY-MM-DD) [{default_expiry.isoformat()}]: "
        ).strip()
        try:
            expires_on = date.fromisoformat(raw_expiry) if raw_expiry else default_expiry
            if expires_on <= date.today():
                raise ValueError
        except ValueError:
            raise ConnectionCheckError("Enter a future expiry date matching the Bitwarden token setting.") from None
        try:
            if sys.platform.startswith("linux"):
                replace_linux_token(replacement, expires_on, app_config)
            else:
                from keyring.backends.Windows import WinVaultKeyring

                backend = WinVaultKeyring()
                backend.persist = "local machine"  # Match Set-BwsCredential.ps1 across rotations.
                replace_runtime_token(backend, replacement, expires_on, app_config)
        finally:
            replacement = None
    print("Replacement verified and installed. Restart running receipt-scraper processes.")
    print("Revoke the previous token in Bitwarden only after verification succeeds.")
    print_status()


def recorded_expiry():
    try:
        status = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        expiry = date.fromisoformat(status["expires_on"])
        date.fromisoformat(status["installed_on"])
        datetime.fromisoformat(status["verified_at"])
        return expiry
    except (OSError, ValueError, KeyError, TypeError):
        return None


def rotation_notice():
    expiry = recorded_expiry()
    if expiry is None:
        heading = "BWS recorded expiry metadata is missing or invalid."
    else:
        days = (expiry - date.today()).days
        if days > 14:
            return None
        if days < 0:
            heading = f"BWS recorded token expiry passed {-days} days ago ({expiry.isoformat()}); days remaining: {days}."
        else:
            level = 1 if days <= 1 else 7 if days <= 7 else 14
            heading = f"BWS recorded token expiry is in {days} days ({expiry.isoformat()}); {level}-day warning."
    return (heading + "\nCreate a replacement token for this machine, keeping the old token active."
            + "\nRun: " + rotation_command()
            + "\nRevoke the old token only after replacement verification succeeds.")


def print_status():
    expiry = recorded_expiry()
    print(f"Recorded expiry: {expiry.isoformat()}." if expiry else "Recorded expiry metadata is missing or invalid.")
    notice = rotation_notice()
    if notice:
        print(notice)
