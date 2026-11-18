"""Local BWS diagnostics, credential rotation, and rotation schedule."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from .connection import ConnectionCheckError, DEFAULT_CONFIG, DEFAULT_GOOGLE_AUTH_CONFIG, check_connection, get_json_secret, credential_scope
from .google import GOOGLE_TOKEN_SECRET, get_google_client_config, credentials_from_token_info


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Bitwarden diagnostics and token rotation.")
    parser.add_argument("command", choices=["check", "_check", "check-google-client", "_check-google-client",
                                            "check-google-token", "_check-google-token", "rotate-token", "token-status", "_check-runtime"],
                        metavar="{check,check-google-client,check-google-token,rotate-token,token-status}")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--token-config", type=Path, default=DEFAULT_GOOGLE_AUTH_CONFIG)
    parser.add_argument("--credential-account", choices=["runtime", "candidate", "provisioning"], default="runtime", help=argparse.SUPPRESS)
    parser.add_argument("--app-config", type=Path, default=DEFAULT_CONFIG.with_name("config.yaml"))
    parser.add_argument("--compare-file", type=Path, help="Compare Google JSON in memory; display only match status.")
    args = parser.parse_args()

    if args.command in {"rotate-token", "token-status"}:
        from .rotation import print_status, rotate_interactively
        try:
            if args.command == "rotate-token":
                rotate_interactively(args.app_config)
            else:
                print_status()
        except (KeyboardInterrupt, EOFError):
            print("Token rotation cancelled.", file=sys.stderr)
            return 1
        except Exception as exc:
            message = str(exc) if isinstance(exc, ConnectionCheckError) else "Local token operation failed. Check credential and metadata permissions."
            print(message, file=sys.stderr)
            return 1
        return 0

    with credential_scope(args.credential_account):
        return _run_check(args)


def _run_check(args):

    if args.command.startswith("_"):
        # This process is already isolated by its caller's hard timeout.
        from . import connection
        connection._IN_WORKER = True
        try:
            if args.command == "_check-runtime":
                from .rotation import verify_runtime_access
                report = verify_runtime_access(args.app_config)
            elif args.command == "_check":
                report = check_connection(args.config)
            else:
                client_config = get_google_client_config(config_path=args.config)
                report = {"google_client_valid": True}
                if args.command == "_check-google-token":
                    client_info = client_config.get("installed", client_config.get("web"))
                    client_config = get_json_secret(GOOGLE_TOKEN_SECRET, args.token_config)
                    credentials_from_token_info(client_config, client_info)
                    report = {"google_token_valid": True}
                if args.compare_file:
                    try:
                        local_config = json.loads(args.compare_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        raise ConnectionCheckError("Could not read comparison file as JSON.") from None
                    if local_config != client_config:
                        raise ConnectionCheckError("BWS Google JSON does not match the local file.")
                    report["matches_file"] = True
        except ConnectionCheckError as exc:
            print(json.dumps({"error": str(exc)}))
            return 1
        print(json.dumps(report))
        return 0

    # Bound even a native SDK call that stalls. Never forward raw child output.
    try:
        command = [sys.executable, "-m", "src.secrets", "_" + args.command,
                   "--config", str(args.config.resolve()), "--token-config", str(args.token_config.resolve()),
                   "--credential-account", args.credential_account]
        if args.compare_file:
            command.extend(["--compare-file", str(args.compare_file.resolve())])
        result = subprocess.run(
            command,
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        print("BWS check timed out after 30 seconds.", file=sys.stderr)
        return 1
    try:
        report = json.loads(result.stdout)
        if result.returncode:
            # Worker errors originate from our sanitized ConnectionCheckError messages.
            message = report["error"]
            if not isinstance(message, str):
                raise ValueError
            print(message, file=sys.stderr)
            return 1
        if args.command in {"check-google-client", "check-google-token"}:
            report_key = "google_token_valid" if args.command == "check-google-token" else "google_client_valid"
            if report.get(report_key) is not True:
                raise ValueError
            if args.compare_file and report.get("matches_file") is not True:
                raise ValueError
            print("Google OAuth JSON retrieved from BWS and validated without contacting Google.")
            if args.compare_file:
                print("BWS JSON matches the local file. No credential values displayed.")
            return 0
        project_id = report["project_id"]
        names = report["secret_names"]
        if not isinstance(project_id, str) or not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        print("BWS check failed unexpectedly. Verify the installed SDK and keyring dependencies.", file=sys.stderr)
        return 1
    print(f"BWS connection OK. Read access confirmed for project {project_id}.")
    print(f"Secrets in this project: {len(names)}")
    for name in names:
        # JSON escaping prevents terminal control sequences in names.
        print("  " + json.dumps(name, ensure_ascii=True))
    print("No secret values displayed. No persistent BWS session cache created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
