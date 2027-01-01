# Receipt scraper

Download receipts from Gmail to Google Drive using reusable vendor recipes.
Normal processing uses attachments and deterministic scripts. When extraction
fails, the CLI pauses for approval to use AI and Playwright to learn or repair a
vendor recipe, verifies it in a fresh session, saves it, and resumes the current
message.

## Recurring bill dashboard

Run `python -m src.main bill-report --no-html` after installing the requirements. It reads
the configured receipts folder and imports recognized Ituran, Cellcom, IEC,
Mei Avivim, Bezeq, Tel Aviv Arnona, Icon Fitness, and 019 Mobile PDFs into
`bill-data/bills.sqlite3`. Start the dashboard with `python -m src.bill_web` and
open `http://127.0.0.1:8088/`. Its four pages read SQLite on each request. Bill
history supports vendor and date filters, shows 50 rows per page, and opens
source PDFs in a new tab. The importer creates the database if needed and
updates it in place on later runs. Drive imports default to January 1 through
today and skip other top-level year folders. Existing history stays in SQLite.
Use `bill-report --no-html --year 2025` to import one calendar year, or
`bill-report --no-html --all-years` to import across all years.

Reruns skip unchanged Drive files and collapse identical PDFs. The report keeps
invoice totals, amounts due, and recorded payments separate. It excludes payment
receipts and amounts due without a separate billed total from the monthly billed
sum. Review flags include ambiguous extractions, possible duplicate invoices,
and changes of any size for Ituran and Icon Fitness, at least 20% for telecom
bills, and at least 35% per billing day for IEC, Mei Avivim and Arnona. Bezeq
annual summaries appear in the document history without adding to monthly totals.
For a standalone HTML export from the existing database, run `python -m src.main
bill-report --offline`. Both commands accept `--data-dir`.

Icon Fitness scans use local OCR. Put Tesseract's `eng.traineddata` in the
`tessdata` subfolder of the data directory or set `TESSDATA_PREFIX` to an existing
Tesseract language data directory. Scans awaiting OCR are retried on the next
Drive import.

Use `--backup PATH` with a new dated filename to create a consistent SQLite
snapshot. Copy snapshots to another device. To verify a restore, put a snapshot
named `bills.sqlite3` in an empty directory and run
`python -m src.main bill-report --offline --data-dir PATH`. The HTML contains
private bill amounts and Drive links, so store and share it accordingly.

For scheduled imports and the live web service on Linux, see the
[dashboard setup](docs/LINUX_DEPLOYMENT.md#recurring-bill-dashboard).

The unattended run refreshes the dashboard database before sending its daily
email. Mei Avivim and Tel Aviv Arnona warn when the latest dated bill is more
than 75 days old, or when a current bill is missing its property number,
reference, issue date, billing period, or amount. Set `recurring_bill_days` in a
vendor's YAML to enable these checks for that vendor. The longest configured
threshold also extends the unattended Drive import window when it reaches back
farther than January 1. Existing `notifications.recurring_bill_days` maps still
take precedence, including an empty map. To migrate, copy the configured values
to the vendor YAML files, omit the field for vendors without checks, and remove
the old map.
Outside the Linux dashboard service, set `BILL_DATA_DIR` to the dashboard data
directory to enable the same checks during an unattended run.

## Linux command shortcuts

Deploy files from Windows with `./scripts/Deploy-Linux.ps1`. Add `--setup`
to install or update the services and timer immediately afterward. See the
[Linux deployment guide](docs/LINUX_DEPLOYMENT.md#deployment-and-setup).

| Command | Action |
| --- | --- |
| `receiptctl setup` | Install or update the services and daily timer. |
| `receiptctl status` | Show scraper and dashboard status and the next scheduled run. |
| `receiptctl logs` | Show recent scraper and dashboard logs. Add `-f` to follow live. |
| `receiptctl run` | Collect receipts and enabled finance reports, import Drive bills, and send the daily summary. |
| `receiptctl import` | Import Drive bills from January 1 of this year through today. |
| `receiptctl import --year 2025` | Import Drive bills dated in 2025. |
| `receiptctl import --all-years` | Backfill or refresh older bills. |
| `receiptctl restart-web` | Restart the dashboard web service. |

## Prerequisites

- Python 3.11 or later with `venv` and `pip`. The local setup below uses Windows
  PowerShell. For a Linux host, see the [Linux deployment guide](docs/LINUX_DEPLOYMENT.md).
- A Google account with access to the Gmail inbox to scan and permission to write
  to the destination Drive folder. You also need a Google Cloud project with the
  Gmail and Drive APIs enabled and a Desktop OAuth client for browser consent.
- Bitwarden Secrets Manager with one project for the Google OAuth client and a
  separate project for the Google user authorization. The runtime machine account
  needs read access to both projects.
- For AI-assisted vendor discovery or repair, the Codex CLI signed in with ChatGPT
  and Playwright's Chromium browser. The setup below installs Chromium.

## Before You Begin

1. Choose a Drive folder for receipts and copy its ID from the folder URL. Decide
   which Gmail senders or search filters the scraper should use for the first run.
2. Follow [Bitwarden Secrets Manager setup](#bitwarden-secrets-manager-setup) to
   create the two projects and issue a runtime access token.
3. Follow [Setup (PowerShell)](#setup-powershell) to install dependencies and copy
   the example configs. Before running `process`, save the runtime token and
   complete [Google authorization](#renewing-google-authorization) to populate
   `GOOGLE_OAUTH_AUTHORIZED_USER_JSON` in the authorization project.

### Bitwarden Secrets Manager setup

1. Sign in to the Bitwarden web vault, create or select an organization with
   Secrets Manager enabled, and open **Secrets Manager** from the product
   switcher. Your Bitwarden user needs permission to create or manage the
   projects and edit the authorization secret. [Bitwarden signup guide](https://bitwarden.com/help/sign-up-for-secrets-manager/)
2. Use **New → Project** to create two projects. The names below are examples.
   Use **New → Secret** to add each secret to the indicated project. [Bitwarden quick start](https://bitwarden.com/help/secrets-manager-quick-start/)

   | Example project name | Local config file | Secrets |
   | --- | --- | --- |
   | `receipt-scraper` | `config/bws.json` | `GOOGLE_OAUTH_CLIENT_JSON` with the full downloaded Desktop OAuth client JSON. Add `RESEND_API_KEY` or `TELEGRAM_BOT_TOKEN` here if you enable those [notifications](#run-notifications). |
   | `receipt-scraper-google-auth` | `config/bws-google-auth.json` | `GOOGLE_OAUTH_AUTHORIZED_USER_JSON`. For a new secret, enter `{}` as a temporary value. Replace it with the full JSON generated by [Google authorization](#renewing-google-authorization) before running the scraper. |

3. Use **New → Machine account** to create a runtime account, for example
   `receipt-scraper-runtime`. Open its **Projects** tab, add both projects, and
   grant **Can read** on each. Copy the project IDs from the machine account's
   **Config** tab. When you copy the example configs during setup, set each
   `project_id` to the matching ID and `region` to `us` or `eu` for your Bitwarden
   vault. [Bitwarden machine accounts](https://bitwarden.com/help/machine-accounts/)
4. In the machine account's **Access tokens** tab, create a named token with an
   expiry for each host running the scraper. Copy each token when it is shown.
   On Windows, save it under the Windows user that runs the scraper using
   [local Bitwarden token setup](#local-bitwarden-token-setup). For a Linux server,
   provision its own token using the [Linux deployment guide](docs/LINUX_DEPLOYMENT.md#provision-the-linux-bws-token).
   Hosts authenticate with these tokens, so no Bitwarden device registration is
   required. [Bitwarden access tokens](https://bitwarden.com/help/access-tokens/)

## Setup (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\.playwright"
python -m playwright install chromium
```

Set `PLAYWRIGHT_BROWSERS_PATH` in each new terminal when using this workspace-local
browser installation. Alternatively omit it both during install and at runtime to
use Playwright's default browser cache.

For a new checkout, copy the example files once:

```powershell
Copy-Item config/config.example.yaml config/config.yaml
Copy-Item config/bws.example.json config/bws.json
Copy-Item config/bws-google-auth.example.json config/bws-google-auth.json
```

Fill in your Drive folder ID and BWS project IDs, and optionally enable error
notifications with your recipient and verified sender addresses. These runtime
configuration files are ignored by Git. Keep the example files sanitized when
updating configuration defaults.

Configure receipt search filters and the destination Drive folder in
`config/config.yaml`. Google OAuth client configuration is read from the
`GOOGLE_OAUTH_CLIENT_JSON` secret in the BWS project configured in `config/bws.json`.
Its value is the complete Google client JSON document. The app requires the BWS
token in Windows Credential Manager and does not fall back to `credentials.json`.
Google user authorization is read from `GOOGLE_OAUTH_AUTHORIZED_USER_JSON` in
the separate project configured in `config/bws-google-auth.json`. The runtime
machine account needs **Can read** access to both projects. Normal runs refresh
short-lived access tokens only in memory and never create local token JSON files
or write secrets to BWS.

Discovery uses Codex CLI signed in with your existing ChatGPT subscription.
Install a current Codex CLI if needed, then sign in once:

```powershell
codex login
codex login status  # Must report: Logged in using ChatGPT
python -m src.main validate-config
python -m src.main process --limit 20
```

No OpenAI API key is required. Discovery requires a ChatGPT login and does not
fall back to API-key billing. Codex subscription usage limits apply. Leave
`discovery.model` blank to inherit your Codex model preference, or specify an available
Codex model. `discovery.reasoning_effort` defaults to `null`, which inherits
`model_reasoning_effort` from `$CODEX_HOME/config.toml` (normally `~/.codex/config.toml`),
including its selected profile. Set it explicitly to override that preference.
When no preference exists, the CLI default applies. Only model and effort are
imported; user tools, hooks, providers and instructions remain isolated. Discovery
logs the effective model and effort reported by the CLI without storing its raw output.
`discovery.codex_command` can be a full executable path if `codex`
is not on PATH. `discovery.codex_timeout` (default 180 seconds) limits each
planning call; `discovery.timeout` limits browser/receipt requests separately.
Known vendor scripts do not invoke Codex or need a Codex login.
Explicit Google reauthorization opens a visible consent window; normal processing
requires existing BWS authorization. Receipt discovery uses headless Chromium by
default.

## Commands and approval

### Local Bitwarden token setup

The first BWS migration step stores the machine-account access token in Windows
Credential Manager for the current Windows user. Run in an interactive PowerShell
terminal from this project folder:

```powershell
.\scripts\Set-BwsCredential.ps1
```

Paste the token only into the hidden prompt, then clear it from your clipboard.
The script creates or replaces the generic credential `receipt-scraper/bws/windows-runtime`
with account name `runtime` and Local machine persistence. It uses the native Windows
credential API and does not require Python or store the token in a file or environment variable.

Check that the local entry exists without displaying its value:

```powershell
.\scripts\Set-BwsCredential.ps1 -Check
```

The non-secret server region and project ID are configured in `config/bws.json`.
After installing requirements, check BWS authentication and project read access:

```powershell
.\.venv\Scripts\python.exe -m src.secrets check
```

This check lists secret names only, has a 30-second timeout, and creates no
persistent BWS authentication cache. It uses the Windows Credential Manager entry
directly; no `BWS_ACCESS_TOKEN` environment variable is needed. Use the same
Windows account that saved the token. If PowerShell blocks the setup script,
run it in a one-off process without changing the persistent execution policy:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\Set-BwsCredential.ps1
```

### Rotating the runtime BWS token

Create a replacement token in Bitwarden for the existing read-only machine account and select a future expiry. Keep the old token active. On Windows, run in an interactive PowerShell terminal:

```powershell
.\.venv\Scripts\python.exe -m src.secrets rotate-token
```

Paste the token at the hidden prompt and enter the expiry date selected in Bitwarden. The prompt defaults to 60 days from today; accept it only if it matches the token's actual expiry. Once verification succeeds, revoke the old token and restart running app processes. The command stages and verifies the replacement, verifies it again after installation, and restores the old credential on failure. It checks both Google secrets and the notification key when enabled.

Windows stores the token in Credential Manager and records the entered expiry, installation date, and verification time in the ignored `config/bws-token-status.json`. Check it with `python -m src.secrets token-status`. The recorded expiry is manually entered; authentication does not validate the date. Startup warns at 14, 7, and 1 day and after expiry. Missing or invalid metadata also produces a warning. Recorded expiry never prevents processing. Unattended warnings appear in the normal summary email. There are no reminders while the application is not running, and email after BWS authentication fails is not guaranteed because the notification key is also stored in BWS. See [Linux deployment](docs/LINUX_DEPLOYMENT.md) for Linux rotation.

Bitwarden states that existing authenticated sessions may continue for up to an
hour after token revocation. Restarting app processes drops their in-memory
sessions. [Bitwarden access token documentation](https://bitwarden.com/help/access-tokens/)

Validate Google client configuration without displaying it or contacting Google:

```powershell
.\.venv\Scripts\python.exe -m src.secrets check-google-client
```

Validate Google user authorization without displaying it or contacting Google:

```powershell
.\.venv\Scripts\python.exe -m src.secrets check-google-token
```

Google authentication loads both secrets from BWS on each run. Missing secrets,
revoked Google authorization, or a replaced durable refresh token stop processing
without silently using local files or opening browser consent.

Unattended startup/run failures include the exception type and allowlisted OAuth
error codes, fixed explanations, or Google API HTTP status in logs and summary
emails. Raw exception messages, response bodies, URLs, and tracebacks remain
withheld. Unrecognized errors report their type without their message.

### Renewing Google authorization

On Windows, double-click `scripts/Renew-GoogleAuthorization.cmd`, or run:

```powershell
.\scripts\Renew-GoogleAuthorization.ps1
```

The utility reads the Google OAuth client using the existing read-only BWS
credential and opens Google sign-in. If BWS access is unavailable, it shows the
vault URL and asks you to copy the existing `GOOGLE_OAUTH_CLIENT_JSON` secret value;
the client is read from the clipboard into memory and its clipboard copy is
cleared. This fallback needs no BWS machine token. After consent, it copies the complete
authorization JSON to the clipboard and shows the Bitwarden vault URL. In Secrets
Manager, replace the **value** of `GOOGLE_OAUTH_AUTHORIZED_USER_JSON` in the project
shown by the utility, then Save and press Enter in the utility. It reads the
secret back and tests its refresh token with Google, without processing receipts.
In the manual-client fallback, it tests the new token with Google and relies on
your confirmation that you saved it in Bitwarden; automatic vault readback is
unavailable. It states this distinction in its completion message.
The server uses the new authorization on its next run; no deployment is needed.

No temporary BWS machine account or write token is needed. The utility does not
print tokens or write credential files. On completion or cancellation, it clears
the clipboard if it still contains the copied authorization. If clipboard history
or sync is enabled, remove the entry from Windows **Win+V** history too. If you
close the window before cleanup, clear the clipboard yourself after updating BWS.
Use `-Config PATH` to select another application configuration.

If the Google OAuth app is External/Testing, move it to In production before
renewing to avoid the seven-day refresh-token expiry for Gmail/Drive scopes.
See [Google's refresh-token expiration rules](https://developers.google.com/identity/protocols/oauth2#expiration).

For an automatic BWS write instead of pasting in the UI, the existing provisioning
workflow remains available:

1. In Bitwarden, create a temporary machine account with **Can read, write** access
   to `receipt-scraper-local-google-auth` only. Leave the runtime account read-only.
2. Generate a short-lived access token for that temporary account. Save it through
   the hidden prompt of the following command; do not pass its value as an argument:

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\Set-BwsCredential.ps1 -Provisioning
   ```

   This uses a separate Credential Manager target,
   `receipt-scraper/bws/local/provisioning`, with account name `provisioning`.
3. Run explicit authorization and complete the Google browser window:

   ```powershell
   .\.venv\Scripts\python.exe -m src.main authorize-google
   ```

4. After success, revoke the temporary token in the Bitwarden UI and remove the
   temporary machine account if it is no longer needed.

The command authenticates the writer before opening consent, updates only the
existing authorization secret, reads it back to verify the saved value, then
removes the local provisioning credential. It omits `client_secret` from the
authorization JSON; that value remains in the client-configuration secret.
It performs no inbox reads or Drive operations. If saving fails, it reports
failure and retains the temporary credential for retry; revoke it after finishing
or abandoning the operation. No plaintext recovery file is written.

`config/token.json` was retired after comparison with BWS and a successful live
Google refresh. The user confirmed `config/token_.json` was an obsolete backup
and removed it. No Google credential or token JSON files remain in `config/`.
See [the migration plan](docs/BWS_MIGRATION_PLAN.md) for the remaining work.

### Run notifications

Set `notifications.send_notifications` to `true` and configure Resend email,
Telegram, or both.

Set the destinations and BWS secret names in `config/config.yaml`.

```yaml
notifications:
  send_notifications: true
  email:
    to_email: 'you@example.com'
    from_email: 'Receipts <alerts@your-verified-domain.com>'
    api_key_secret: RESEND_API_KEY
    bws_config_file: bws.json
    timeout: 30
  telegram:
    chat_id: 123456789
    bot_token_secret: TELEGRAM_BOT_TOKEN
    bws_config_file: bws.json
    timeout: 30
```

For email, use a sender domain verified in Resend and store the API key as
`RESEND_API_KEY` in BWS. Leave `notifications.email.to_email` blank to disable
email. [Resend email API](https://resend.com/docs/api-reference/emails/send-email)

For Telegram, create a bot with BotFather, start the bot in a private chat or give
it permission to post in the destination group or channel, and store its token
as `TELEGRAM_BOT_TOKEN` in BWS. Set `chat_id` to the numeric chat ID or an
`"@channel_username"`. After messaging the bot, you can read the ID from
`message.chat.id` in a `getUpdates` response. Leave `chat_id` blank to disable
Telegram. [Telegram bot tutorial](https://core.telegram.org/bots/tutorial) · [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

Each BWS config path is relative to the application YAML. Give the runtime
account read access to the configured secrets. Each channel logs its own
failures, and the run counts notification delivery as successful when at least
one provider accepts the summary. Dry runs skip notifications.

Set `skip_failed_emails` and `max_consecutive_errors` in the top-level
`error_handling` section.

Summaries include Gmail date filters, scanned messages, saved files, duplicates,
and failures. When applicable, tables list saved files with Drive links and messages
that need discovery. Received dates use Gmail timestamps in UTC when available;
otherwise the email Date header is shown. Date filters are reported as used.
Telegram shows the search range, saved receipt count, and any errors. When
unresolved receipts or new senders need review, the [copy button](https://core.telegram.org/bots/api#copytextbutton)
copies `python -m src.main process`.

### Processing commands

The Gmail search uses the configured subject keywords and label filters. Only
addresses or domains in `email.include_senders` are processed. A blacklist entry
blocks its domain, including addresses explicitly allowed at that domain. An
explicit inclusion on a narrower subdomain still applies. Explicitly included labels
provide an alternative to the general subject and label filters and still require an
approved sender.

Interactive manual runs search separately for unknown senders and offer to include,
exclude, or skip each sender domain. Decisions are saved to the selected configuration,
including during dry runs. Newly included messages are processed in that run.
Declining discovery offers to add the sender's domain to `email.exclude_senders`.
Unattended and noninteractive runs process approved senders only. Each unattended
notification lists matching unknown domains under **New Senders**, with a message
count and the latest subject and received date. Skipped and unreviewed domains
appear again while they match the review search and its run limit. An excluded parent
domain prevents its subdomains from appearing in review; add an approved subdomain
to the whitelist directly. Matching messages still need a PDF attachment or vendor flow.

```powershell
.\.venv\Scripts\python.exe -m src.main process                # Prompt on unknown/broken vendors
.\.venv\Scripts\python.exe -m src.main process --no-discovery # Leave unresolved vendors for later
.\.venv\Scripts\python.exe -m src.main process --dry-run      # Report without uploads or discovery
```

The regular run handles up to 50 matching threads by default. For unknown or broken
vendors without attachments, it asks permission to send email and browser context
to Codex and inspect links on the listed hosts. AI discovers a reusable download
recipe and suggests the issuer's key, display name, and matching pattern. Review
and optionally edit the key and name before approving. The recipe is saved only
when a fresh replay downloads a valid PDF, then the same message is processed.
Repairs use the existing identity as the starting point.

Declined or failed discoveries leave messages unlabelled and continue the batch.
Unattended runs never prompt or discover; run `python -m src.main process`
interactively to resolve the messages listed in their summary. Discovery logs
step outcomes and categorized failures without email bodies or signed URLs.

Processing first tries allowed attachments, then a matching vendor flow.
Unknown or broken flows enter discovery. Upload/storage failures use the
existing error handling rather than triggering vendor learning. Gmail searches
individual messages, and only a successfully processed message receives the
processed label; duplicates count as
completed. Unresolved messages remain eligible on the next run. The run limit
applies to matching messages. Dry-run still reads Gmail and downloads known
receipts for inspection; it does not run discovery.

## Drive organization and receipt names

The configured `drive.base_folder_id` points to the `חשבוניות` root. New downloads
are organized as:

```text
חשבוניות/
  2026/
    ארנונה תל אביב/
      ארנונה תל אביב_2026_11.pdf
```

All extraction paths use the same naming and storage rules. Vendor YAML supports
`display_name` for the folder/filename name and `match.senders` aliases for
different addresses belonging to one vendor. Without a matching vendor, attachment
receipts use the sender's domain. Hebrew names are preserved, and path separators
are removed. The default naming template is `{VENDOR}_{YYYY}_{MM}.pdf`.

For a vendor that sends PDF attachments, a config can contain only identification
and naming settings; it does not need a browser or download flow. For example:

```yaml
version: 1
id: lobby99
name: Lobby 99
display_name: לובי 99
match:
  senders:
    - outgoing@out.cardcom.co.il
  subject_pattern: לובי 99
```

Use a subject or body pattern when a sending address is shared by several
organizations. If a matching message has no attachment or usable inline rule,
the normal approval-based discovery process can add a flow to this config.
Changes apply to future processing; existing Drive files are not moved.

Vendors may opt in to unmatched-sender alerts with `identity_domains`, a list
of domains they control. The domain and its subdomains are checked against
otherwise unmatched messages already selected for processing. Alerts appear
in logs and configured summary notifications, grouped by vendor and sender.
They do not change vendor selection or run a download flow. Do not list shared
receipt-platform domains. This does not expand the Gmail search or revisit
already processed messages.

The receipt's issue date determines both folder year and filename month. The app
uses extractor metadata, then vendor metadata rules, then explicitly labelled
issue dates in the first five PDF pages. It does not use a due date, billing period,
or PDF creation timestamp. Unreadable/scanned PDFs or documents with no recognizable
issue date fall back to the email date; dry-run output reports the chosen source.
There is no OCR or AI call for document dates. If neither date is available, the
file is reported as a failure instead of being filed under today's date.

Vendor-specific metadata examples:

```yaml
display_name: ארנונה תל אביב
document_type: bill  # Optional: bill, invoice, receipt, or other.
metadata:
  source: pdf  # Or body for email HTML/text.
  issue_date_pattern: 'Issue date:\s*(\d{2}/\d{2}/\d{4})'
  issue_date_format: '%d/%m/%Y'
  document_number_pattern: 'Document number:\s*([A-Za-z0-9-]+)'
```

Flows can also extract variables named `issue_date` and `document_number`.
Issue dates should use ISO `YYYY-MM-DD` (common day/month/year formats are also
accepted). For shared invoice platforms, `display_name` and `vendor_key` may use
flow variables, e.g. `{subdomain}` and `digitalnow.{subdomain}`. This keeps different
issuers in different folders. Repairs preserve existing organization settings.

A filename collision never causes a different receipt to be discarded. The first
document keeps `vendor_yyyy_mm.pdf`; later documents use a document-number suffix,
or a short content hash when no number is available. A configured document type
is included in the collision suffix, e.g. `vendor_2026_11_receipt_1234.pdf`.
Further collisions receive a stable hash/counter suffix.

With `processing.duplicate_check` enabled, uploaded files carry private Drive
`appProperties` recording hashed Gmail source identity, SHA-256 content hash,
vendor identity, configured root, and date provenance. A matching source or content
hash under the same vendor/root skips a repeat even if its filename changed.
Existing identical files within a vendor folder can also be recognized through
Drive's MD5 checksum. Lookup failures stop that save rather than assuming the
file is new. Dry-run performs no Drive writes and previews the base path; a live
collision may add a suffix. Existing files are not moved or renamed by this change.

## Vendor recipes

Each vendor has its own YAML file under `config/vendors/`. The directory is
relative to the application config file. Name files and IDs after the issuer,
and restrict matches for shared receipt platforms to the intended vendor.

Vendor files are ignored by Git by default, including newly discovered recipes.
This keeps personal service providers, donations, and receipt-specific details
local. To start a recipe manually, copy `config/vendors/example.yaml.example`
to `config/vendors/<vendor-id>.yaml` and edit its identity and matching rules.
The app loads `.yaml` and `.yml` files in that directory.

To share a reusable recipe, first review its name, matching patterns, URLs,
headers, and selectors for personal data, customer identifiers, credentials,
and sample receipt links. Then add an explicit exception such as
`!/config/vendors/example-vendor.yaml` below the vendor ignore rule in
`.gitignore`. Personal vendor recipes should stay ignored.

Example for a direct receipt URL:

```yaml
version: 1
id: example
name: Example receipts
match:
  senders: ['billing@example.com']
allowed_hosts: ['receipts.example.com']
steps:
  - action: extract
    source: body
    pattern: '(https://receipts\.example\.com/invoice/[^"\s<>]+)'
    target: receipt_url
  - action: request
    value: '{receipt_url}'
timeout: 30
```

Sender entries match exact addresses or `@domain.com` suffixes with the `@`
boundary. Sender alternatives use OR; sender, subject regex, and body regex
conditions use AND. Ambiguous matching recipes are reported as errors.

Supported actions:

| Action | Configuration | Behavior |
| --- | --- | --- |
| `extract` | `source`, `pattern`, `group`, `target`, `decode_base64` | Extract a runtime value, optionally decoding Base64 |
| `template` | `value`, `target` | Construct a variable using `{name}` placeholders |
| `request` | `value`, optional `headers` | GET a PDF or JSON-wrapped PDF; use browser cookies when a browser is open |
| `navigate` | `value` | Open a URL in headless Chromium |
| `click` | `selector` | Click a Playwright locator; new tabs become active |
| `wait_for` | `selector` | Wait for a visible element |
| `download` | `selector` | Click and await a browser download |

Initial variables are `body` (HTML entities decoded), `subject`, and `page_url`.
When a browser is open, `page_url` and `page_html` read the current page URL and
body HTML. These can supply extraction inputs for dynamically rendered links.
`extract` defaults to source `body` and capture group 1; group 0 uses the whole
match. A script must end with `request` or `download`. Each flow produces one PDF.
`allowed_hosts` accepts exact hosts or `*.example.com` for subdomains, and is
checked for requests and redirects. Nonpublic addresses and nonstandard ports
are blocked. Include the initial download host and any redirect hosts in
`allowed_hosts`. HTTP PDF downloads use direct connections, request uncompressed
responses, and apply `drive.max_file_size_mb` while streaming the response,
including JSON wrappers.

Set `vendors.require_https: true` in `config/config.yaml` to block HTTP during
vendor recipe execution and discovery. This covers downloads, browser traffic,
script inspection, and redirects. The setting defaults to `false`.

Discovery invokes `codex exec` to propose one validated action at a time using
the same interpreter as runtime. It receives bounded page HTML, accessibility,
console errors, response statuses, failed requests, script URLs and blocked hosts.
Discovery-only actions can wait for rendering, enable Flutter's accessibility
tree, inspect up to four observed public scripts (4 MiB each, with bounded search
excerpts), and request approval for an exact hostname observed in the page,
requests or inspected scripts. Script content is read as data and never executed
by the learner. Script requests and redirects use the same public-host checks.
Additional host approvals default to no, cannot be granted unattended, and are
included in the saved recipe only after successful replay. Denied hosts are not
prompted again during that discovery. If resources were blocked, the planner can
retry navigation after approval. Before a final stop, a browser session gets one
bounded read-only refresh to distinguish loading failures from authentication.
These investigations consume the shared step budget and are not saved as recipe
steps. A reCAPTCHA script alone is not evidence of an interactive challenge.
Codex runs in a temporary directory with read-only
sandboxing, shell commands and apps disabled, user configuration ignored, and
ephemeral sessions. Receipt data is sent through stdin, and temporary structured
responses are deleted after validation. The scraper executes all browser actions
and saves verified recipes. The
step budget, HTTP timeouts, PDF signature, file-size checks, approved host scope,
and a fresh deterministic replay bound the process. Successful updates retain a
`.yaml.bak`/`.yml.bak` of the previous recipe. Failed exploration or replay leaves
the installed recipe unchanged. Signed receipt URLs are used at runtime; the
learner is instructed to extract changing tokens rather than save sample URLs.

Authentication, CAPTCHA, MFA, forms requiring user input, and arbitrary JavaScript
actions are outside the learner's supported workflow. Browser sessions are
temporary and do not import your personal browser cookies. Additional redirect,
API, or CDN hosts require explicit approval when discovered. A replay on one receipt checks reproducibility for that receipt; it
does not prove correctness for all future messages.

## Logs and diagnostic artifacts

Interactive and unattended runs use the configured application log, which defaults
to `logs/receipt_scraper.log`. Size rotation defaults to 10 MiB per file and five
backups (approximately 60 MiB including the active file). There is no age-based
expiration. Unattended service output is also captured by the systemd journal,
whose retention follows the host's journald settings.

Put new disposable diagnostic artifacts in the repository-root `diagnostics/`
directory, which is ignored by Git. This includes investigation scripts,
screenshots, page observations, and downloaded samples. No automatic cleanup is
performed. Reserve `logs/` for application logs and their rotated backups.

## Tests

```powershell
python -m unittest discover -s tests -v
$env:RUN_BROWSER_TESTS = '1'
$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\.playwright"
python -m unittest discover -s tests -v
```

Browser tests use real headless Chromium with intercepted fixture pages and
downloads. AI, Gmail, Drive, and vendor network calls are mocked; tests do not
send mail, read the live inbox, upload files, or incur AI charges.

To also verify the installed Codex CLI with one synthetic, subscription-backed
planning call, set `RUN_CODEX_TESTS=1` before running the tests. This optional
smoke test uses your Codex allowance and sends no inbox or vendor data.

Subscription sign-in follows the official [Codex authentication documentation](https://learn.chatgpt.com/docs/auth?surface=cli).
Structured proposals use [Codex CLI's scripted execution](https://learn.chatgpt.com/docs/developer-commands?surface=cli).
Browser downloads use [Playwright's download events](https://playwright.dev/python/docs/downloads).

## Suggested next steps

Keep deterministic recipes as the normal execution path and use AI on explicit
discovery only. Add sanitized examples from several receipt dates to each
vendor's regression fixtures before treating a new recipe as broadly reliable.
For larger inboxes, consider a local index backed by the receipt identities now
stored in Drive, to reduce duplicate lookups and support coordinated parallel runs.
## Pension reports

Copy the `finance_reports` section from `config/config.example.yaml` into
your private `config/config.yaml`. Define `recipients` in each vendor recipe
under `config/finance_vendors/`. Use stable folder aliases and the names
from each greeting.

```yaml
recipients:
  person-a:
    greeting_names: ["Example Person A"]
    password_secret: "FINANCE_PERSON_A"
  person-b:
    greeting_names: ["Example Person B"]
```

Each finance vendor recipe defines
`recipient_pattern` with one capture group for the name in the email text.
Use the optional
`password_secret` per recipient for a Bitwarden secret containing the PDF
password. The collector preserves encrypted files. It uses the Gmail delivery
month in Israel time for filing.

Run `python -m src.main finance --dry-run` to check recipient paths and folder
creation. Set `finance_reports.enabled: true` and run
`python -m src.main finance --limit 1` for a first upload. The enabled
collector also runs with `process --unattended`. For password-protected report
links, set `password_secret` to the recipient's Bitwarden secret name. The
collector submits the password to the verified report form and preserves the
downloaded PDF. Failed downloads leave the message pending.
