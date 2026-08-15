"""MoA — Mixture of Agents (Wang et al. 2024) + Self-MoA branch (2025).

Pattern (Mixed-MoA, default):
  Layer 1 (proposers) : N models answer the question independently.
  Layer 2 (refiners)  : N models each see ALL Layer-1 proposals
                        (anonymized A/B/C/…) + the question and produce a
                        refined answer.
  Aggregator          : a single high-quality model synthesizes the final
                        answer from Layer-2 refinements.

Self-MoA branch (config.self_moa = True):
  One dominant model is sampled N times with temperature jitter — Wang
  follow-up (Aksoy 2025) shows this beats Mixed-MoA by +6.6 LC win-rate
  when one model is strongly ahead, because Optimal-MoA = high quality,
  low diversity.

SMoA early-stop pruning (config.sparse_prune_top_k = K):
  After Layer 1 an additional judge sees all N proposals and selects the
  top-K. Layer 2 only sees those K. Saves Layer-2 tokens linearly in N-K.

The audit pattern, JSON parsing, and anonymization helpers are re-used
from `council.py` to keep the code-style consistent across brains.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import random
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .canonical import build
from .council import _anonymize, _parse_json_block
from .provider import family_of
from .router import RouteRequest, Router, TIER_T3


# ─── Prompts ──────────────────────────────────────────────────────────


PROPOSER_PROMPT = (
    "You are one proposer in a Mixture-of-Agents pipeline. Answer the "
    "question concisely and concretely. Do NOT mention that you are an "
    "AI or that this is a council; just produce the answer."
)

REFINER_PROMPT = (
    "You are a REFINER in a Mixture-of-Agents pipeline. Below is the user's "
    "question and several anonymous proposer answers (A, B, C, …). You do "
    "NOT know which model wrote which. Read all of them and produce ONE "
    "improved, refined answer that:\n"
    "  - keeps the strongest correct content from the proposals,\n"
    "  - fixes factual errors and weak reasoning,\n"
    "  - fills obvious gaps, removes redundancy,\n"
    "  - is self-contained (a reader should not need the proposals).\n"
    "Do not include meta-commentary about the proposals or the process."
)

AGGREGATOR_PROMPT = (
    "You are the AGGREGATOR of a Mixture-of-Agents pipeline. Below is the "
    "user's question and several refined answers (each produced by a "
    "different refiner, after they all saw a layer of independent "
    "proposals). Synthesize the FINAL answer:\n"
    "  - prioritize technical correctness, then completeness, then clarity,\n"
    "  - where refinements agree, state confidently;\n"
    "  - where they diverge, choose the most defensible position and note "
    "    the trade-off in one short sentence at most.\n"
    "Output the answer only — no meta-commentary."
)

PRUNE_PROMPT = (
    "You are the SMoA pruner. Below is the question and N anonymous "
    "proposals (A, B, …). Pick the top-{k} BEST proposals by technical "
    "correctness and completeness — discard the rest to save downstream "
    "compute. Output JSON: {{\"keep\": [\"A\", \"C\", ...], "
    "\"reason\": \"<≤1 sentence>\"}}"
)


# ─── Datastructures ──────────────────────────────────────────────────


@dataclass
class Proposal:
    label: str                 # anonymized A/B/C/…
    layer: int                 # 1 = proposer, 2 = refiner
    real_provider: str
    real_model: str
    text: str
    temperature: float | None = None
    cost_usd: float = 0.0


@dataclass
class MoAResult:
    question: str
    mode: str                  # "mixed" | "self"
    layer1_proposals: list[Proposal]
    layer2_refinements: list[Proposal]
    pruned_keep: list[str] = field(default_factory=list)
    pruner_reason: str = ""
    aggregated_text: str = ""
    aggregator_real_provider: str = ""
    aggregator_real_model: str = ""
    cost_usd_total: float = 0.0
    elapsed_sec: float = 0.0

    @property
    def final(self) -> str:
        return self.aggregated_text

    def to_audit_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["audited_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        return out


@dataclass
class MoAConfig:
    """MoA tunables. See module docstring for the two modes."""
    proposer_providers: list[str]
    refiner_providers: list[str] | None = None        # default = proposer_providers
    aggregator_provider: str = ""                     # router key for the final synth
    self_moa: bool = False
    self_moa_samples: int = 4
    self_moa_temperatures: tuple[float, ...] = (0.2, 0.5, 0.8, 1.0)
    sparse_prune_top_k: int | None = None             # SMoA pruner; None = disabled
    pruner_provider: str | None = None                # router key for the pruner judge
    transcripts_dir: Path = Path("transcripts/moa")
    max_layer_tokens: int = 2500
    aggregator_max_tokens: int = 4000


# ─── Helpers ─────────────────────────────────────────────────────────


def _cost_of(rr) -> float:
    from ..core.prices import cost_usd as _cost
    return _cost(
        f"{rr.provider_key}:{rr.model_id}",
        tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
        cache_read_tokens=rr.result.cache_read_tokens,
        cache_write_tokens=rr.result.cache_write_tokens,
    )


def _format_proposal_block(proposals: list[Proposal]) -> str:
    return "\n\n".join(f"### Proposal {p.label}\n{p.text}" for p in proposals)


# ─── Orchestrator ────────────────────────────────────────────────────


class MoA:
    """Mixture-of-Agents brain, executed against a `Router`.

    Usage:
        moa = MoA(router, MoAConfig(...))
        result = await moa.run(question="...", agent="ideator",
                               goal_key="paper-x")
        print(result.final)
    """

    def __init__(self, router: Router, config: MoAConfig):
        self.router = router
        self.config = config
        if not self.config.aggregator_provider:
            raise ValueError("MoAConfig.aggregator_provider required")
        if self.config.refiner_providers is None:
            self.config.refiner_providers = list(self.config.proposer_providers)
        if (self.config.sparse_prune_top_k is not None
                and self.config.pruner_provider is None):
            # default the pruner to the aggregator if none given
            self.config.pruner_provider = self.config.aggregator_provider
        self.config.transcripts_dir.mkdir(parents=True, exist_ok=True)

    # ── Public entrypoint ────────────────────────────────────────────

    async def run(
        self,
        *,
        question: str,
        agent: str,
        goal_key: str | None = None,
        packet_id: str | None = None,
    ) -> MoAResult:
        started = dt.datetime.now(dt.UTC).timestamp()
        session_id = secrets.token_hex(6)
        cost_total = 0.0

        # 1) Layer 1 proposers — either Mixed (N providers) or Self (N samples).
        if self.config.self_moa:
            layer1, c = await self._layer1_self(
                question, agent, goal_key, packet_id,
            )
            mode = "self"
        else:
            layer1, c = await self._layer1_mixed(
                question, agent, goal_key, packet_id,
            )
            mode = "mixed"
        cost_total += c

        # 2) Optional SMoA sparse-prune.
        pruned_keep: list[str] = [p.label for p in layer1]
        pruner_reason = ""
        layer1_for_refiners = layer1
        if (self.config.sparse_prune_top_k is not None
                and len(layer1) > self.config.sparse_prune_top_k):
            kept_labels, pruner_reason, prune_cost = await self._prune(
                question, layer1, agent, goal_key, packet_id,
            )
            if kept_labels:
                pruned_keep = kept_labels
                layer1_for_refiners = [p for p in layer1 if p.label in kept_labels]
            cost_total += prune_cost

        # 3) Layer 2 refiners — each refiner sees the (pruned) Layer-1 set.
        layer2, c = await self._layer2(
            question, layer1_for_refiners, agent, goal_key, packet_id,
        )
        cost_total += c

        # 4) Aggregator — synthesize the final answer.
        agg_text, agg_provider, agg_model, c = await self._aggregate(
            question, layer2, agent, goal_key, packet_id,
        )
        cost_total += c

        result = MoAResult(
            question=question,
            mode=mode,
            layer1_proposals=layer1,
            layer2_refinements=layer2,
            pruned_keep=pruned_keep,
            pruner_reason=pruner_reason,
            aggregated_text=agg_text,
            aggregator_real_provider=agg_provider,
            aggregator_real_model=agg_model,
            cost_usd_total=round(cost_total, 6),
            elapsed_sec=round(dt.datetime.now(dt.UTC).timestamp() - started, 3),
        )
        self._dump_audit(session_id, result, goal_key, packet_id)
        return result

    # ── Layer 1 — Mixed-MoA ──────────────────────────────────────────

    async def _layer1_mixed(self, question, agent, goal_key, packet_id):
        labelled = _anonymize(list(self.config.proposer_providers))

        async def _one(provider_key: str, label: str):
            req = build(
                system=PROPOSER_PROMPT,
                user=question,
                max_tokens=self.config.max_layer_tokens,
            )
            rr = await self.router.route(RouteRequest(
                req=req, role="moa_layer1", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(provider_key.split(":")[0]),
            ))
            cost = _cost_of(rr)
            return Proposal(
                label=label, layer=1,
                real_provider=rr.provider_key, real_model=rr.model_id,
                text=rr.result.text.strip(), cost_usd=cost,
            ), cost

        tasks = [_one(p, lbl) for p, lbl in labelled]
        return await self._gather(tasks)

    # ── Layer 1 — Self-MoA ───────────────────────────────────────────

    async def _layer1_self(self, question, agent, goal_key, packet_id):
        """Single dominant model, N samples with temperature jitter.

        Adapters that ignore the `temperature` hint still get distinct calls
        because we seed random into `extra` — at worst we degrade to identical
        outputs and the next layer's refiner deduplicates trivially.
        """
        provider_key = self.config.proposer_providers[0]
        n = max(1, self.config.self_moa_samples)
        temps = list(self.config.self_moa_temperatures)
        labels = ["A", "B", "C", "D", "E", "F", "G", "H"][:n]

        async def _one(idx: int, label: str):
            temp = temps[idx % len(temps)]
            req = build(
                system=PROPOSER_PROMPT,
                user=question,
                max_tokens=self.config.max_layer_tokens,
                temperature=temp,
                extra={"sample_idx": idx, "sample_seed": random.randint(1, 2**31)},
            )
            rr = await self.router.route(RouteRequest(
                req=req, role="moa_layer1_self", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(provider_key.split(":")[0]),
            ))
            cost = _cost_of(rr)
            return Proposal(
                label=label, layer=1,
                real_provider=rr.provider_key, real_model=rr.model_id,
                text=rr.result.text.strip(),
                temperature=temp, cost_usd=cost,
            ), cost

        tasks = [_one(i, lbl) for i, lbl in enumerate(labels)]
        return await self._gather(tasks)

    # ── Optional SMoA pruner ─────────────────────────────────────────

    async def _prune(self, question, layer1, agent, goal_key, packet_id):
        k = self.config.sparse_prune_top_k
        assert k is not None
        prov = self.config.pruner_provider
        assert prov is not None
        block = _format_proposal_block(layer1)
        user = f"## question\n{question}\n\n## proposals\n{block}"
        req = build(
            system=PRUNE_PROMPT.format(k=k),
            user=user,
            max_tokens=400,
        )
        rr = await self.router.route(RouteRequest(
            req=req, role="moa_prune", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            preferred_family=family_of(prov.split(":")[0]),
        ))
        cost = _cost_of(rr)
        parsed = _parse_json_block(rr.result.text) or {}
        kept = [str(x) for x in (parsed.get("keep") or [])][:k]
        reason = str(parsed.get("reason", ""))[:300]
        valid_labels = {p.label for p in layer1}
        kept = [k_ for k_ in kept if k_ in valid_labels]
        return kept, reason, cost

    # ── Layer 2 — refiners ───────────────────────────────────────────

    async def _layer2(self, question, layer1, agent, goal_key, packet_id):
        block = _format_proposal_block(layer1)
        user = f"## question\n{question}\n\n## anonymous proposals\n{block}"
        labelled = _anonymize(list(self.config.refiner_providers or []))

        async def _one(provider_key: str, label: str):
            req = build(
                system=REFINER_PROMPT,
                user=user,
                max_tokens=self.config.max_layer_tokens,
            )
            rr = await self.router.route(RouteRequest(
                req=req, role="moa_layer2", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T3,
                preferred_family=family_of(provider_key.split(":")[0]),
            ))
            cost = _cost_of(rr)
            return Proposal(
                label=label, layer=2,
                real_provider=rr.provider_key, real_model=rr.model_id,
                text=rr.result.text.strip(), cost_usd=cost,
            ), cost

        tasks = [_one(p, lbl) for p, lbl in labelled]
        return await self._gather(tasks)

    # ── Aggregator ───────────────────────────────────────────────────

    async def _aggregate(self, question, layer2, agent, goal_key, packet_id):
        block = "\n\n".join(
            f"### Refinement {p.label}\n{p.text}" for p in layer2
        )
        user = f"## question\n{question}\n\n## refined answers\n{block}"
        req = build(
            system=AGGREGATOR_PROMPT,
            user=user,
            max_tokens=self.config.aggregator_max_tokens,
        )
        prov = self.config.aggregator_provider
        rr = await self.router.route(RouteRequest(
            req=req, role="moa_aggregate", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            preferred_family=family_of(prov.split(":")[0]),
        ))
        cost = _cost_of(rr)
        return rr.result.text.strip(), rr.provider_key, rr.model_id, cost

    # ── Internals ────────────────────────────────────────────────────

    async def _gather(self, tasks):
        """Run tasks concurrently, drop exceptions, accumulate cost."""
        results = await asyncio.gather(*tasks, return_exceptions=True)
        out: list[Proposal] = []
        cost_sum = 0.0
        for r in results:
            if isinstance(r, Exception):
                continue
            p, c = r
            out.append(p)
            cost_sum += c
        return out, cost_sum

    def _dump_audit(self, session_id: str, result: MoAResult,
                    goal_key: str | None, packet_id: str | None) -> None:
        path = self.config.transcripts_dir / f"moa-{session_id}.jsonl"
        try:
            with open(path, "w") as f:
                f.write(json.dumps({
                    "kind": "moa_session",
                    "session_id": session_id,
                    "goal_key": goal_key,
                    "packet_id": packet_id,
                    **result.to_audit_json(),
                }, indent=2, default=str))
        except Exception:
            pass
