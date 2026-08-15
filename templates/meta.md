# Goal template — meta (karpathy self-update)

**Mission:** Karpathy improves itself. Reads its own state (telemetry,
errors, idle time, failed packets, skill library) and proposes/applies
changes to its OWN codebase + prompts + templates.

**This is the keystone template** for the autonomous self-updating
assistant Alperen actually wants. Take it seriously.

## Hard constraint (v0.X self-edit guard)

Per `karpathy/brains/coding_loop.py:self_edit_allowed()`:

- ✅ ALLOWED (karpathy v0.X can self-edit):
    karpathy/brains/{claude_api,claude_sub,openai_api,codex_cli,
                     gemini_api,gemini_cli,deepseek,openrouter,_cli_util}.py
    templates/, prompts/, docs/
- ❌ DENIED (humans only until v0.5):
    karpathy/brains/{router,council,coding_loop}.py
    karpathy/agents/, karpathy/core/, migrations/

## Typical packet types

- **self-audit** — read telemetry + recent failures + idle-time → identify ≤3 candidate improvements.
- **propose** — for each candidate, council-vote whether it's worth doing.
- **plan** — architect blueprint (Aider Architect/Editor).
- **patch** — editor emits diff.
- **review** — council reviews diff before apply.
- **apply** — execute (auto: low — Alperen always approves first in v0.X).
- **observe** — measure delta in telemetry post-apply (cost reduction, latency drop, error rate change).

## Stage gates

1. Self-audit (council, 1 packet, weekly cadence default).
2. Propose top-1 candidate per audit (council).
3. Architect blueprint (frontier model).
4. Editor patch (cheap model).
5. Review (council).
6. Apply (executor, but auto: low → Alperen approves).
7. Observe + log (routine-style follow-up after 7 days).

## Acceptance pattern

- Self-audit cites SPECIFIC telemetry numbers (not vibes).
- Each proposed change has measurable success criterion BEFORE apply.
- Post-apply observation must show movement on the criterion or change is reverted.

## Anti-patterns

- "Refactor X just because" without measurable target.
- Self-editing DENIED files (router/council/coding_loop core) — guard catches but don't propose them.
- Cascading edits — one self-update introducing 5 follow-up fixes is a sign of premature ambition; re-plan.

## Auto-level guidance

- `auto: high` — self-audit (read-only telemetry + memory), observe (read-only).
- `auto: med`  — propose, plan, review.
- `auto: low`  — patch generation, apply (every actual code change Alperen approves in v0.X).

## First candidate self-updates (v0.X)

Suggested starters once karpathy has 2-4 weeks of telemetry:

1. Add a missing model to a provider adaptör's price table (`core/prices.py` — note: allowlist includes only brains/*, prices.py is in core/, so this needs human edit, or move pricing inline to each adaptör).
2. Improve a provider adaptör's error message clarity.
3. Add a new persona to council (`brains/council.py` is DENIED — so this is via persona prompt file in `prompts/`, allowed).
4. Add a new goal template (allowed, this very file's neighbor).

## Future expansion (v0.5+, after stability)

When karpathy proves stable for months, the self-edit guard relaxes
progressively. Order of relaxation (deepest last):

1. prompts/ + templates/ (already allowed).
2. brains/{provider adaptör'leri} (already allowed).
3. brains/{moa,jury,coding_loop helpers} (DENIED v0.X — first relaxation candidate).
4. agents/{ideator,narrator,executor} (DENIED v0.X — second relaxation).
5. core/* + brains/{router,council} + migrations/ (LAST — these are the "kernel").

The order is: peripheral functions before structural primitives.
