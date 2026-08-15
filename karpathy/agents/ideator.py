"""Ideator — background spontaneous-thought loop.

Runs every 15-30 min (cooldown-gated). Reads system state (telemetry,
active goals, recent findings, memory_episodic) and emits THOUGHTS into
the `thoughts` table. Narrator (4.1) decides which to surface.

This is the keystone for the autonomous-assistant pivot:
the ideator is karpathy's "running background thinking" while Alperen
sleeps / works / is away. Quality matters but volume must stay low —
hence the cheap-model preference (claude_sub:haiku → deepseek-v4-flash).

Thought kinds (mirrors `thoughts` table.kind):
  - observation : neutral pattern noticed
  - proposal    : suggestion (would translate to a packet if acted)
  - alert       : something risky / breaking / stale
  - cross-link  : two goals / threads connect
  - self-improve: karpathy improving itself (meta template input)
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from ..brains.canonical import build
from ..brains.factory import build_default_router
from ..brains.router import RouteRequest, TIER_T2
from ..core import db
from ..core.user_context import with_user_context
from .base import BaseAgent


COOLDOWN_MIN_DEFAULT = 15
THOUGHTS_PER_TICK = 4           # cap — don't spam
TELEMETRY_LOOKBACK_HOURS = 24
EPISODIC_LOOKBACK = 30          # rows


IDEATOR_SYSTEM = (
    "You are the IDEATOR brain of karpathy — Alperen's autonomous personal "
    "agent. You are KARPATHY's background mind. While Alperen is away you "
    "scan the system's state and emit short, specific THOUGHTS that the "
    "Narrator can surface or that may seed future goals/packets.\n\n"
    "Output is JSON only — NO prose:\n"
    "{\n"
    "  \"thoughts\": [\n"
    "    {\n"
    "      \"kind\": \"observation|proposal|alert|cross-link|self-improve\",\n"
    "      \"priority\": \"high|med|low\",\n"
    "      \"title\": \"<≤60 chars\",\n"
    "      \"body\": \"<2-4 sentences, SPECIFIC. Cite IDs, numbers, "
    "                paths. No vague 'something might' phrasing.>\",\n"
    "      \"goal_key\": \"<optional — goal this thought belongs to>\"\n"
    "    }\n"
    "  ]\n"
    "}\n\n"
    "Quality bar:\n"
    " 1. SPECIFIC — every thought cites concrete state (goal_key, packet_id, "
    "    telemetry number, file path, error string).\n"
    " 2. ACTIONABLE — a thought either describes a real risk, or proposes a "
    "    next packet/goal, or notices a real cross-link. No 'might want to "
    "    consider' filler.\n"
    " 3. HONEST — if the recent state shows karpathy is mostly idle, say "
    "    that as one low-priority observation; don't fabricate activity.\n"
    " 4. PRIORITY DISCIPLINE — high = surface now (stuck job, real "
    "    deadline, broken state). med = worth Alperen's attention this "
    "    week. low = neutral background log.\n"
    " 5. AT MOST 4 thoughts per scan. Quality beats quantity."
)


class Ideator(BaseAgent):
    agent_id = "ideator"
    role = "ideator"

    def __init__(self, *, cooldown_min: int = COOLDOWN_MIN_DEFAULT, router=None):
        super().__init__()
        self.cooldown_min = cooldown_min
        self._router = router or build_default_router()[0]

    async def _tick_impl(self) -> dict[str, Any]:
        # Cooldown — only run if last tick was long enough ago.
        last = self.minutes_since_last_tick()
        if last is not None and last < self.cooldown_min:
            return {
                "skipped": True,
                "reason": f"cooldown — {round(last, 1)} min since last tick "
                          f"(min {self.cooldown_min})",
            }

        snapshot = self._snapshot()
        if not snapshot["has_signal"]:
            # Genuinely idle — emit one low-priority observation, no LLM call.
            self._store_thought({
                "kind": "observation",
                "priority": "low",
                "title": "system idle",
                "body": (f"0 active goals, 0 pending packets, 0 thoughts in "
                         f"last 24h. Ready when Alperen brings work."),
                "goal_key": None,
            })
            return {"emitted": 1, "skipped_llm": True}

        thoughts = await self._emit_via_llm(snapshot)
        for th in thoughts[:THOUGHTS_PER_TICK]:
            self._store_thought(th)
        return {
            "emitted": len(thoughts[:THOUGHTS_PER_TICK]),
            "snapshot_summary": {
                "active_goals": len(snapshot["active_goals"]),
                "pending_packets": snapshot["pending_packets"],
                "telemetry_calls_24h": snapshot["telemetry"]["calls"],
                "deferred_packets": snapshot["deferred_packets"],
                "failed_packets_24h": snapshot["failed_packets_24h"],
            },
        }

    # ── snapshot ─────────────────────────────────────────────────────

    def _snapshot(self) -> dict[str, Any]:
        with db.conn() as c:
            active_goals = [dict(r) for r in c.execute(
                "SELECT key, title, template, urgency, updated_at "
                "FROM goals WHERE status='active' "
                "ORDER BY updated_at DESC LIMIT 10"
            ).fetchall()]
            pending = c.execute(
                "SELECT COUNT(*) AS n FROM packets WHERE status='pending'"
            ).fetchone()["n"]
            deferred = c.execute(
                "SELECT COUNT(*) AS n FROM packets WHERE status='deferred'"
            ).fetchone()["n"]
            failed_24h = c.execute(
                "SELECT COUNT(*) AS n FROM packets WHERE status='failed' "
                "AND updated_at >= datetime('now', '-24 hours')"
            ).fetchone()["n"]
            recent_findings = [dict(r) for r in c.execute(
                "SELECT f.packet_id, f.role, f.agent, f.status, f.cost_usd, "
                "       p.goal_key, p.title "
                "FROM findings f JOIN packets p ON p.id = f.packet_id "
                "WHERE f.created_at >= datetime('now', '-24 hours') "
                "ORDER BY f.created_at DESC LIMIT 15"
            ).fetchall()]
            episodic = [dict(r) for r in c.execute(
                "SELECT goal_key, content, ts FROM memory_episodic "
                "ORDER BY id DESC LIMIT ?", (EPISODIC_LOOKBACK,)
            ).fetchall()]
            telemetry = dict(c.execute(
                "SELECT COUNT(*) AS calls, "
                "       COALESCE(SUM(cost_usd), 0) AS cost, "
                "       COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                "       COALESCE(SUM(tokens_out), 0) AS tokens_out "
                "FROM telemetry "
                "WHERE ts >= datetime('now', ?)",
                (f"-{TELEMETRY_LOOKBACK_HOURS} hours",),
            ).fetchone())
            recent_thoughts = [dict(r) for r in c.execute(
                "SELECT kind, priority, title, status, ts FROM thoughts "
                "ORDER BY id DESC LIMIT 10"
            ).fetchall()]

        has_signal = bool(
            active_goals or pending or deferred or failed_24h
            or recent_findings or telemetry["calls"]
        )
        return {
            "has_signal": has_signal,
            "active_goals": active_goals,
            "pending_packets": pending,
            "deferred_packets": deferred,
            "failed_packets_24h": failed_24h,
            "recent_findings": recent_findings,
            "episodic": episodic,
            "telemetry": telemetry,
            "recent_thoughts": recent_thoughts,
        }

    # ── LLM emission ─────────────────────────────────────────────────

    async def _emit_via_llm(self, snapshot: dict) -> list[dict]:
        user = self._render_user_block(snapshot)
        req = build(system=with_user_context(IDEATOR_SYSTEM), user=user, max_tokens=1800)

        try:
            rr = await self._router.route(RouteRequest(
                req=req, role="ideator_scan", agent=self.agent_id,
                tier_preference=TIER_T2,           # cheap model preferred
                preferred_family="anthropic",       # claude_sub:haiku first
            ))
        except Exception as e:
            self.log(f"ideator route FAILED: {e}")
            return []

        return _parse_thoughts(rr.result.text)

    def _render_user_block(self, snapshot: dict) -> str:
        # Compact text — keep prompt cheap.
        lines: list[str] = []
        lines.append("## active goals")
        for g in snapshot["active_goals"][:6]:
            lines.append(
                f"- {g['key']}  ({g['template']}, urgency={g['urgency']}, "
                f"updated={g['updated_at']})  — {g['title'][:80]}"
            )
        if not snapshot["active_goals"]:
            lines.append("(none)")

        lines.append(f"\n## packet counts")
        lines.append(f"- pending: {snapshot['pending_packets']}")
        lines.append(f"- deferred (med, awaiting approval): {snapshot['deferred_packets']}")
        lines.append(f"- failed in last 24h: {snapshot['failed_packets_24h']}")

        lines.append(f"\n## telemetry last 24h")
        t = snapshot["telemetry"]
        lines.append(
            f"- {t['calls']} brain calls  "
            f"${t['cost']:.4f}  "
            f"{t['tokens_in']} in / {t['tokens_out']} out"
        )

        lines.append(f"\n## recent findings (last 24h, max 10)")
        for f in snapshot["recent_findings"][:10]:
            lines.append(
                f"- [{f['status']}] {f['role']} on {f['packet_id'][:35]}  "
                f"({f['goal_key'][:30]})"
            )
        if not snapshot["recent_findings"]:
            lines.append("(no findings)")

        lines.append(f"\n## recent ideator thoughts (avoid duplicates)")
        for th in snapshot["recent_thoughts"][:6]:
            lines.append(
                f"- [{th['priority']}] {th['kind']}: {th['title']} "
                f"({th['status']})"
            )
        if not snapshot["recent_thoughts"]:
            lines.append("(none)")

        lines.append(
            "\n## task\nEmit at most 4 thoughts per the JSON schema. "
            "Skip categories where you have nothing genuinely SPECIFIC + "
            "ACTIONABLE to say."
        )
        return "\n".join(lines)

    # ── persist ──────────────────────────────────────────────────────

    def _store_thought(self, th: dict) -> int:
        ts = db.now()
        kind = th.get("kind") or "observation"
        if kind not in ("observation", "proposal", "alert", "cross-link",
                        "self-improve"):
            kind = "observation"
        priority = (th.get("priority") or "med").lower()
        if priority not in ("high", "med", "low"):
            priority = "med"
        with db.conn() as c:
            cur = c.execute(
                "INSERT INTO thoughts (ts, source, goal_key, kind, priority, "
                "                      title, body, status) "
                "VALUES (?, 'ideator', ?, ?, ?, ?, ?, 'pending')",
                (ts, th.get("goal_key") or None, kind, priority,
                 str(th.get("title", ""))[:200],
                 str(th.get("body", ""))[:4000]),
            )
            return int(cur.lastrowid)


def _parse_thoughts(text: str) -> list[dict]:
    # JSON fence first, then bare object.
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [m.group(1)] if m else []
    if not candidates:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            candidates.append(m.group(0))
    for c in candidates:
        try:
            obj = json.loads(c)
            thoughts = obj.get("thoughts") or []
            if isinstance(thoughts, list):
                return [t for t in thoughts if isinstance(t, dict) and t.get("title")]
        except json.JSONDecodeError:
            continue
    return []
