# BWS token expiry monitoring and rotation implementation plan

## Objective and agreed scope

Implement startup monitoring for expiring Bitwarden Secrets Manager (BWS) runtime
tokens on Windows and Linux. Warn before the recorded expiry, include renewal
instructions, and leave replacement testing to the rotation command.

Runtime tokens should expire. Occasional application failures are acceptable.
Keep the existing approach of retrieving the notification key from BWS:
advance-warning emails can work, but emails after BWS authentication fails are
best effort. Do not introduce a separate notification credential or a separate
monitoring service.

## 1. Inspect instructions and existing behavior

- Read repository instructions and `AGENTS_LOCAL.md`.
- Review `src/secrets/rotation.py`, credential loading, interactive and unattended
  startup, notification summaries, and systemd deployment files.
- Reuse existing verification, rollback, and notification mechanisms.
- Use the repository's prescribed Python environment for checks.

## 2. Define shared rotation metadata

- Record the manually entered expiry date, installation date, and successful
  verification timestamp.
- Require a future expiry date when rotating runtime tokens. The user must enter
  the date selected when creating the token in Bitwarden.
- Store no token values in metadata, logs, command arguments, or errors.
- Label the date as **recorded expiry**, since it is entered manually. Successful
  authentication verifies current access, not the accuracy of this date.
- Support a writable metadata location on each platform.
- Missing or malformed metadata must produce an actionable warning without
  blocking processing.

## 3. Add a shared startup status check

- Use warning levels at 14, 7, and 1 day before recorded expiry, plus an expired
  status. Define the ranges explicitly and test their boundaries.
- Run the check in both interactive and `--unattended` startup paths.
- Continue processing when authentication succeeds, including when the recorded
  date has passed; metadata may be inaccurate.
- Reuse normal secret access to establish actual authentication success rather
  than adding duplicate requests solely for monitoring.

## 4. Present actionable warnings

- Interactive runs: print warnings to stdout and log them.
- Unattended runs: add warnings to the existing summary email and log them.
- Include the recorded date, days remaining, and platform-appropriate rotation
  command.
- Explain the sequence: create a replacement, keep the old token active, run
  rotation, and revoke the old token only after verification succeeds.
- Include warnings in every existing unattended summary during the renewal
  window. Do not add separate reminder emails or deduplication state.
- Preserve existing dry-run notification behavior.

Example interactive warning:

```text
BWS recorded token expiry is in 7 days (YYYY-MM-DD).
Create a replacement token for this machine, keeping the old token active.
Run: .\.venv\Scripts\python.exe -m src.secrets rotate-token
Revoke the old token only after replacement verification succeeds.
```

## 5. Improve failure reporting

- On BWS authentication failure, exit nonzero with safe, actionable diagnostics
  and rotation instructions.
- Include recorded expiry as context without asserting that expiry caused the
  failure.
- Preserve distinctions between authentication, network, permission, and
  configuration errors where supported. Never expose raw SDK responses or secrets.
- Attempt the existing notification flow, but clearly log when notification
  delivery fails.
- Do not introduce a separate notification credential.

## 6. Complete rotation support on both platforms

- Windows: preserve candidate staging, fresh-process verification, promotion,
  and rollback.
- Linux: implement equivalent staged verification and atomic replacement of the
  configured systemd credential source.
- Verify access to all required secrets, including the enabled notification key.
- Verify the installed Linux credential through a fresh systemd service
  invocation. Changing its source file does not update an existing service's
  credential snapshot. Use a dedicated verification invocation that does not
  perform receipt processing or send email.
- Persist metadata only after successful installation and verification.
- Preserve or restore the previous credential on failure. Never revoke
  server-side tokens automatically.
- Make command output explicit about success, rollback, and any manual recovery
  required.
- Do not modify remote host configuration as part of development without explicit
  authorization; prepare and test repository scripts and deployment instructions.

## 7. Add focused tests and documentation

- Test warning boundaries, expired dates, missing and malformed metadata, both
  startup modes, and notification delivery failure.
- Test rotation verification failures, rollback, and metadata updates without
  using live credentials or sending email.
- Document Windows and Linux commands, manual expiry entry, secure storage, and
  renewal instructions.
- Document the limitations: no reminders while the app is not running, and no
  guaranteed email after BWS access fails.
- Run relevant existing checks using the repository's prescribed Python
  environment.

## Acceptance criteria

- Both startup modes evaluate recorded expiry on Windows and Linux.
- Interactive warnings reach stdout; unattended warnings appear in the existing
  summary email when notification delivery is available.
- Missing metadata is visible and does not prevent otherwise valid processing.
- Recorded expiry alone never blocks processing when actual authentication works.
- Actual authentication failures produce a nonzero exit and actionable output,
  without leaking credentials or misdiagnosing every failure as expiration.
- Rotation tests replacements before committing, verifies the installed
  credential, and preserves or restores the previous credential on failure.
- Successful rotation records the new expiry and verification metadata.
- No automatic server-side revocation, extra reminder emails, or independent
  notification credential is introduced.
