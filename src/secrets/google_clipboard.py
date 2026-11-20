"""Interactive Windows Google consent with a manual Bitwarden clipboard handoff."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow

from config.loader import load_config
from src.errors.diagnostics import safe_exception_detail
from src.gmail.client import SCOPES
from .connection import ConnectionCheckError, get_json_secret, load_settings
from .google import credentials_from_token_info, get_google_client_config, validate_google_client


def _clipboard(value: str, *, clear: bool = False) -> None:
    # Pass secrets via stdin, never command-line arguments or console output.
    # Clear only our own value so another clipboard copy is left alone.
    command = "$value = [Console]::In.ReadToEnd(); "
    if clear:
        command += "if ((Get-Clipboard -Raw) -ceq $value) { Set-Clipboard -Value '' }"
    else:
        command += "Set-Clipboard -Value $value"
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-Command',
         "$ErrorActionPreference = 'Stop'; " + command],
        input=value, text=True, encoding='utf-8', capture_output=True, timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if result.returncode:
        raise ConnectionCheckError('Windows clipboard access failed. Close applications locking the clipboard and retry.')


def _read_clipboard() -> str:
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-Command',
         "$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); [Console]::Write((Get-Clipboard -Raw))"],
        text=True, encoding='utf-8', capture_output=True, timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if result.returncode:
        raise ConnectionCheckError('Could not read the Windows clipboard. Copy the secret value and retry.')
    return result.stdout


def _show_vault_url(region: str) -> None:
    vault = 'https://vault.bitwarden.eu' if region == 'eu' else 'https://vault.bitwarden.com'
    print(f'Bitwarden vault: {vault}')


def _manual_client(secret_name: str, config_path: Path) -> dict:
    region, project_id = load_settings(config_path)
    print('Continue without a Bitwarden machine token: copy the existing Google client from the vault.')
    print(f'In Secrets Manager project {project_id}, copy the VALUE of {secret_name}.')
    print('Do not edit this client secret. It is different from the authorization secret updated later.')
    print('The copied client JSON is read into memory only; remove its entry from Win+V history afterwards.')
    _show_vault_url(region)
    while True:
        answer = input('\nCopy the Google client JSON, then press Enter (or Q to cancel): ')
        if answer.strip().lower() == 'q':
            raise KeyboardInterrupt
        raw = _read_clipboard()
        try:
            client = json.loads(raw)
            validate_google_client(client)
        except (ValueError, TypeError, ConnectionCheckError):
            print('Clipboard is not valid Google OAuth client JSON. Copy the entire secret value, then retry.')
            continue
        _clipboard(raw, clear=True)
        return client


def renew(config: str) -> bool:
    cfg = load_config(config)
    gmail = cfg.gmail
    print('Google authorization renewal (no Bitwarden write token needed).')
    print('Reading the Google client using your existing read-only Bitwarden credential...')
    manual = False
    try:
        client_config = get_google_client_config(gmail.credentials_secret, Path(gmail.bws_config_file))
    except ConnectionCheckError as exc:
        print(f'Automatic Bitwarden read unavailable: {exc}')
        client_config = _manual_client(gmail.credentials_secret, Path(gmail.bws_config_file))
        manual = True
    client_info = client_config.get('installed', client_config.get('web'))
    region, project_id = load_settings(Path(gmail.token_bws_config_file))
    print('Opening Google sign-in. Choose the account used by the receipt scraper and allow the requested access.')
    flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
    creds = flow.run_local_server(
        port=0, prompt='consent', access_type='offline', timeout_seconds=300,
        authorization_prompt_message=None,
        success_message='Google authorization received. Return to the renewal utility to update Bitwarden.',
    )
    # Export only durable authorization. Omitting access token and expiry forces
    # the next app invocation to refresh with the new durable token.
    payload = {
        'type': 'authorized_user', 'client_id': client_info['client_id'],
        'refresh_token': creds.refresh_token, 'scopes': SCOPES,
    }
    credentials_from_token_info(payload, client_info, SCOPES)
    value = json.dumps(payload, indent=2)
    try:
        _clipboard(value)
        print('\nAuthorization JSON copied to your clipboard.')
        print(f'In Bitwarden Secrets Manager, open project {project_id}.')
        print(f'Edit {gmail.token_secret}: replace its entire VALUE with Ctrl+V, then Save.')
        print('Remove the authorization JSON from your clipboard after saving. This utility clears its copy when you finish.')
        print('If Windows clipboard history or sync is enabled, also remove this entry from Win+V history.')
        _show_vault_url(region)
        while True:
            answer = input('\nAfter saving in Bitwarden, press Enter to verify (or Q to cancel): ')
            if answer.strip().lower() == 'q':
                print('Verification cancelled. Bitwarden may still contain the previous authorization.')
                return False
            if manual:
                # The user confirms the UI save. Test the new token with Google,
                # but never claim a BWS readback when machine access is unavailable.
                saved = payload
            else:
                try:
                    saved = get_json_secret(gmail.token_secret, Path(gmail.token_bws_config_file))
                except ConnectionCheckError as exc:
                    print(f'Could not verify the saved value: {exc}')
                    print('Your new authorization is still on the clipboard. Fix Bitwarden read access, then retry.')
                    continue
            if any(saved.get(key) != payload[key] for key in ('client_id', 'refresh_token')):
                print('Bitwarden does not contain the new authorization yet. Paste into the secret value and Save, then retry.')
                continue
            verified = credentials_from_token_info(saved, client_info, SCOPES)
            verified.refresh(Request())
            if manual:
                print('Verified: Google accepted the new refresh token. Bitwarden save was confirmed by you; automatic vault verification was unavailable.')
            else:
                print('Verified: Bitwarden contains the new authorization and Google accepted its refresh token.')
            print('The server will use it on the next run. You can rerun the remote job now.')
            return True
    finally:
        try:
            _clipboard(value, clear=True)
            print('Clipboard cleanup complete (unrelated clipboard content is preserved).')
        except Exception:
            print('Could not clear the clipboard automatically. Clear it now and remove any Win+V history entry.')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config/config.yaml')
    args = parser.parse_args()
    if sys.platform != 'win32':
        print('Run this utility from an interactive Windows terminal.', file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        print('Run scripts/Renew-GoogleAuthorization.cmd interactively to complete sign-in and saving.', file=sys.stderr)
        return 1
    try:
        verified = renew(args.config)
    except (KeyboardInterrupt, EOFError):
        print('\nRenewal cancelled. Rerun the utility when ready.')
        return 1
    except ConnectionCheckError as exc:
        print(f'Renewal failed: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        print(f'Renewal failed: {safe_exception_detail(exc)}', file=sys.stderr)
        return 1
    return 0 if verified else 1


if __name__ == '__main__':
    raise SystemExit(main())
