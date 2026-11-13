# Unattended Linux receipt processing plan

## Goal

Run the scraper periodically on Linux. Process known vendors and PDF attachments,
continue past unknown or broken vendor flows, and send one consolidated summary
email after every unattended run. A developer performs vendor discovery on the
Windows desktop with explicit approval, reviews the resulting config, and deploys
the updated application and vendor files to Linux over SSH.

## Agreed boundaries

- Keep the existing Gmail message limit, currently 50 matching messages per run.
  Do not add pagination or a pending-message queue. Unknown and broken messages
  remain unprocessed and are eligible again on the next run. We accept that these
  messages could eventually occupy the whole batch and starve later messages;
  revisit this decision if it becomes a practical problem.
- Do not add CLI time-range overrides. Keep the existing configuration-based
  date range and Gmail processed-label filter.
- Send one summary email after every unattended run, including clean runs.
- Discovery stays interactive and approval-based on Windows. The Linux job does
  not invoke AI discovery and does not require a Codex or ChatGPT login.
- Deploy from Windows to Linux using a script, the server IP, and SSH public-key
  authentication. Do not commit private keys or credential values.

## Implementation

1. **Unattended processing**
   - Add an explicit `process --unattended` mode. It must never prompt, invoke
     Codex, or begin discovery.
   - Record unknown vendors and failed existing flows as unresolved, then continue
     with the next message. Include the message ID, sender or vendor, and a
     sanitized reason for each item in the run summary.
   - Do not mark an unresolved message processed. Continue to label only messages
     whose receipts were saved or confirmed duplicates. Preserve the existing
     interactive and dry-run behavior.
   - Distinguish unresolved discovery from operational failures, maintain the
     circuit breaker for genuine repeated errors, and make the final run status
     explicit. Do not hide authentication, Drive, or Gmail failures.

2. **One summary email per unattended run**
   - Extend the existing Resend notification path to send one consolidated email
     at the end of every unattended run, including a clean or empty run. Include
     saved, duplicate, unresolved, failed, and scanned counts as applicable.
   - List unresolved messages with useful sanitized context and an example Windows
     `learn-vendor --message-id ...` command. The developer supplies or confirms
     the issuer ID and name, reviews the hosts, and approves discovery explicitly.
   - Include operational failures and whether the run stopped early. Never put
     secret values, signed URLs, receipt contents, email bodies, browser page
     content, or raw third-party exceptions into the summary.
   - Attempt to report early startup failures where possible. If credentials,
     networking, or Resend prevent email delivery, log a sanitized failure and
     return a nonzero status for independent service monitoring. Avoid sending a
     second email for the same run.

3. **Linux credentials and runtime**
   - Add a Linux provider for the Bitwarden Secrets Manager runtime access token,
     preferably supplied as a protected systemd credential. Ensure the existing
     BWS worker subprocess can read it without exposing it in command arguments,
     logs, or repository files. Keep Windows Credential Manager as the Windows
     provider and retain read-only BWS runtime permissions.
   - Document provisioning and rotation of the Linux token. Keep Google OAuth
     consent and BWS write/provisioning operations explicit and separate from the
     scheduled runtime.
   - Show the dev how to install and verify Python dependencies and headless Playwright Chromium on
     Linux. Preserve the existing Google OAuth and Resend BWS secret setup.

4. **Schedule and deploy**
   - Provide a systemd oneshot service and daily timer example, with a fixed
     working directory, dedicated service account, persistent timer behavior,
     protected credentials, logs, and no overlapping runs. Document installation,
     manual execution, status inspection, and monitoring of nonzero exits.
   - Add a Windows deployment script configurable with the Linux IP, SSH user,
     and private-key path. Use SSH public-key authentication, deploy the reviewed
     application and vendor configs, update dependencies when necessary, and
     validate configuration and service readiness. Keep secrets and private keys
     out of the repository and deployment output. Preserve server-local runtime
     configuration and credentials.
   - Document how a developer runs discovery on Windows, reviews the replay-verified
     vendor YAML, and deploys it; unresolved messages can then be retried naturally
     by a later scheduled run.

5. **Verification and rollout**
   - Add focused tests for mixed batches, continuing after unknown and broken
     vendors, clean and error summaries, exactly one notification attempt, delivery
     failure, startup failures, circuit breaking, and unchanged interactive behavior.
   - Test the Linux credential provider and worker without accessing live secrets;
     verify missing or inaccessible credentials fail safely. Test deployment
     validation and preservation of server-local secrets/configuration.
   - On the target Linux host, validate authentication and configuration, run a
     dry run, then perform a supervised small live run. Verify Drive files, Gmail
     labels, summary delivery, service logs, and exit status before enabling the
     daily timer.

## Acceptance example

Given a batch containing one known receipt, two unknown or broken vendors, and
one duplicate, an unattended run saves the known receipt, skips the duplicate,
leaves both unresolved messages unprocessed, continues through the batch, and
sends exactly one summary email. A clean run also sends exactly one summary.
