# llm-agent-runtime

A personal autonomous agent system that runs as a daemon, decomposes goals into
work packets, routes each packet through a multi-provider LLM panel, and — when
the safety level allows it — actually executes the result on the machine.

Internally the project is called **karpathy**, after Andrej Karpathy's LLM Council:
the anonymised three-stage council is the pattern this system's brain layer is built
around. The package name is kept as `karpathy` so the code reads as written.

This repository is **code only**. The goals, logs, reports, working database and
operator profile it produces are personal and are not published; neither are the
vendor prompt copies that were kept locally for reference.

---

## How a goal becomes an action

```
goal ──► director ──► packets ──► worker ──► action_runner ──► executor
              │                      │                            │
        (decompose,            (brain layer:              (bash / file write /
         auto-level)            council · MoA ·            diff-apply, sandboxed)
                                jury · router)
```

- **`agents/director.py`** — turns a one-line goal into packets, picks a template
  (`ops`, `coding`, `research`, `meta`, …) and assigns each packet an **auto-level**:
  `high` runs unattended, `med` runs and reports, `low` needs approval before it
  touches anything.
- **`agents/worker.py`** — executes one packet: gathers context, calls the brain
  layer, records findings.
- **`agents/executor.py`** — the part that can change the world: bash, file writes
  and diff application, behind a bubblewrap sandbox and a file allowlist.
- **`agents/ideator.py` / `narrator.py`** — the system is not only reactive; on idle
  ticks it proposes work and surfaces it at HIGH/MED/LOW importance instead of
  dumping everything into one feed.
- **`agents/mcp_client.py`** — MCP arm with a 19-pattern write-protection filter, so
  a connected server can be read from freely but cannot be written to by accident.

## Brain layer

`brains/` wraps eight providers (Anthropic API and CLI, OpenAI, Gemini API and CLI,
DeepSeek, OpenRouter, Codex CLI) behind one `Provider` interface, then composes them:

| module | what it does |
|---|---|
| `council.py` | anonymised multi-stage council — answers are stripped of provider identity before being judged, so the panel cannot vote by brand |
| `moa.py` | mixture-of-agents: parallel drafts, then synthesis |
| `jury.py` | scored voting when a single answer must be chosen |
| `router.py` | picks provider by task class, cost and availability |
| `coding_loop.py` | write → run → read the error → fix, bounded |
| `canonical.py` | one canonical request/response shape so providers stay swappable |

`core/cost_guard.py` exists because an autonomous loop with paid providers is a way
to lose money quietly. Subscription-backed CLIs are preferred over metered APIs
wherever the task allows it.

## Safety posture

The interesting problem in this system is not "can the agent do things" — it is
"what stops it". Three separate mechanisms, deliberately not one:

1. **auto-level per packet**, decided at decompose time, not at execution time.
2. **bubblewrap sandbox + file allowlist** in the executor, so even an approved
   action cannot wander outside its declared surface.
3. **write-protection patterns** on the MCP arm, applied before the call is made.

`agents/auditor.py` / `auditor_v2.py` run a weekly self-audit over what the system
actually did versus what it claimed to do.

## Layout

```
karpathy/agents/   director, worker, executor, action_runner, ideator,
                   narrator, master, auditor, mcp_client, mailer_agent
karpathy/brains/   provider interface, 8 providers, council, moa, jury,
                   router, coding_loop, canonical
karpathy/core/     db, events, goal, goal_inheritance, cost_guard, mailer
karpathy/server/   local API
karpathy/ui/       textual TUI
bin/               CLI entry points (goal add/list/show, status, tick, serve)
migrations/        SQLite schema
templates/         packet templates that shape the system prompt per task class
docs/              ARCHITECTURE.md and the build log
```

## Running it

```bash
cp .env.example .env      # any subset of provider keys; the router adapts
./bin/karpathy-init
./bin/karpathy goal add "..."
./bin/karpathy status
```

Providers are optional. With no keys set, the CLI-backed brains are used.

## Status

Personal research system, phases 0–5.6 complete. Interfaces still move.
Docs are Turkish in places; the code and this README are not.

## License

MIT.
