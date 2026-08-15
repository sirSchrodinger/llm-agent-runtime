"""Telemetry — record every brain call.

Primary store: SQLite `telemetry` table (already in schema v1).
Secondary (opt-in via KARPATHY_OTEL=1 env): OpenTelemetry GenAI spans.

Why both?
  - SQLite is the single-host source of truth + dashboard substrate.
  - OTel spans give us a free Grafana/Tempo path if karpathy ever needs
    a remote observability backend.

Usage:
    from karpathy.core import telemetry
    with telemetry.record(
        agent="ideator",
        provider="anthropic",
        model="claude-opus-4-7",
        role="primary",
        goal_key="bsc-paper",
    ) as t:
        result = await provider.acomplete(...)
        t.tokens_in = result.tokens_in
        t.tokens_out = result.tokens_out
        t.cache_read_tokens = result.cache_read_tokens
        # cost/latency auto-computed on exit

`t.error = "..."` on failures.
"""
from __future__ import annotations

import datetime as dt
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from . import db
from .prices import cost_usd

OTEL_ENABLED = os.environ.get("KARPATHY_OTEL") == "1"

# OTel is intentionally optional. Import lazily so the dep stays optional.
_otel_tracer = None


def _otel():
    global _otel_tracer
    if not OTEL_ENABLED:
        return None
    if _otel_tracer is not None:
        return _otel_tracer
    try:
        from opentelemetry import trace  # type: ignore
        _otel_tracer = trace.get_tracer("karpathy")
    except ImportError:
        _otel_tracer = False  # don't re-attempt
    return _otel_tracer if _otel_tracer else None


@dataclass
class CallRecord:
    """Mutable record filled by the caller inside `record()`."""
    agent: str
    provider: str
    model: str
    role: str
    goal_key: str | None = None
    packet_id: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    error: str | None = None
    route_reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    # Auto-filled
    started_at: float = 0.0
    latency_ms: int = 0
    cost_usd: float = 0.0

    def provider_model(self) -> str:
        return f"{self.provider}:{self.model}"


@contextmanager
def record(
    agent: str,
    provider: str,
    model: str,
    role: str,
    *,
    goal_key: str | None = None,
    packet_id: str | None = None,
    route_reason: str = "",
):
    """Context manager that times + costs a brain call and writes one row."""
    rec = CallRecord(
        agent=agent, provider=provider, model=model, role=role,
        goal_key=goal_key, packet_id=packet_id, route_reason=route_reason,
    )
    rec.started_at = time.time()

    span = None
    tracer = _otel()
    if tracer:
        span = tracer.start_span(
            "karpathy.brain_call",
            attributes={
                "gen_ai.system": provider,
                "gen_ai.request.model": model,
                "gen_ai.operation.name": role,
                "karpathy.agent": agent,
                "karpathy.route_reason": route_reason,
            },
        )

    try:
        yield rec
    except Exception as e:
        rec.error = str(e)[:500]
        if span is not None:
            span.record_exception(e)
        raise
    finally:
        rec.latency_ms = int((time.time() - rec.started_at) * 1000)
        rec.cost_usd = cost_usd(
            rec.provider_model(),
            tokens_in=rec.tokens_in,
            tokens_out=rec.tokens_out,
            cache_read_tokens=rec.cache_read_tokens,
            cache_write_tokens=rec.cache_write_tokens,
        )

        if span is not None:
            span.set_attributes({
                "gen_ai.usage.input_tokens": rec.tokens_in,
                "gen_ai.usage.output_tokens": rec.tokens_out,
                "karpathy.cache_read_tokens": rec.cache_read_tokens,
                "karpathy.cache_write_tokens": rec.cache_write_tokens,
                "karpathy.cost_usd": rec.cost_usd,
                "karpathy.latency_ms": rec.latency_ms,
            })
            span.end()

        _persist(rec)


def _persist(rec: CallRecord) -> None:
    try:
        with db.conn() as c:
            c.execute(
                "INSERT INTO telemetry "
                "(ts, agent, provider, model, role, goal_key, packet_id, "
                " cost_usd, latency_ms, tokens_in, tokens_out, "
                " cache_hit_tokens, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                    rec.agent, rec.provider, rec.model, rec.role,
                    rec.goal_key, rec.packet_id,
                    rec.cost_usd, rec.latency_ms,
                    rec.tokens_in, rec.tokens_out,
                    rec.cache_read_tokens + rec.cache_write_tokens,
                    rec.error,
                ),
            )
    except Exception:
        # Telemetry must never break the agent. Swallow + ignore.
        pass


# ─── Aggregates (used by router quota watchdog + UI telemetry tab) ────


def usage_24h(provider: str | None = None) -> dict:
    """Sum tokens + cost across the last 24h, optionally filtered by provider."""
    q = (
        "SELECT COALESCE(SUM(cost_usd), 0) AS cost, "
        "       COALESCE(SUM(tokens_in), 0) AS tokens_in, "
        "       COALESCE(SUM(tokens_out), 0) AS tokens_out, "
        "       COUNT(*) AS calls "
        "FROM telemetry "
        "WHERE ts >= datetime('now', '-24 hours')"
    )
    args: tuple = ()
    if provider:
        q += " AND provider = ?"
        args = (provider,)
    with db.conn() as c:
        row = c.execute(q, args).fetchone()
        return dict(row)


def usage_window(hours: int) -> list[dict]:
    """Per-provider rollup over the last N hours."""
    with db.conn() as c:
        rows = c.execute(
            "SELECT provider, model, "
            "       COUNT(*) AS calls, "
            "       SUM(cost_usd) AS cost, "
            "       SUM(tokens_in) AS tokens_in, "
            "       SUM(tokens_out) AS tokens_out, "
            "       AVG(latency_ms) AS avg_latency_ms, "
            "       SUM(cache_hit_tokens) AS cache_tokens "
            "FROM telemetry "
            "WHERE ts >= datetime('now', ?) "
            "GROUP BY provider, model "
            "ORDER BY cost DESC",
            (f"-{hours} hours",),
        ).fetchall()
        return [dict(r) for r in rows]


def weekly_subscription_consumption(provider: str = "anthropic-sub") -> float:
    """Fraction of weekly subscription quota consumed (0.0 - 1.0).

    Anthropic Pro subscription has a rolling weekly quota for `claude -p` /
    Agent SDK calls. We approximate consumption by token count of calls
    tagged with this provider key. Returns 0.0 when we have no proxy data
    (we can't see Anthropic's billing directly).

    NOTE: Until 2026-06-15 the CLI shares the interactive pool — we estimate
    via tokens-in + tokens-out trajectory and a hand-tuned weekly cap.
    After 2026-06-15 Anthropic exposes Agent SDK rate-limit headers on
    responses — those should be used directly.
    """
    # Hand-tuned cap: Pro = ~10M tokens/week observed empirically (papers-net).
    WEEKLY_CAP = 10_000_000
    with db.conn() as c:
        row = c.execute(
            "SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS used "
            "FROM telemetry "
            "WHERE provider = ? "
            "AND ts >= datetime('now', '-7 days')",
            (provider,),
        ).fetchone()
        return min(1.0, row["used"] / WEEKLY_CAP)
