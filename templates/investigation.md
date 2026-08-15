# Goal template — investigation

**Mission:** Open-ended question with no predetermined output type. Walks
a tree of sub-questions until enough evidence accumulates for a verdict
or until the user pivots.

## Typical packet types

- **decompose** — split the question into 3-5 sub-questions.
- **gather** — fetch evidence (web search, internal docs, MCP queries).
- **synthesize** — combine evidence into a partial answer.
- **devil-advocate** — generate the strongest counter-position.
- **verdict** — final 1-paragraph defensible call.

## Stage gates

1. First decomposition (1 packet, council — persona-conditioned).
2. Gather evidence for each sub-question (1 packet each, can parallelize).
3. Synthesize per-branch (1 packet each).
4. Devil's-advocate pass (mandatory, 1 packet).
5. Verdict (1 packet, council with critic seat weighted).

## Acceptance pattern

- Verdict states certainty level (high / med / low).
- Each load-bearing claim backed by ≥1 citation or explicit reasoning chain.
- Counter-position represented even if rejected (no straw-man).

## Anti-patterns

- "I think X" verdict without evidence chain.
- Citation hallucination.
- Premature lock-in — pivot rejection without honest evaluation.

## Auto-level guidance

- `auto: high` — gather, search, summarize, organize.
- `auto: med`  — synthesize, verdict draft.
- `auto: low`  — sharing verdict externally, acting on verdict (purchase, send, sign).
