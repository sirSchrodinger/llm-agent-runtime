"""Council — Karpathy LLM Council 3-stage with 5 research-driven fixes.

References (from karpathy Faz 1 research synthesis, 21 May 2026):
  - karpathy/llm-council (Nov 2025) — original 3-stage propose/rank/chair.
  - karpathy/llm-council#3 — Chairman over-influence: #1 design defect.
  - Zheng et al. MT-Bench (arXiv:2306.05685) — anonymization mandatory
    (10-25% self-preference inflation, 30% position-bias swing without).
  - Council Mode (arXiv:2604.02923, Apr 2026) — triage classifier + structured
    agreement/disagreement synthesis.
  - Stanford Virtual Lab (Zou 2024-2026) — dedicated adversarial-critic role.
  - Reasoning-Tree Auditing (arXiv:2602.09341) — store full trace, not just
    final, both for audit and future training data.

The five fixes over Karpathy's vibe-coded baseline:
  1. Triage gate up front — easy → single model; complex/high-stake → full council.
  2. Anonymized peer-rank (Voter A/B/C/D random map per call).
  3. Chairman = editor, not decider. Rotates each session. Logs the delta
     between Chairman's pick and peer-rank top-1.
  4. Persona-conditioned proposers (skeptic / domain-expert / generalist /
     contrarian). Avoids Self-MoA-style collapse.
  5. Adversarial-critic seat. Doesn't propose; only attacks others'
     proposals. Catches silent-consensus failure ("12 Angry AI Agents").

Output:
  - The synthesized final answer (string).
  - Full reasoning-tree audit (proposals, anonymized ranks, critic attack,
    chairman pick + delta) dumped as JSON to a transcript file.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import random
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .canonical import build
from .provider import family_of
from .router import RouteRequest, Router, TIER_T2, TIER_T3
from .types import CallResult, ProviderError
from ..core.user_context import with_user_context


# ─── Personas (one for each proposer seat) ────────────────────────────


PERSONAS = {
    "generalist": (
        "You are a generalist senior engineer/researcher. Read the question "
        "and produce the most reasonable, well-rounded answer. Default to "
        "concrete examples and clear structure."
    ),
    "domain_expert": (
        "You are a domain expert with 15+ years in the specific field of "
        "this question. Bring depth: technical precision, named references, "
        "edge cases the generalist will miss."
    ),
    "skeptic": (
        "You are a skeptic. Your job is to PROBE the question itself before "
        "answering — what assumptions are hidden, what's the strongest "
        "counter-position, where does common wisdom fail? Answer ONLY after "
        "addressing these."
    ),
    "contrarian": (
        "You are a contrarian. The 'obvious' answer is often wrong or "
        "incomplete. Produce an answer that takes the *less common* view "
        "when it has merit, or that significantly reframes the question."
    ),
}

CRITIC_PROMPT = (
    "You are the adversarial CRITIC of a multi-LLM council. You do NOT "
    "propose your own answer. Read the question and the proposals below. "
    "For EACH proposal, identify the strongest 1-2 attacks: factual errors, "
    "missing edge cases, hidden assumptions, weak reasoning steps. Be "
    "specific. End with a one-line 'critic verdict: <proposal_id> least "
    "defensible' picking the WEAKEST proposal.\n\n"
    "Output JSON: {\"attacks\": [{\"proposal\": \"A\", \"attack\": \"...\"}, ...], "
    "\"weakest\": \"A\"}"
)

VOTER_PROMPT = (
    "You are a voter on a council. Below are anonymous proposals from peers. "
    "You do NOT know which model wrote which. Read the question, all "
    "proposals, and the critic's attack notes. Rank the proposals from "
    "BEST (1) to WORST. Use technical correctness + completeness as the "
    "PRIMARY criterion, style and brevity as tie-breakers. Justify your "
    "top pick in ≤2 sentences.\n\n"
    "Output JSON: {\"rank\": [\"<id1>\", \"<id2>\", ...], "
    "\"top_pick\": \"<id>\", \"top_pick_reason\": \"...\"}"
)

CHAIRMAN_PROMPT = (
    "You are the CHAIRMAN-EDITOR of a council. Your job is to SYNTHESIZE — "
    "NOT to pick. You see anonymous proposals + critic's attacks + the "
    "voters' rank matrix. The peer-rank top-1 is the council's primary "
    "endorsement; your synthesis MUST use it as the spine. You may borrow "
    "specific strong points from lower-ranked proposals to fix flaws the "
    "critic identified. If you DEPART from the peer-rank top-1 (e.g. you "
    "see a factual error in it), state explicitly and justify in one "
    "sentence labelled `CHAIRMAN OVERRIDE:`.\n\n"
    "Produce the final synthesized answer to the user's original question. "
    "End with a metadata fence:\n"
    "```meta\n"
    "primary_spine: <proposal_id>\n"
    "borrowed_from: <comma-separated ids or 'none'>\n"
    "chairman_override: <yes|no>\n"
    "```"
)

TRIAGE_PROMPT = (
    "Classify this question into ONE of: SIMPLE | COMPLEX | HIGH_STAKE.\n"
    "  SIMPLE      : a single competent model can answer (factual lookup, "
    "                short code snippet, well-known explanation).\n"
    "  COMPLEX     : multiple valid approaches, subtle correctness concerns, "
    "                worth a council.\n"
    "  HIGH_STAKE  : decision affects production / paper / large blast "
    "                radius — needs council + critic + jury post-check.\n"
    "Output JSON: {\"tier\": \"SIMPLE|COMPLEX|HIGH_STAKE\", "
    "\"reason\": \"<≤1 sentence>\"}"
)


# ─── Datastructures ──────────────────────────────────────────────────


@dataclass
class Proposal:
    proposer_label: str          # "A" / "B" / "C" / "D" (anonymous, random per session)
    persona: str
    real_provider: str           # the actual provider key (for audit only)
    real_model: str
    text: str
    cost_usd: float = 0.0
    latency_ms: int = 0


@dataclass
class CriticReport:
    attacks: list[dict[str, str]]          # [{"proposal": "A", "attack": "..."}, ...]
    weakest: str
    real_provider: str = ""
    real_model: str = ""
    cost_usd: float = 0.0
    latency_ms: int = 0


@dataclass
class Vote:
    voter_label: str               # voter index (1/2/3/...)
    real_provider: str
    real_model: str
    rank: list[str]                # ordered proposer labels (best first)
    top_pick: str
    top_pick_reason: str
    cost_usd: float = 0.0
    latency_ms: int = 0


@dataclass
class CouncilResult:
    question: str
    triage_tier: str
    proposals: list[Proposal]
    critic: CriticReport | None
    votes: list[Vote]
    peer_top1: str                          # peer-rank winner (anonymized label)
    chairman_text: str
    chairman_picked_spine: str | None
    chairman_override: bool
    chairman_real_provider: str
    chairman_real_model: str
    cost_usd_total: float
    elapsed_sec: float

    @property
    def final(self) -> str:
        return self.chairman_text

    def to_audit_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["audited_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        return out


# ─── Helpers ─────────────────────────────────────────────────────────


def _parse_json_block(text: str) -> dict | None:
    """Lenient JSON extraction from an LLM response."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    m = re.search(r"\{[^{}]*?(?:\{[^{}]*\}[^{}]*?)*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return None


def _anonymize(providers: list[str]) -> list[tuple[str, str]]:
    """Map provider keys to anonymous labels (A/B/C/D/E) randomly."""
    labels = ["A", "B", "C", "D", "E", "F"]
    pairs = list(zip(providers, labels[:len(providers)]))
    random.shuffle(pairs)
    return pairs


def _chairman_rotation_pick(council_session_id: str, candidates: list[str]) -> str:
    """Deterministically rotate Chairman by session id hash."""
    if not candidates:
        raise ValueError("no candidates for chairman")
    h = int.from_bytes(council_session_id.encode()[:8].ljust(8, b"\0"), "big")
    return candidates[h % len(candidates)]


# ─── Council orchestrator ────────────────────────────────────────────


@dataclass
class CouncilConfig:
    """Tunable knobs for a council run."""
    proposer_providers: list[str]        # router keys, one per persona seat
    proposer_personas: list[str]         # parallel to proposer_providers
    voter_providers: list[str]           # router keys for voters (3 disjoint family)
    critic_provider: str                 # router key for the adversarial critic
    chairman_pool: list[str]             # router keys eligible to chair
    triage_provider: str                 # cheap router key for triage classify
    transcripts_dir: Path
    enable_triage: bool = True
    enable_critic: bool = True
    enable_voters: bool = True


class Council:
    """Karpathy-style council, executed against a `Router`.

    Usage:
        council = Council(router, config)
        result = await council.ask(question="...", agent="ideator",
                                   goal_key="bsc-paper")
        print(result.final)
    """

    def __init__(self, router: Router, config: CouncilConfig):
        self.router = router
        self.config = config
        self.config.transcripts_dir.mkdir(parents=True, exist_ok=True)

    # ── Public entrypoint ────────────────────────────────────────────

    async def ask(
        self,
        *,
        question: str,
        agent: str,
        goal_key: str | None = None,
        packet_id: str | None = None,
        force_tier: str | None = None,
    ) -> CouncilResult:
        started = dt.datetime.now(dt.UTC).timestamp()
        cost_total = 0.0
        session_id = secrets.token_hex(6)

        # 1) Triage
        if force_tier:
            triage_tier = force_tier
        elif self.config.enable_triage:
            triage_tier, triage_cost = await self._triage(question, agent, goal_key, packet_id)
            cost_total += triage_cost
        else:
            triage_tier = "COMPLEX"
        self._current_tier = triage_tier

        if triage_tier == "SIMPLE":
            return await self._simple_path(question, agent, goal_key, packet_id,
                                           started, session_id, cost_total)

        # 2) Proposers in parallel
        proposals, prop_cost = await self._propose(
            question, agent, goal_key, packet_id, session_id,
        )
        cost_total += prop_cost

        # 3) Critic (skipped if SIMPLE or critic disabled)
        critic: CriticReport | None = None
        if self.config.enable_critic and triage_tier != "SIMPLE":
            critic, crit_cost = await self._critique(
                question, proposals, agent, goal_key, packet_id,
            )
            cost_total += crit_cost

        # 4) Voters
        votes: list[Vote] = []
        if self.config.enable_voters:
            votes, vote_cost = await self._vote(
                question, proposals, critic, agent, goal_key, packet_id,
            )
            cost_total += vote_cost

        peer_top1 = self._aggregate_rank(votes, proposals)

        # 5) Chairman synthesis (editor, not decider)
        chairman_text, chair_meta, chair_provider, chair_model, chair_cost = (
            await self._chairman_synthesize(
                question, proposals, critic, votes, peer_top1,
                agent, goal_key, packet_id, session_id,
            )
        )
        cost_total += chair_cost

        result = CouncilResult(
            question=question,
            triage_tier=triage_tier,
            proposals=proposals,
            critic=critic,
            votes=votes,
            peer_top1=peer_top1,
            chairman_text=chairman_text,
            chairman_picked_spine=chair_meta.get("primary_spine"),
            chairman_override=str(chair_meta.get("chairman_override", "no")).lower() == "yes",
            chairman_real_provider=chair_provider,
            chairman_real_model=chair_model,
            cost_usd_total=round(cost_total, 6),
            elapsed_sec=round(dt.datetime.now(dt.UTC).timestamp() - started, 3),
        )
        self._dump_audit(session_id, result, goal_key, packet_id)
        return result

    # ── Stages ───────────────────────────────────────────────────────

    async def _triage(self, question, agent, goal_key, packet_id) -> tuple[str, float]:
        req = build(
            system=with_user_context(TRIAGE_PROMPT),
            user=question,
            max_tokens=200,
        )
        rr = await self.router.route(RouteRequest(
            req=req, role="council_triage", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference="T2",
        ))
        parsed = _parse_json_block(rr.result.text) or {}
        tier = parsed.get("tier", "COMPLEX").upper()
        if tier not in ("SIMPLE", "COMPLEX", "HIGH_STAKE"):
            tier = "COMPLEX"
        from .. core.prices import cost_usd as _cost
        return tier, _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )

    async def _propose(self, question, agent, goal_key, packet_id,
                       session_id) -> tuple[list[Proposal], float]:
        seats = list(zip(self.config.proposer_providers,
                         self.config.proposer_personas))
        labelled = _anonymize([s[0] for s in seats])
        label_to_provider = {label: provider for provider, label in labelled}
        provider_to_persona = dict(seats)

        async def _one(provider_key: str, persona_key: str, label: str) -> tuple[Proposal, float]:
            persona = PERSONAS.get(persona_key, PERSONAS["generalist"])
            system = (
                persona + "\n\nProduce ONE concise answer. End it cleanly; "
                "do not output meta-commentary about your role."
            )
            req = build(system=with_user_context(system), user=question, max_tokens=2500)
            rr = await self.router.route(RouteRequest(
                req=req, role="council_propose", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(provider_key.split(":")[0]),
            ))
            from ..core.prices import cost_usd as _cost
            cost = _cost(
                f"{rr.provider_key}:{rr.model_id}",
                tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
                cache_read_tokens=rr.result.cache_read_tokens,
                cache_write_tokens=rr.result.cache_write_tokens,
            )
            return Proposal(
                proposer_label=label,
                persona=persona_key,
                real_provider=rr.provider_key,
                real_model=rr.model_id,
                text=rr.result.text.strip(),
                cost_usd=cost,
            ), cost

        tasks = []
        for provider, label in labelled:
            persona_key = provider_to_persona[provider]
            tasks.append(_one(provider, persona_key, label))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        proposals: list[Proposal] = []
        cost_sum = 0.0
        for r in results:
            if isinstance(r, Exception):
                continue
            p, c = r
            proposals.append(p)
            cost_sum += c
        return proposals, cost_sum

    async def _critique(self, question, proposals, agent, goal_key,
                        packet_id) -> tuple[CriticReport, float]:
        block = "\n\n".join(
            f"### Proposal {p.proposer_label}\n{p.text}" for p in proposals
        )
        user = f"## question\n{question}\n\n## proposals\n{block}"
        req = build(system=with_user_context(CRITIC_PROMPT), user=user, max_tokens=2000)
        rr = await self.router.route(RouteRequest(
            req=req, role="council_critic", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            requires_quality=(getattr(self, "_current_tier", "") == "HIGH_STAKE"),
        ))
        parsed = _parse_json_block(rr.result.text) or {}
        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )
        return CriticReport(
            attacks=parsed.get("attacks", []) or [],
            weakest=str(parsed.get("weakest", "")),
            real_provider=rr.provider_key,
            real_model=rr.model_id,
            cost_usd=cost,
        ), cost

    async def _vote(self, question, proposals, critic, agent,
                    goal_key, packet_id) -> tuple[list[Vote], float]:
        block = "\n\n".join(
            f"### Proposal {p.proposer_label}\n{p.text}" for p in proposals
        )
        critic_block = ""
        if critic and critic.attacks:
            attacks_str = "\n".join(
                f"- attack on {a.get('proposal')}: {a.get('attack')}"
                for a in critic.attacks
            )
            critic_block = (f"\n\n## critic's attacks\n{attacks_str}\n"
                            f"weakest: {critic.weakest}")
        user = (
            f"## question\n{question}\n\n"
            f"## anonymous proposals\n{block}{critic_block}"
        )

        async def _one(voter_key: str, idx: int) -> tuple[Vote, float]:
            req = build(system=with_user_context(VOTER_PROMPT), user=user, max_tokens=600)
            rr = await self.router.route(RouteRequest(
                req=req, role="council_vote", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(voter_key.split(":")[0]),
            ))
            parsed = _parse_json_block(rr.result.text) or {}
            from ..core.prices import cost_usd as _cost
            cost = _cost(
                f"{rr.provider_key}:{rr.model_id}",
                tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
                cache_read_tokens=rr.result.cache_read_tokens,
                cache_write_tokens=rr.result.cache_write_tokens,
            )
            return Vote(
                voter_label=str(idx),
                real_provider=rr.provider_key,
                real_model=rr.model_id,
                rank=[str(r) for r in (parsed.get("rank") or [])],
                top_pick=str(parsed.get("top_pick", "")),
                top_pick_reason=str(parsed.get("top_pick_reason", ""))[:500],
                cost_usd=cost,
            ), cost

        tasks = [_one(v, i + 1) for i, v in enumerate(self.config.voter_providers)]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        votes: list[Vote] = []
        cost_sum = 0.0
        for r in results:
            if isinstance(r, Exception):
                continue
            v, c = r
            votes.append(v)
            cost_sum += c
        return votes, cost_sum

    def _aggregate_rank(self, votes: list[Vote], proposals: list[Proposal]) -> str:
        """Borda count over voter ranks. Ties broken by top_pick frequency."""
        if not votes:
            return proposals[0].proposer_label if proposals else ""
        labels = [p.proposer_label for p in proposals]
        borda = {lbl: 0 for lbl in labels}
        top_pick_counts = {lbl: 0 for lbl in labels}
        for vote in votes:
            for i, lbl in enumerate(vote.rank):
                if lbl in borda:
                    borda[lbl] += len(labels) - i
            if vote.top_pick in top_pick_counts:
                top_pick_counts[vote.top_pick] += 1
        return max(
            labels,
            key=lambda l: (borda[l], top_pick_counts[l]),
        )

    async def _chairman_synthesize(
        self, question, proposals, critic, votes, peer_top1,
        agent, goal_key, packet_id, session_id,
    ) -> tuple[str, dict[str, str], str, str, float]:
        chair_key = _chairman_rotation_pick(session_id, self.config.chairman_pool)
        prop_block = "\n\n".join(
            f"### Proposal {p.proposer_label} (persona: {p.persona})\n{p.text}"
            for p in proposals
        )
        critic_block = ""
        if critic and critic.attacks:
            attacks_str = "\n".join(
                f"- attack on {a.get('proposal')}: {a.get('attack')}"
                for a in critic.attacks
            )
            critic_block = f"\n\n## critic's attacks\n{attacks_str}"

        vote_block = ""
        if votes:
            vote_block = "\n\n## voters' rank matrix\n" + "\n".join(
                f"- voter {v.voter_label}: rank={v.rank}, top={v.top_pick} "
                f"because {v.top_pick_reason[:120]}"
                for v in votes
            )

        user = (
            f"## question\n{question}\n\n"
            f"## anonymous proposals\n{prop_block}"
            f"{critic_block}{vote_block}\n\n"
            f"## peer-rank top-1\n{peer_top1}\n\n"
            "Synthesize the final answer. Honor the peer-rank top-1 as the "
            "primary spine; borrow strong points from others; deviate ONLY "
            "with explicit `CHAIRMAN OVERRIDE:` justification."
        )
        req = build(system=with_user_context(CHAIRMAN_PROMPT), user=user, max_tokens=4000)
        rr = await self.router.route(RouteRequest(
            req=req, role="council_chairman", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            requires_quality=(getattr(self, "_current_tier", "") == "HIGH_STAKE"),
            preferred_family=family_of(chair_key.split(":")[0]),
        ))
        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )

        text = rr.result.text
        meta_match = re.search(r"```meta\s*(.*?)```", text, re.DOTALL)
        meta: dict[str, str] = {}
        if meta_match:
            for line in meta_match.group(1).strip().splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip()
            text_clean = text[:meta_match.start()].rstrip()
        else:
            text_clean = text.rstrip()
        return text_clean, meta, rr.provider_key, rr.model_id, cost

    # ── SIMPLE-path bypass ────────────────────────────────────────────

    async def _simple_path(self, question, agent, goal_key, packet_id,
                           started, session_id, cost_total) -> CouncilResult:
        req = build(
            system=with_user_context(
                "Answer the question directly and concisely. "
                "No meta-commentary about being an AI."
            ),
            user=question,
            max_tokens=2000,
        )
        rr = await self.router.route(RouteRequest(
            req=req, role="council_simple", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T2,
        ))
        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )
        proposals = [Proposal(
            proposer_label="A", persona="simple_path",
            real_provider=rr.provider_key, real_model=rr.model_id,
            text=rr.result.text.strip(), cost_usd=cost,
        )]
        result = CouncilResult(
            question=question,
            triage_tier="SIMPLE",
            proposals=proposals,
            critic=None,
            votes=[],
            peer_top1="A",
            chairman_text=rr.result.text.strip(),
            chairman_picked_spine="A",
            chairman_override=False,
            chairman_real_provider=rr.provider_key,
            chairman_real_model=rr.model_id,
            cost_usd_total=round(cost_total + cost, 6),
            elapsed_sec=round(dt.datetime.now(dt.UTC).timestamp() - started, 3),
        )
        self._dump_audit(session_id, result, goal_key, packet_id)
        return result

    # ── Audit ────────────────────────────────────────────────────────

    def _dump_audit(self, session_id: str, result: CouncilResult,
                    goal_key: str | None, packet_id: str | None) -> None:
        path = self.config.transcripts_dir / f"council-{session_id}.jsonl"
        try:
            with open(path, "w") as f:
                f.write(json.dumps({
                    "kind": "council_session",
                    "session_id": session_id,
                    "goal_key": goal_key,
                    "packet_id": packet_id,
                    **result.to_audit_json(),
                }, indent=2, default=str))
        except Exception:
            pass
