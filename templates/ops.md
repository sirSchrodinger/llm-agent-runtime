# Goal template — ops

**Mission:** Do something on Alperen's computer / cloud assets. Real-world
side effects. Most executor-heavy template.

## Typical packet types

- **plan** — describe the action + reversibility + blast radius.
- **dry-run** — simulate without applying (e.g., `--dry-run`, `git diff`).
- **execute** — actual side-effect command (bash, file edit, web action via MCP).
- **verify** — post-condition check (file exists, service responded, count matches).
- **rollback** — undo if verify fails.

## Stage gates

1. Plan (1 packet, council — must list all touched resources + rollback path).
2. Dry-run (1 packet, executor stubbed to simulate).
3. Execute (1 packet, executor with sandbox).
4. Verify (1 packet, post-condition check).
5. (On failure) Rollback (1 packet).

## Acceptance pattern

- Plan lists EVERY file/service/credential touched.
- Dry-run output reviewed before execute.
- Verify produces concrete pass/fail signal.
- Rollback is single command and tested.

## Anti-patterns

- `rm -rf` without dry-run.
- Editing config files (~/.config, /etc) without backup.
- Calling external APIs (Gmail send, Calendar create) without explicit Alperen approval.
- Running commands as root unless absolutely required.

## Auto-level guidance

- `auto: high` — read-only inspection (`ls`, `df`, `git status`, `systemctl status`, MCP read operations).
- `auto: med`  — local file edits in user dirs, internal MCP writes (Drive copy_file, Gmail create_draft — NOT send).
- `auto: low`  — `rm`, `mv` across boundaries, package install/remove, `gh pr create`, Gmail SEND, Calendar create_event, deploy to production, dependency upgrade.
