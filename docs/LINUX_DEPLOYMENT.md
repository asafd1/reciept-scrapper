# Linux unattended deployment

The default target is the `scraper` alias in your local SSH configuration. SSH selects its hostname, user, and key automatically. The examples use `/opt/receipt-scraper` and a dedicated `receipt-scraper` account. On a new host, complete [provisioning](#provisioning) and check authentication before running setup.

## Deployment and setup

| Operation | Command | What it does |
| --- | --- | --- |
| Deploy from Windows | `./scripts/Deploy-Linux.ps1` | Copies application, configuration, and unit files and installs Python dependencies. |
| Set up on Linux | `receiptctl setup` | Installs or updates the scraper and dashboard services and the daily timer. Restarts the dashboard and activates the timer. |
| Deploy and set up from Windows | `./scripts/Deploy-Linux.ps1 --setup` | Deploys, then opens an SSH terminal to run setup with sudo. |
| Import on Linux | `receiptctl import` | Imports Drive bills from January 1 of this year through today. Use `--year YYYY` for one calendar year or `--all-years` to backfill across years. |
| Run now on Linux | `receiptctl run` | Collects Gmail receipts and enabled finance reports, refreshes SQLite from Drive, and sends the daily summary. |

For the first standalone setup, use the deployed script directly. Setup installs
`receiptctl` at `/usr/local/bin/receiptctl`:

```sh
sudo bash /opt/receipt-scraper/scripts/Setup-Linux.sh
```

Setup also installs English OCR support if needed. On an existing installation
it replaces the old generated scraper drop-in with the settings in the shipped
unit. The persistent timer can catch up after downtime when it starts.

On a new host, follow setup with `receiptctl run` to collect Gmail receipts and
populate the dashboard immediately. Use `receiptctl import` instead to populate it
from PDFs already in Drive. On an existing host, deploying with `--setup` and
running `receiptctl import` picks up newly uploaded PDFs immediately.

## Recurring bill dashboard

Setup reuses the address saved by previous dashboard setup runs. A fresh host
defaults to `127.0.0.1`. From another computer, run
`ssh -N -L 8088:127.0.0.1:8088 scraper` and open `http://127.0.0.1:8088/`.

For direct browser access on a trusted LAN, find the server's interface address
with `ip -br -4 addr show scope global`. Pass the address without its subnet
suffix as `receiptctl setup --bind LAN_IP`, or use
`./scripts/Deploy-Linux.ps1 --setup -BindAddress LAN_IP` from Windows.
Open `http://<server-lan-ip>:8088/`. Anyone who can reach the direct HTTP listener
can read the bills. For access outside a trusted network, keep the localhost bind
and use the SSH tunnel or an authenticated HTTPS reverse proxy.

The first run creates `/var/lib/receipt-scraper-bills/bills.sqlite3`. Reruns update
it in place and skip unchanged files. The daily scraper imports bills before
sending its email. It covers the current year and uses the largest vendor
`recurring_bill_days` setting to look back farther when needed for overdue
checks. For a manual backfill, `receiptctl import --year 2025` selects bills dated
from January 1 through December 31, 2025, and `receiptctl import --all-years`
scans across years. The Flask web service queries SQLite
read-only and renders each page on request. No generated report is needed.

Use `bill-report --offline --no-html --backup PATH` to make a database snapshot
and store it off the host. Omit `--no-html` if you also want a standalone report.

## Linux command shortcuts

Setup installs the command system-wide. If an older copy in `~/.local/bin`
appears first in `command -v receiptctl`, use `/usr/local/bin/receiptctl`.

| Command | Action |
| --- | --- |
| `receiptctl status` | Show the scraper, dashboard, and timer status. |
| `receiptctl logs` | Show the last 60 journal entries. Add `-f` to follow live. |
| `receiptctl run` | Collect Gmail receipts, import Drive bills, and send the summary. |
| `receiptctl import` | Import Drive bills from January 1 of this year through today. Use `--year YYYY` or `--all-years` to backfill. |
| `receiptctl restart-web` | Restart the dashboard web service. |

## Provisioning

On the host, install Python 3 with venv, pip, and Playwright's Chromium operating-system dependencies using the distribution's package manager. For Debian/Ubuntu, for example:

```sh
sudo apt update
sudo apt install python3 python3-venv python3-pip
sudo useradd --system --create-home --shell /usr/sbin/nologin receipt-scraper
sudo usermod -aG receipt-scraper "$(id -un)"
sudo install -d -m 2770 -o receipt-scraper -g receipt-scraper /opt/receipt-scraper
sudo install -d -o receipt-scraper -g receipt-scraper /opt/receipt-scraper/config /opt/receipt-scraper/logs
sudo install -d -m 0700 /etc/receipt-scraper
sudo -u receipt-scraper python3 -m venv /opt/receipt-scraper/.venv
```

Reconnect over SSH after the group change so the new session receives membership in `receipt-scraper`. Run `id -nG` and confirm that `receipt-scraper` appears before deploying. If it does not, run `sudo usermod -aG receipt-scraper "$(id -un)"` and reconnect again. Without this membership, deployment fails when it changes the temporary directory's group. The service account owns the application; routine deployment performs writes as that account. The group also permits the SSH login user to write to the top-level application directory and makes the private transfer directory accessible to the service account.

The deployment script copies the application, local `config/config.yaml`, `config/bws.json`, `config/bws-google-auth.json`, and vendor YAML from both config/vendors/ and config/finance_vendors/ to `/opt/receipt-scraper`. It overwrites those three server configuration files with the Windows copies; review them and the vendor YAML before deployment. It expects the standard paths shown above and permission to run commands as `receipt-scraper`. Provision the BWS runtime token separately.

To allow the current script to use `sudo -n`, connect as the SSH login user and create a sudoers file with the syntax-checked editor:

```sh
sudo visudo -f /etc/sudoers.d/receipt-scraper-deploy
```

Replace `DEPLOY_USER` with the SSH login username reported by `id -un`, then add this line, save, and exit:

```sudoers
DEPLOY_USER ALL=(receipt-scraper) NOPASSWD: ALL
```

Verify with `sudo -n -k -u receipt-scraper true && echo 'Service account access is available'`. This permits the SSH login user to run any command as `receipt-scraper`, but does not itself grant passwordless root access. It does allow the SSH login user to change the application and exercise the service account's access to its data and BWS-backed secrets. Verify root access separately with `sudo -n -k -u root true`; it should fail unless another rule grants passwordless root access. Remove the rule with `sudo rm /etc/sudoers.d/receipt-scraper-deploy` when it is no longer needed.

Before deploying, set `notifications.send_notifications` and configure at least one destination. Email needs a recipient, a verified Resend sender, and a Resend API key in BWS. Telegram needs a destination chat and a bot token in BWS. Preserve the existing Google OAuth client and authorized-user JSON in BWS. Runtime BWS access must be read-only for the configured projects. Google OAuth consent and BWS write operations remain explicit Windows provisioning steps outside the timer. See [run notifications](../README.md#run-notifications) for the YAML settings.

From Windows, deploy the application and configuration. This also installs the Python dependencies into the virtual environment as `receipt-scraper`:

```powershell
.\scripts\Deploy-Linux.ps1
```

The default invocation uses `ssh scraper` and `scp scraper:...`. Configure the alias in your local SSH config. Override it with `-HostAddress OTHER_ALIAS`, optionally adding `-SshUser USER` or `-PrivateKey PATH`. After deployment, install Chromium and its system dependencies on the host:

```sh
cd /opt/receipt-scraper
sudo .venv/bin/python -m playwright install-deps chromium
sudo -u receipt-scraper .venv/bin/python -m playwright install chromium
sudo -u receipt-scraper .venv/bin/python -m playwright --version
```

### Provision the Linux BWS token

1. In Bitwarden Secrets Manager, select or create a runtime machine account with **Can read** access to both BWS projects configured in `config/bws.json` and `config/bws-google-auth.json`. Create a separate access token for Linux, with an appropriate expiry. Copy the token when Bitwarden displays it; it is not the personal vault API key or the temporary write-capable provisioning token. Using a separate token lets you rotate Linux without revoking the Windows token.
2. Open an interactive SSH terminal as the SSH login user. Run the following command, enter your Linux sudo password if prompted, and then paste the token at the `BWS token:` prompt. **The pasted token will not be displayed.** Press Enter. Paste only the token, without quotes. The command atomically replaces the file with a root-owned, mode-0600 file; it does not put the token in shell history or command arguments.

   ```sh
   sudo python3 - <<'PY'
   import getpass
   import os
   import tempfile

   token = getpass.getpass('BWS token: ').strip()
   if not token or any(c.isspace() for c in token):
       raise SystemExit('Token must be nonempty and contain no whitespace.')
   directory = '/etc/receipt-scraper'
   fd, temporary = tempfile.mkstemp(prefix='.bws-token-', dir=directory)
   try:
       with os.fdopen(fd, 'w', encoding='utf-8') as output:
           output.write(token + '\n')
       os.replace(temporary, directory + '/bws-token')
   finally:
       if os.path.exists(temporary):
           os.unlink(temporary)
   print('Runtime credential installed.')
   PY
   ```

   If the prompt reports that input may be echoed, stop rather than paste; reconnect using an interactive terminal. Clear your clipboard afterwards. Do not send the token in chat or put it in a shell command, repository, or deployment archive.
3. Check the file's permissions without displaying its contents:

   ```sh
   sudo stat -c '%U %G %a %n' /etc/receipt-scraper/bws-token
   ```

   The output should show `root root 600` and the path. The parent directory was created with mode 0700 in the provisioning steps above.
4. After deployment and before setup, check authentication in a temporary systemd service with the same account and credential mechanism. This checks Gmail and Drive access without processing messages:

   ```sh
   sudo systemd-run --wait --pipe --collect \
     --property=User=receipt-scraper \
     --property=WorkingDirectory=/opt/receipt-scraper \
     --property=LoadCredential=bws-token:/etc/receipt-scraper/bws-token \
     /opt/receipt-scraper/.venv/bin/python -m src.main test-gmail
   ```

   Confirm both Gmail and Drive report success, then run setup. The normal service uses the same `LoadCredential` mechanism. Systemd supplies a private credential file and the BWS worker inherits its `CREDENTIALS_DIRECTORY` environment variable.

For rotation, create a new read-only Linux token with a future expiry and keep the old token active. Run:

```bash
cd /opt/receipt-scraper && sudo .venv/bin/python -m src.secrets rotate-token
```

Enter the token at the hidden prompt and the expiry selected in Bitwarden. The prompt defaults to 60 days from today; accept it only if it matches the token's actual expiry. The command stages the credential in a root-only file, checks it using a fresh systemd invocation, atomically installs it, and checks the installed credential in another fresh invocation without processing receipts or sending email. It restores the previous credential on failure. After success, revoke only the old Linux token; do not revoke one still used by Windows. Running services retain their existing credential snapshot until restarted. The root-owned credential source is `/etc/receipt-scraper/bws-token`; the non-secret recorded dates are in `/var/lib/receipt-scraper/bws-token-status.json` and must be readable by the service. A manually entered date is not verified by authentication. Startup warnings occur within 14 days or when metadata is missing; no reminders are sent while the app is stopped, and email cannot be guaranteed if BWS access fails.


The daily service is a oneshot. Systemd runs at most one instance of it at a time. Use `deploy --setup` to apply unit-file changes.

## Validation and rollout

After setup, use `receiptctl run` for a normal live run. For a supervised dry run or a one-message test, stop the timer first with `sudo systemctl stop receipt-scraper.timer`. The steps below use a temporary override to test the installed service's account, credential, working directory, and sandbox settings.

1. Validate the deployed configuration and check that the temporary override file does not already exist:

   ```sh
   cd /opt/receipt-scraper
   sudo -u receipt-scraper .venv/bin/python -m src.main validate-config
   sudo test ! -e /run/systemd/system/receipt-scraper.service.d/override.conf && echo 'No runtime override exists'
   ```

   If the second command does not print the confirmation, inspect the existing override and preserve it; do not overwrite or remove someone else's configuration. Authentication was checked in the previous section with `test-gmail`; confirm it reported both Gmail and Drive OK before continuing.

2. Create the dry-run override:

   ```sh
   sudo systemctl edit --runtime receipt-scraper.service
   ```

   Add these lines in the editable area above the comment marker, save, and exit. The empty `ExecStart=` clears the original command before replacing it.

   ```ini
   [Service]
   ExecStart=
   ExecStart=/opt/receipt-scraper/.venv/bin/python -m src.main process --unattended --dry-run --limit 1
   ```

   For nano, save with Ctrl+O, Enter, and exit with Ctrl+X. `systemctl edit` reloads the unit automatically. Confirm the override and start the service:

   ```sh
   systemctl cat receipt-scraper.service
   sudo systemctl start receipt-scraper.service
   sudo systemctl show receipt-scraper.service -p Result -p ExecMainCode -p ExecMainStatus
   sudo journalctl -u receipt-scraper.service -n 100 --no-pager
   ```

   Check that the effective override contains `--dry-run --limit 1`, `Result=success`, and `ExecMainStatus=0`. The journal should show the dry run. Check the configured recipient's inbox for its consolidated summary. This run reads at most one matching message and must not save a receipt or add a Gmail label. An empty batch cannot verify receipt extraction.

3. Change the same temporary override to a supervised live run:

   ```sh
   sudo systemctl edit --runtime receipt-scraper.service
   ```

   Replace its contents with:

   ```ini
   [Service]
   ExecStart=
   ExecStart=/opt/receipt-scraper/.venv/bin/python -m src.main process --unattended --limit 1
   ```

   Save and exit. This run can save a receipt to Drive and label a Gmail message. Confirm the override, then run and inspect it:

   ```sh
   systemctl cat receipt-scraper.service
   sudo systemctl start receipt-scraper.service
   sudo systemctl show receipt-scraper.service -p Result -p ExecMainCode -p ExecMainStatus
   sudo journalctl -u receipt-scraper.service -n 100 --no-pager
   ```

   Confirm `Result=success`, `ExecMainStatus=0`, and a new summary email. In Gmail, inspect the matched message and check its configured processed label; in Drive, inspect the saved receipt in the configured folder. A duplicate may already be in Drive and should be reported as such. An empty or unresolved batch does not establish that saving and labeling work: resolve the vendor or select an appropriate existing test message through the normal Gmail filters, then repeat the supervised run. Do not label an unresolved message manually just to pass this check.

4. Remove **only the runtime override created above**, reload systemd, and verify that the normal command is restored:

   ```sh
   sudo rm /run/systemd/system/receipt-scraper.service.d/override.conf
   sudo systemctl daemon-reload
   systemctl cat receipt-scraper.service
   ```

   Confirm the effective configuration has the normal `process --unattended` command. If a test failed, diagnose it before starting the timer again.

5. After all checks pass, start the daily timer and verify its next run:

```sh
sudo systemctl start receipt-scraper.timer
systemctl list-timers receipt-scraper.timer
```

For later changes, run `python -m src.main process` interactively on Windows. Approve discovery for unresolved vendors, then review or edit the AI-suggested issuer key and display name. Review the replay-verified YAML before deploying with `scripts/Deploy-Linux.ps1 -PrivateKey PATH`. Unresolved messages are left unlabelled for a later run.
