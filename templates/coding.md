# Goal template — coding

**Mission:** Implement / fix / refactor software. Output is a tested,
applied code change.

## Typical packet types

- **locate** — find which files / functions are involved.
- **plan** — architect's blueprint (no code).
- **patch** — editor emits unified diff for one file.
- **test** — write or update tests.
- **review** — council reviews diff before apply.
- **integrate** — apply diff + run tests + commit.

## Stage gates

1. Locate scope (1 packet, locator brain).
2. Plan (1 packet, architect — frontier model).
3. Patch each file (1 packet per file, editor — cheap model).
4. Test (1 packet, write + run).
5. Review + apply (1 packet, council if multi-file).

## Acceptance pattern

- Tests pass (`pytest -q` or equivalent project-defined).
- Lint clean (`ruff check`).
- Git diff is minimal — no incidental churn.
- Each edit reversible (branch-per-task, auto-revert on test fail).

## Anti-patterns

- Mass-edit without tests.
- Touching SELF_EDIT_DENYLIST files (router/council/coding_loop/agents/core/migrations) without explicit user override.
- "Refactor while at it" — only requested scope.

## Auto-level guidance

- `auto: high` — locate, lint fix, formatting, test scaffold, dead code removal.
- `auto: med`  — patch + apply + run tests (Alperen reviews diff before push).
- `auto: low`  — public commit / push, tag release, deploy, dependency upgrade with breaking change.
