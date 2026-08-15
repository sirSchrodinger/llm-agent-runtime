"""Jury — Panel of LLM Judges (Verga 2024) with mandatory position-swap.

Pattern:
  N disjoint-family judges (default 3: claude / gemini / openai) each
  compare a pair of candidate answers (A, B) to the same question.

Bias defenses:
  - Position-swap mandatory. Every judge votes twice:
      round 1 : (cand_a as "A", cand_b as "B")
      round 2 : (cand_a as "B", cand_b as "A")   ← labels swapped
    A judge that picks the same LABEL both rounds is position-biased;
    their `final_choice` collapses to "no_preference". A judge that picks
    the same CANDIDATE both rounds is consistent.
  - Disjoint families. Caller passes router keys from different families;
    we record family_of(real_provider) for audit.
  - 3-1-1 tie-break. If the {A, B, no_pref} vote distribution has a
    singleton on one side (e.g. 1 A / 1 B / 1 no_pref), drop the
    singleton-no_pref / use Borda; if still tied and `tiebreak_provider`
    is configured, ask a 4th judge — its choice wins outright.

Output:
  JuryResult with per-judge votes, raw labels, swap consistency, the
  overall winner ("A" | "B" | "tie"), and a confidence in [0, 1].
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .canonical import build
from .council import _parse_json_block
from .provider import family_of
from .router import RouteRequest, Router, TIER_T3


# ─── Prompts ──────────────────────────────────────────────────────────


JURY_SYSTEM = (
    "You are a neutral judge comparing two candidate answers (A and B) to a "
    "question. Evaluate technical correctness first, completeness second, "
    "clarity third. You do NOT know which model produced which candidate.\n\n"
    "Output JSON: {\"choice\": \"A\"|\"B\"|\"no_preference\", "
    "\"reasoning\": \"<≤2 sentences>\"}"
)

TIEBREAK_SYSTEM = (
    "You are the TIE-BREAKING judge on a panel. Previous judges deadlocked. "
    "Compare the two candidates strictly on technical correctness and "
    "completeness. You MUST pick A or B — `no_preference` is not allowed.\n\n"
    "Output JSON: {\"choice\": \"A\"|\"B\", \"reasoning\": \"<≤2 sentences>\"}"
)


# ─── Datastructures ──────────────────────────────────────────────────


@dataclass
class JuryVote:
    judge_label: str               # "judge_1" / "judge_2" / …
    judge_real_provider: str
    real_model: str
    real_family: str
    raw_choice_1: str              # what the judge said in round 1 ("A"|"B"|"no_preference")
    raw_choice_2: str              # what the judge said in round 2 (with labels swapped)
    final_choice: str              # "A" | "B" | "no_preference" (after consistency check)
    swap_consistent: bool          # True if rounds agreed on the same CANDIDATE
    reasoning_1: str
    reasoning_2: str
    cost_usd: float = 0.0
    latency_ms: int = 0


@dataclass
class JuryResult:
    question: str
    candidates: list[str]                  # [candidate_a_text, candidate_b_text]
    votes: list[JuryVote]
    tiebreak_vote: JuryVote | None = None
    winner: str = "tie"                    # "A" | "B" | "tie"
    confidence: float = 0.0                # in [0, 1]
    cost_usd_total: float = 0.0
    elapsed_sec: float = 0.0
    notes: str = ""                        # human-readable summary

    def to_audit_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["audited_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        return out


@dataclass
class JuryConfig:
    """Tunables for a jury comparison."""
    judge_providers: list[str]                  # disjoint-family router keys
    tiebreak_provider: str | None = None        # optional 4th judge
    transcripts_dir: Path = Path("transcripts/jury")
    judge_max_tokens: int = 400


# ─── Helpers ─────────────────────────────────────────────────────────


def _cost_of(rr) -> float:
    from ..core.prices import cost_usd as _cost
    return _cost(
        f"{rr.provider_key}:{rr.model_id}",
        tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
        cache_read_tokens=rr.result.cache_read_tokens,
        cache_write_tokens=rr.result.cache_write_tokens,
    )


def _normalize_choice(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    if s in ("A", "B"):
        return s
    if "NO" in s or "TIE" in s or "EQUAL" in s:
        return "no_preference"
    return "no_preference"


def _format_pair(cand_a_label: str, cand_a_text: str,
                 cand_b_label: str, cand_b_text: str,
                 question: str) -> str:
    return (
        f"## question\n{question}\n\n"
        f"## candidate {cand_a_label}\n{cand_a_text}\n\n"
        f"## candidate {cand_b_label}\n{cand_b_text}"
    )


# ─── Orchestrator ────────────────────────────────────────────────────


class Jury:
    """Verga-style panel-of-judges, executed against a `Router`.

    Usage:
        jury = Jury(router, JuryConfig(judge_providers=[...]))
        result = await jury.compare(
            question="...", candidate_a="...", candidate_b="...",
            agent="ideator", goal_key="paper-x",
        )
        print(result.winner, result.confidence)
    """

    def __init__(self, router: Router, config: JuryConfig):
        self.router = router
        self.config = config
        if len(self.config.judge_providers) < 2:
            raise ValueError("JuryConfig.judge_providers needs ≥2 keys")
        self.config.transcripts_dir.mkdir(parents=True, exist_ok=True)

    # ── Public entrypoint ────────────────────────────────────────────

    async def compare(
        self,
        *,
        question: str,
        candidate_a: str,
        candidate_b: str,
        agent: str,
        goal_key: str | None = None,
        packet_id: str | None = None,
    ) -> JuryResult:
        started = dt.datetime.now(dt.UTC).timestamp()
        session_id = secrets.token_hex(6)
        cost_total = 0.0

        # 1) Run all judges in parallel; each judge runs BOTH swap rounds.
        async def _judge(provider_key: str, idx: int) -> JuryVote:
            return await self._judge_with_swap(
                provider_key, idx, question, candidate_a, candidate_b,
                agent, goal_key, packet_id,
            )

        tasks = [_judge(p, i + 1) for i, p in enumerate(self.config.judge_providers)]
        raw_votes = await asyncio.gather(*tasks, return_exceptions=True)
        votes: list[JuryVote] = []
        for r in raw_votes:
            if isinstance(r, Exception):
                continue
            votes.append(r)
            cost_total += r.cost_usd

        # 2) Borda-style tally on final_choice (no_preference excluded).
        winner, confidence, notes, tiebreak_vote, tb_cost = await self._tally(
            votes, question, candidate_a, candidate_b,
            agent, goal_key, packet_id,
        )
        cost_total += tb_cost

        result = JuryResult(
            question=question,
            candidates=[candidate_a, candidate_b],
            votes=votes,
            tiebreak_vote=tiebreak_vote,
            winner=winner,
            confidence=round(confidence, 3),
            cost_usd_total=round(cost_total, 6),
            elapsed_sec=round(dt.datetime.now(dt.UTC).timestamp() - started, 3),
            notes=notes,
        )
        self._dump_audit(session_id, result, goal_key, packet_id)
        return result

    # ── Per-judge: two swap rounds ───────────────────────────────────

    async def _judge_with_swap(
        self, provider_key: str, idx: int,
        question: str, candidate_a: str, candidate_b: str,
        agent: str, goal_key: str | None, packet_id: str | None,
    ) -> JuryVote:
        """Run the same judge twice, with the candidate-to-label assignment
        swapped between rounds, then collapse to a swap-consistent verdict."""

        # Round 1: candidate_a → label A, candidate_b → label B
        user1 = _format_pair("A", candidate_a, "B", candidate_b, question)
        # Round 2: candidate_a → label B, candidate_b → label A
        user2 = _format_pair("A", candidate_b, "B", candidate_a, question)

        async def _ask(user_text: str) -> tuple[str, str, Any]:
            req = build(
                system=JURY_SYSTEM,
                user=user_text,
                max_tokens=self.config.judge_max_tokens,
            )
            rr = await self.router.route(RouteRequest(
                req=req, role="jury_vote", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(provider_key.split(":")[0]),
            ))
            parsed = _parse_json_block(rr.result.text) or {}
            choice = _normalize_choice(parsed.get("choice"))
            reasoning = str(parsed.get("reasoning", ""))[:500]
            return choice, reasoning, rr

        (c1, r1, rr1), (c2, r2, rr2) = await asyncio.gather(_ask(user1), _ask(user2))
        cost = _cost_of(rr1) + _cost_of(rr2)

        # Consistency rule:
        #   Round 1 label  → corresponds to which CANDIDATE?
        #     A → candidate_a, B → candidate_b
        #   Round 2 label  → (labels swapped)
        #     A → candidate_b, B → candidate_a
        #   So consistent picks across rounds are:
        #     (A, B), (B, A), or (no_pref, no_pref)
        consistent_pairs = {("A", "B"), ("B", "A"),
                            ("no_preference", "no_preference")}
        swap_consistent = (c1, c2) in consistent_pairs

        if not swap_consistent:
            final = "no_preference"
        elif c1 == "A":
            final = "A"   # both rounds picked candidate_a
        elif c1 == "B":
            final = "B"   # both rounds picked candidate_b
        else:
            final = "no_preference"

        return JuryVote(
            judge_label=f"judge_{idx}",
            judge_real_provider=rr1.provider_key,
            real_model=rr1.model_id,
            real_family=family_of(rr1.provider_key),
            raw_choice_1=c1, raw_choice_2=c2,
            final_choice=final, swap_consistent=swap_consistent,
            reasoning_1=r1, reasoning_2=r2,
            cost_usd=cost,
        )

    # ── Tally + 3-1-1 tie-break ──────────────────────────────────────

    async def _tally(
        self, votes: list[JuryVote],
        question: str, candidate_a: str, candidate_b: str,
        agent: str, goal_key: str | None, packet_id: str | None,
    ) -> tuple[str, float, str, JuryVote | None, float]:
        if not votes:
            return "tie", 0.0, "no votes received", None, 0.0

        a = sum(1 for v in votes if v.final_choice == "A")
        b = sum(1 for v in votes if v.final_choice == "B")
        z = sum(1 for v in votes if v.final_choice == "no_preference")
        n = len(votes)

        # Borda-style: A vs B; no_preference doesn't vote.
        if a > b:
            winner = "A"
        elif b > a:
            winner = "B"
        else:
            winner = "tie"
        notes = f"a={a} b={b} no_pref={z} (n={n})"

        # 3-1-1 singleton-drop rule: if exactly one judge says no_pref and
        # the other two split, the no_pref is the singleton — winner remains
        # `tie` from the line above, so we then try the tiebreak judge.
        # Also: if winner is already decisive but a singleton vote disagrees,
        # we keep the majority — that's the standard Borda outcome.

        tiebreak_vote: JuryVote | None = None
        tb_cost = 0.0
        if winner == "tie" and self.config.tiebreak_provider:
            tiebreak_vote, tb_cost = await self._tiebreak(
                question, candidate_a, candidate_b,
                agent, goal_key, packet_id,
            )
            if tiebreak_vote.final_choice in ("A", "B"):
                winner = tiebreak_vote.final_choice
                notes += f" | tiebreak={tiebreak_vote.final_choice}"

        # Confidence: fraction of all judges (incl. tiebreak) backing the
        # winner. Position-inconsistent / no_preference votes count against.
        backing = 0
        total = n + (1 if tiebreak_vote is not None else 0)
        if winner in ("A", "B"):
            backing = sum(1 for v in votes if v.final_choice == winner)
            if tiebreak_vote and tiebreak_vote.final_choice == winner:
                backing += 1
        confidence = backing / total if total > 0 else 0.0

        return winner, confidence, notes, tiebreak_vote, tb_cost

    async def _tiebreak(
        self, question: str, candidate_a: str, candidate_b: str,
        agent: str, goal_key: str | None, packet_id: str | None,
    ) -> tuple[JuryVote, float]:
        """Single-round 4th judge that must pick A or B."""
        prov = self.config.tiebreak_provider
        assert prov is not None
        user = _format_pair("A", candidate_a, "B", candidate_b, question)
        req = build(
            system=TIEBREAK_SYSTEM,
            user=user,
            max_tokens=self.config.judge_max_tokens,
        )
        rr = await self.router.route(RouteRequest(
            req=req, role="jury_tiebreak", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            preferred_family=family_of(prov.split(":")[0]),
        ))
        parsed = _parse_json_block(rr.result.text) or {}
        choice = _normalize_choice(parsed.get("choice"))
        # Tiebreak isn't allowed to say no_preference — fall back to "A".
        if choice not in ("A", "B"):
            choice = "A"
        reasoning = str(parsed.get("reasoning", ""))[:500]
        cost = _cost_of(rr)
        vote = JuryVote(
            judge_label="tiebreak",
            judge_real_provider=rr.provider_key,
            real_model=rr.model_id,
            real_family=family_of(rr.provider_key),
            raw_choice_1=choice, raw_choice_2=choice,
            final_choice=choice, swap_consistent=True,
            reasoning_1=reasoning, reasoning_2="",
            cost_usd=cost,
        )
        return vote, cost

    # ── Audit ────────────────────────────────────────────────────────

    def _dump_audit(self, session_id: str, result: JuryResult,
                    goal_key: str | None, packet_id: str | None) -> None:
        path = self.config.transcripts_dir / f"jury-{session_id}.jsonl"
        try:
            with open(path, "w") as f:
                f.write(json.dumps({
                    "kind": "jury_session",
                    "session_id": session_id,
                    "goal_key": goal_key,
                    "packet_id": packet_id,
                    **result.to_audit_json(),
                }, indent=2, default=str))
        except Exception:
            pass
