# Goal template — research

**Mission:** Open scholarly / scientific question. Output is a defensible
artifact (paper section, derivation, lit review, decision memo).

## Typical packet types

- **lit-review** — survey the prior art on a specific sub-question.
- **derive** — produce a mathematical/algorithmic derivation with check steps.
- **verify** — cross-family verify a finding (council + jury).
- **write** — draft prose for a paper/report section.
- **address-critic** — respond to a specific objection.

## Stage gates

1. Define the question (1 packet, lit-review).
2. Derive / generate the candidate answer (1-2 packets).
3. Cross-verify (jury packet, ≥3 disjoint family judges).
4. Write the artifact (1 packet, council with persona seats).
5. Address critic attacks (0-N packets, only if jury flags).

## If this goal SELECTS / RANKS / RECOMMENDS external options

(channels, platforms, jobs, tools, bounties, leads — not a scholarly claim)

This is NOT a citation task; it is an actionability task. The "verify" stage
gate above is then about GROUND-TRUTH per option, not prior art:

1. Enumerate candidates (1 packet).
2. **Actionability verify FIRST** — one verify packet per top candidate that
   checks the success path is OPEN before any scorecard: LIVE (reachable, not
   dead / acquired / 404), OPEN (slot unclaimed, no existing winner / pending
   PR / assignee), UNGATED (no reserved / eligibility / interview wall),
   REACHES-HIM (payoff actually lands — TR-payable rail, real contract). This
   gate runs BEFORE ranking, not after.
3. Score + rank only the candidates that survived the gate; mark the rest
   UNVERIFIED and never rank them #1.

## Acceptance pattern

- Explicit claim → explicit support → explicit limit.
- Every citation programmatically verified (arXiv / CrossRef / INSPIRE).
- For selection/ranking goals: every recommended option carries per-option
  actionability evidence (live + open + ungated + reaches-him), not just a
  fit/payout score.
- No "obvious" or "trivially follows" handwaves.

## Anti-patterns (auto-reject)

- Single-LLM verification on high-stakes claims.
- Citation hallucination (paper title that doesn't exist).
- Gem-padding — adding ornamental content not load-bearing for the claim.
- **Surface-fit ranking** — recommending / ranking #1 an external option on
  fit + nominal eligibility WITHOUT verifying it is actually live, open,
  unclaimed, ungated, and reaches Alperen (the Algora-bounty miss, 2 Jun 2026:
  ranked #1 a board whose every live bounty was claimed / on a frozen repo /
  interview-gated).

## Auto-level guidance

- `auto: high` — lit-review search, formatting, citation programmatic verify.
- `auto: med`  — derivation drafts, prose drafts (Alperen reads before commit).
- `auto: low`  — submission, public-facing publication, contacting authors.
