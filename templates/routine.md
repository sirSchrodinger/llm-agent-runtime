# Goal template — routine

**Mission:** Recurring task on a schedule. Output is the periodic execution
record + any alerts.

## Typical packet types

- **scan** — read the source(s) (Bilkent kariyer feeds, defter metrics, sirsch /chat logs, asset KPIs).
- **diff** — compare against last run (what's new, what changed).
- **alert** — emit a high-priority thought if a threshold tripped.
- **digest** — write a periodic summary (daily/weekly).

## Stage gates

1. Scan source.
2. Diff vs previous snapshot (stored in memory_episodic).
3. Emit thoughts / alerts.
4. (Periodic) Write digest.

## Acceptance pattern

- Run is idempotent — re-runnable with same input gives same output.
- Snapshot stored for next diff.
- Alerts have specific threshold + recommended action.

## Anti-patterns

- "Send a notification" every run (notification fatigue).
- Storing unbounded snapshot history (rotate / compact).
- Acting on routine output automatically (routine is observation only — acting goes via different template).

## Auto-level guidance

- `auto: high` — scan, diff, store snapshot, emit digest THOUGHT (not action).
- `auto: med`  — emit alert THOUGHT, Telegram push.
- `auto: low`  — auto-act on alert (e.g., auto-pause a service) — never default.

## Special routines (suggested starters)

- daily — sirschrodinger.com /chat usage delta, defter user activity, hande sign-ups
- weekly — telemetry rollup (cost / latency / cache hits per provider), papers-net activity log, money pipeline value (if any money goal active)
- monthly — karpathy self-state audit (telemetry health, error rate, skill library growth)
