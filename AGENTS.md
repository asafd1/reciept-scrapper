# Repository instructions

If `AGENTS_LOCAL.md` exists in the repository root, read and follow it for
machine-specific instructions. That file is local and is not tracked by Git.

## Vendor identity

When a generic From address serves multiple vendors, give the decoded From
display name precedence for vendor identification, recipe IDs, filenames and
Drive folder names. Keep the address and subject as matching constraints.
Prefer a matching named recipe over a generic address-only match. Leave
ambiguous identities unresolved.

## Logs and diagnostic artifacts

Keep the existing size-based application log rotation; do not add age-based
retention. Use `diagnostics/` at the repository root for new disposable diagnostic
artifacts (scripts, screenshots, page observations, downloaded samples, and
similar investigation output). Reserve `logs/` for application logs. Diagnostic
artifacts have no automatic cleanup or retention policy.
