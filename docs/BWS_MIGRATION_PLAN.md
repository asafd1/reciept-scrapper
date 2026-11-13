# Bitwarden Secrets Manager migration: local Windows environment

Status: migration in progress. The BWS runtime token is in Windows Credential
Manager, and Google client configuration is now loaded from the verified
`GOOGLE_OAUTH_CLIENT_JSON` BWS secret. The local `config/credentials.json` has
been retired. Google user authorization is now loaded from the separate BWS
Google-auth project; its value matched `config/token.json` and live Google refresh
succeeded using only BWS secrets. The primary local token file has been retired.
Routine refresh is memory-only. Explicit consent uses a temporary provisioning
credential, writes and verifies the BWS authorization, and removes that local
credential after success; the user must revoke the temporary token in the UI.
The writer path has mocked coverage and has not been exercised with a live writer
token. The user confirmed `config/token_.json` was an obsolete backup and removed
it. No Google credential or token JSON files remain in `config/`.

Update on 2026-11-13. Runtime BWS requests now use an isolated SDK worker with a
30-second timeout and per-run authentication reuse. Live BWS secret reads, Google
authentication, and a one-thread dry run passed. `rotate-token` stages a candidate
in Windows Credential Manager, validates every configured runtime secret, promotes
and rechecks it, and restores the previous token on failed promotion or cancellation.
Rotation dates are recorded locally and produce a startup warning when due.
The current runtime token was configured as Never. The first live replacement and
UI revocation are pending. A 90-day expiration with replacement after 75 days is
the suggested schedule, and the workflow also supports Never with a 90-day reminder.

Gitleaks 8.30.1, verified against its published release checksum, detected no secrets
in the working tree, all six Git commits, or the checked PowerShell profile and
PSReadLine history. Installed dependency/browser/cache directories were excluded
from the working-tree scan. Checks of Process/User/Machine scopes found none of
the named legacy BWS/OpenAI/Codex/SMTP/Resend secret variables. No environment
variables or profile/history entries needed removal. The direct `python-dotenv`
requirement was removed and `.env.*` ignore rules were added.

Outstanding live checks are replacement/revocation of the bootstrap token, Google
reauthorization through a temporary writer, and execution from a fresh VS Code
debug session. The writer has mocked coverage. The existing VS Code launch
configuration uses the application's BWS path and contains only PYTHONPATH in its
environment settings.
Scope: this project's Python application and the current Windows user. CI,
deployment, other machines, and other projects are separate migrations.

## Target design

Windows Credential Manager -> BWS access token -> Bitwarden Python SDK ->
in-memory secret provider -> Gmail/Drive and Resend error notifications.

Error notification sending now uses the Resend API, with the plain
`RESEND_API_KEY` fetched from BWS only when needed. Sender and recipient settings
remain in YAML. SMTP credentials and environment-variable fallback are no longer
used. Provision the BWS key and a Resend-verified sender before enabling delivery.

Vendor discovery uses Codex CLI with its existing ChatGPT subscription login.
Codex manages its own credentials; this migration must not read, copy, or move
those tokens. No OpenAI API key is required for discovery.

Use the official Secrets Manager SDK directly rather than exporting secrets
into environment variables. Read the BWS token through Python `keyring` with
the Windows `WinVaultKeyring` backend explicitly selected. Reject other backends;
do not fall back to files or environment variables. Do not use Bitwarden Password
Manager personal API credentials in place of a Secrets Manager machine token.

Keep secret values out of YAML, `.env`, PowerShell profiles/history, command-line
arguments, logs, exception dumps, vendor recipes, and browser child environments.
Secrets necessarily exist in application memory while used. Credential Manager
protects local storage but does not isolate secrets from applications running as
the same Windows user.

## Inventory and destination

Inspection covered source references and file presence, without displaying
credential file contents or reading environment variable values.

| Current input | Proposed destination | Consumer |
| --- | --- | --- |
| Resend API key | BWS `RESEND_API_KEY` secret | `src/errors/handler.py` |
| `config/credentials.json` | BWS `GOOGLE_OAUTH_CLIENT_JSON` secret | `src/gmail/client.py` |
| `config/token.json` | BWS `GOOGLE_OAUTH_AUTHORIZED_USER_JSON` secret | `src/gmail/client.py` |
| Additional `config/token_*.json` files | Classify before retiring; migrate only credentials still needed | Local OAuth state |
| New BWS runtime token | Windows Credential Manager | Secret provider |
| Temporary BWS provisioning token, if needed | Separate Windows Credential Manager entry; remove after use | Explicit import/reauthorization tool |

`config/token_.json` was confirmed to be an obsolete backup and removed by the
user after the primary-token migration. Any legacy SMTP inputs are no longer consumed;
classify their use by other projects before retiring them.

`PLAYWRIGHT_BROWSERS_PATH`, `RUN_BROWSER_TESTS`, and `RUN_CODEX_TESTS` are settings,
not secrets. Put an optional Codex model override in `discovery.model`; configure
the executable and planning timeout with `discovery.codex_command` and
`discovery.codex_timeout`. Keep ordinary settings
such as Resend sender/recipient, request timeout, Drive folder ID, and email filters
in YAML. The app does not load `.env` files and no longer directly requires `python-dotenv`.

## Phase 1: Bitwarden UI setup and compatibility check

1. Confirm access to Secrets Manager in the correct organization, permission to
   create projects/machine accounts, and the server region: US, EU, or self-hosted.
   Access to the Password Manager UI alone is insufficient.
2. Create `receipt-scraper-local` for the Resend API key and Google
   OAuth client JSON. Create `receipt-scraper-local-google-auth` for authorized-user
   OAuth JSON, so temporary write access can be separated from static credentials.
3. Create a machine account named for this project, Windows user, and computer.
   Grant **Can read** to both projects, with no unrelated project access. Create
   an access token with the chosen expiry policy and record its renewal schedule.
4. Install and test a pinned compatible release of the official Python SDK in
   this project's virtual environment, including its Windows native dependency.
   Verify authentication, secret reads, server configuration, and session-state
   behavior before choosing the final dependency version.
5. Record only organization/project/secret IDs, server endpoints, and Credential
   Manager entry names in configuration. IDs and endpoints are not secret values.

Machine-account project permissions are the access boundary; filtering by IDs
inside application code is an additional check, not a replacement for permissions.

## Phase 2: local token storage and secret provider

1. Provide the hidden-input `scripts/Set-BwsCredential.ps1` setup command. It writes the runtime token
   directly to Windows Credential Manager using a deterministic service name
   such as `receipt-scraper/bws/local` and account name `runtime`. Never accept
   the token as a CLI argument or ask the user to paste it into chat.
2. Add a provider under `src/secrets/`, with an interface suitable for injection
   into consumers and replacement by fakes in tests. Resolve unique names within
   the configured projects and verify returned IDs, membership, and value shape.
3. Authenticate once per application run. Cache fetched secrets only in memory;
   do not enable persistent SDK session-state files. Verify this behavior against
   the pinned SDK so Credential Manager remains the only persistent local store
   of the bootstrap token and derived BWS authentication state.
4. Add bounded network timeouts and sanitized errors for missing credentials,
   expired/revoked tokens, denied access, invalid JSON, and BWS unavailability.
   Never log raw SDK responses, secret-bearing objects, or authentication errors.
5. Add `secrets check`, reporting names and availability only. Keep
   `validate-config` usable offline without reading secrets.
6. Load secrets only when needed: discovery uses the Codex-managed ChatGPT login;
   notifications need the Resend API key only when enabled and used.
   A missing required secret stops its operation with a clear error. Notification
   failures must preserve the original processing error.

The setup script and `python -m src.secrets check` are implemented. Runtime
rotation uses `python -m src.secrets rotate-token`; its first live replacement
and subsequent UI revocation remain pending.

## Phase 3: application changes and OAuth lifecycle

1. Extend `config/config_schema.py` and `config/config.yaml` with non-secret BWS
   configuration. Keep the provider separate from serializable application
   config to avoid accidental value printing.
2. Resend sending now reads its API key from BWS through the shared string-secret
   reader; preserve lazy loading and sanitized notification errors. Keep
   `CodexPlanner` independent of BWS and preserve subscription-only authentication.
3. Update Gmail authentication to use `InstalledAppFlow.from_client_config` and
   `Credentials.from_authorized_user_info` with BWS JSON held in memory. Remove
   normal-path reads and writes of credential/token JSON files. Update all three
   Gmail client construction paths in `src/main.py`.
4. Import the existing valid authorized-user JSON once. Routine runs use its
   refresh token to obtain short-lived Google access tokens in memory. They do
   not write refreshed access tokens back to BWS on each refresh.
5. Add a separate, explicit Google reauthorization/import command. A temporary
   provisioning machine account can read/write only the OAuth-state project.
   The runtime account reads the client configuration. Store the writer token under a separate Credential
   Manager account name, such as `provisioning`. Use SDK writes so JSON values
   never appear in process arguments. Verify write support in the pinned SDK.
6. That command runs browser consent when necessary, saves the authorized-user
   JSON to BWS, verifies the saved entry, and then retires the temporary token and
   local credential entry. Ordinary processing never requests this credential.
   If Google revokes or replaces the durable refresh token, require this explicit
   reauthorization path; do not silently discard a changed refresh token or
   require permanent runtime write permission.
7. Preserve existing discovery consent and dry-run behavior. Secret migration
   does not authorize Codex discovery, Gmail labeling, or Drive uploads by itself.

## Phase 4: populate and verify

1. Create the BWS secrets using the UI or a one-time importer that reads existing
   local inputs in memory. Do not create plaintext export or staging files.
2. Test with fake SDK/keyring adapters: correct Windows backend selection,
   missing/expired/revoked token, wrong project, network failure, malformed OAuth
   JSON, optional secrets, lazy loading, and absence of secrets in output.
3. Verify OAuth refresh works in memory, runtime credentials cannot write, and
   explicit reauthorization persists durable state through the separate writer.
4. Run the existing unit suite with injected test credentials. Add focused tests
   for the new secret boundary and OAuth persistence behavior.
5. From a fresh PowerShell terminal and VS Code launch, run configuration
   validation, a names-only secrets check, and Gmail/Drive connectivity checks.
   Test refresh using an expired access token backed by a valid refresh token.
6. Run a small `process --dry-run --no-discovery` check. This still reads Gmail
   and receipt content; it must not upload, label mail, learn recipes, or call AI.
   Test Resend and AI separately only with their applicable user authorization;
   use mocks for default automated validation.
7. Check token rotation: store a replacement in Credential Manager, verify it,
   revoke the old token in the UI, and confirm a fresh application run fails with
   the revoked token. Existing authenticated sessions need separate consideration.

## Phase 5: cutover and cleanup

1. Switch to BWS as the sole secret source after the checks pass; remove runtime
   secret-environment and plaintext-file fallback paths. Update README and VS Code
   launch instructions to use the same provider.
2. Remove migrated secret variables from process/user/machine scopes and any
   PowerShell profiles or VS Code launch settings that define them. Do not remove
   variables belonging to another project without checking their use.
3. Retire `config/credentials.json`, `config/token.json`, and classified duplicate
   token files after successful BWS retrieval and Google authentication. These
   files have been retired, including the user-confirmed obsolete backup.
4. Expand ignore rules to `.env.*` with a sanitized example exception if needed;
   retain ignores for legacy credential/token paths. Remove the unused
   `python-dotenv` dependency after confirming no consumer remains.
5. Scan current files and Git history for leaked credentials using redacted
   reporting. Current ignore rules do not establish that historical values are
   safe. Rotate/revoke credentials found exposed; deleting files alone is not
   remediation. Check profiles, launch settings, and relevant logs/history too.
6. Document token renewal, lost-token recovery through the BWS UI, Google
   reauthorization, and provisioning on another computer. Each computer gets
   its own token and local Credential Manager entry.

During validation, keep the existing setup intact until BWS succeeds. After
cutover, recover by restoring BWS connectivity/token or a previous application
version that supports BWS; do not silently recreate `.env` files. With no local
secret cache, BWS unavailability prevents operations requiring uncached secrets.

## Completion criteria

- Fresh PowerShell and VS Code sessions work without setting secret env vars.
- Runtime BWS credentials are persisted only in Windows Credential Manager.
- Application secrets live in BWS and are fetched into memory as needed.
- Normal runs have read-only BWS permissions and do not write Google token files.
- Google refresh and explicit reauthorization both work with the intended rights.
- Missing/revoked credentials fail clearly without value leakage or silent fallback.
- Existing processing behavior, discovery consent, and relevant tests still pass.
- Legacy local secret files and project-specific secret environment settings are
  retired after validation; exposed credentials are rotated.

## References checked on 2026-11-12

- [Bitwarden Secrets Manager SDK](https://bitwarden.com/help/secrets-manager-sdk/)
- [Bitwarden machine accounts and project permissions](https://bitwarden.com/help/machine-accounts/)
- [Bitwarden access tokens](https://bitwarden.com/help/access-tokens/)
- [Bitwarden CLI, server configuration, and cached session behavior](https://bitwarden.com/help/secrets-manager-cli/)
- [Python keyring and explicit backend selection](https://keyring.readthedocs.io/en/latest/)
- [Windows credential retrieval and logon context](https://learn.microsoft.com/en-us/windows/win32/api/wincred/nf-wincred-credreadw)
