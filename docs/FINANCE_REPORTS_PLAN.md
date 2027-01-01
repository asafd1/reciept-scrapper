# Finance report collection plan

Archive periodic pension reports in a private Google Drive root. Keep the existing
receipt archive, bill database, recurring bill checks and dashboard unchanged.
Start with Example Broker (`examplebroker`), who sends reports through Roeto. Reuse the
existing scheduler and Google authentication.

## What the first integration needs

Handle multiple recipients per month and retrieve portal passwords from Bitwarden.

Proposed layout, using a configured alias for each authorized recipient

```text
Finance Reports/
  2026/
    Example Broker/
      <recipient alias>/
        2026-12 - דוח ריכוז תוכניות תקופתי.pdf
```

Use the explicit report period when available, otherwise the Gmail delivery
month in Israel time. Record which date was used. Keep distinct revisions with
a numbered suffix. Preserve original file bytes and any PDF protection.

## Proposed private configuration

```yaml
finance_reports:
  enabled: false
  folder:
    name: "Finance Reports"
    parent_id: "root"
  processed_label: FinanceReportsProcessed
  lookback_days: 31
```

Define recipients in `config/finance_vendors/examplebroker.yaml` using the README example.

The recipient keys are stable folder aliases. Keep real greeting names in
local configuration and only secret references there. Omit `password_secret`
when the portal allows downloading the original file without a password.

Use the matched vendor's `recipient_pattern` to extract the name from the
email text. For Example Broker, extract the full name after `לכבוד` up to the greeting's
comma from the decoded body, removing HTML markup and normalizing Unicode
and whitespace. Match the whole name against the configured aliases' name
lists. Allow spelling variants explicitly and reject overlapping mappings.
Neither thread membership nor delivery order identifies the recipient.
If the greeting is missing, unknown or ambiguous, leave the message unlabeled
and flag it for review before opening any link. A failure for one person
must not prevent processing the other person's message.

## Implementation order

1. **Verify the delivery flow.** Inspect a fresh authorized message and its
   report action in a controlled session. Check both MIME alternatives, the
   destination and redirects, whether access consumes the link, and whether
   the password protects the website or the file. Verify the actual file type.
   Prefer a direct HTTPS report link over tracking links. Restrict every request
   to verified hosts. Stop on unexpected redirects, login pages or unsupported
   content. Use synthetic fixtures for tests.

2. **Add an opt-in finance configuration.** Extend `config/config_schema.py`
   and `config/config.example.yaml` with a disabled-by-default
   `finance_reports` section as above. Enable only authorized recipients.
   Default the parent to My Drive (`root`). Look up the exact configured
   folder name under that parent, ignoring trashed folders. Reuse a single
   match or create the folder automatically when absent on a live run.
   Preview should show planned creation without writing. Check for multiple
   matches instead of taking the first result as `_find_folder` currently does.
   On ambiguity, lookup failure, inaccessible parent or overlap with the
   receipts tree, stop finance collection and report the issue. Verify sharing
   before rollout. Never fall back to the receipts folder.

3. **Isolate matching.** Use `config/finance_vendors/examplebroker.yaml` with the
   existing vendor matcher and a separate registry. This keeps finance recipes
   out of receipt discovery and repair. In `src/gmail/processor.py` reuse
   message fetching and pagination for a dedicated search independent of
   receipt keywords, date filters and labels.

   ```text
   from:reports@example.org subject:"דוח ריכוז תוכניות תקופתי" newer_than:31d -label:FinanceReportsProcessed
   ```

   Require `match.sender_names: ["Example Broker"]`, the exact sender address above
   and the exact decoded, trimmed subject locally. In the finance registry,
   prefer a matching named flow over a generic address-only flow before
   checking for ambiguity. Never assign another broker using the same address
   to `examplebroker`. Reserve matching messages before receipt
   attachment extraction, sender review or discovery, even on finance errors.
   Handle each Gmail message independently, including messages in one thread.
   Resolve the greeting to exactly one configured recipient. Skip and flag
   unknown or ambiguous recipients without trying any password.

4. **Download safely.** Reuse the vendor engine if the verified flow fits.
   Its current steps lack password entry. If the portal requires it, add a
   narrowly scoped Roeto handler that reads only the mapped recipient's secret
   at runtime on the verified site. Never try other recipients' secrets.
   If only the PDF is protected, archive it unchanged without needing a secret.
   Validate the download before upload. Exclude personal details, passwords,
   link tokens, page content and report data from logs, discovery and alerts.

5. **Store and acknowledge.** In `src/storage/drive.py` reuse folder and upload
   helpers with a separate storage instance and explicit finance root. Scope
   caches and duplicate checks by root, broker and recipient. Check Gmail
   message ID before opening a link and content hash after download using
   opaque Drive properties. Apply only the finance label after successful
   storage or a confirmed duplicate. A failed label write must be recoverable
   without reopening the link. Leave failures unprocessed, flag expired links
   separately and retry transient failures within the lookback window.

6. **Integrate and roll out.** Add a finance-only preview and run option in
   `src/main.py`. Preview reads Gmail and shows aliases, proposed paths and
   match status without opening links, fetching secrets or writing to Gmail
   or Drive. Run the enabled collector daily alongside receipts with independent
   limits and error handling. Keep bill imports pinned to `drive.base_folder_id`.
   Include separate counts and actionable sanitized warnings in the existing
   summary. Document setup and recovery in `README.md`.

## Acceptance checks

- Test automatic folder creation, reuse on rerun, duplicate folder names,
  preview with a missing folder and lookup failures without accidental creation.
- Test named versus generic recipes, another broker at the same address,
  exact matches, near misses, unrelated mail from the same sender,
  missing mappings, hostile links, invalid files, expired links and failed
  authentication. Verify no sensitive values appear in diagnostics.
- Process two same-month messages in one thread into separate recipient
  folders. Verify each uses only its own secret when needed and an unknown
  greeting triggers no download or secret lookup. Rerun after a simulated
  label failure, resend identical content
  under a new message ID, then send a revised report. Only the revision adds
  a file.
- Verify disabled mode preserves receipt behavior, preview has no writes,
  and an inaccessible finance root leaves receipts and bill import working.
  Run the existing test suite plus the new cases.
- Preview the latest month, pilot one authorized report, verify its Drive
  permissions and readability, then rerun to confirm idempotency. Enable
  daily collection for the remaining authorized recipients after verification.
  Older expired reports may need reissue by the broker.
