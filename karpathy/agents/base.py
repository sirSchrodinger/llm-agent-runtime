"""BaseAgent — common scaffold for master / director / worker / ideator / etc.

Each agent has:
  - an agent_id (unique string, e.g. "master" or "worker" or "director:bsc-paper")
  - a role label
  - a `tick()` method (async)
  - last_tick_at + tick_count maintained in the `agent_state` table

Subclasses override `_tick_impl()` with their actual logic.
"""
from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from typing import Any

from ..core import db


class BaseAgent(ABC):
    """Base class for all karpathy agents.

    Subclasses MUST set `agent_id` and `role` (class attributes or in __init__)
    and implement `_tick_impl()` (async).
    """
    agent_id: str = ""
    role: str = ""

    def __init__(self, agent_id: str | None = None, role: str | None = None):
        if agent_id:
            self.agent_id = agent_id
        if role:
            self.role = role
        if not self.agent_id or not self.role:
            raise ValueError(
                f"{type(self).__name__} requires agent_id and role"
            )
        self._ensure_state_row()

    # ── State table ──────────────────────────────────────────────────

    def _ensure_state_row(self) -> None:
        ts = db.now()
        with db.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO agent_state "
                "(agent_id, role, status, last_tick_at, tick_count, updated_at) "
                "VALUES (?, ?, 'active', NULL, 0, ?)",
                (self.agent_id, self.role, ts),
            )

    def _record_tick(self, *, error: str | None = None) -> None:
        ts = db.now()
        with db.conn() as c:
            if error:
                c.execute(
                    "UPDATE agent_state SET last_tick_at = ?, tick_count = tick_count + 1, "
                    "updated_at = ?, notes = ? WHERE agent_id = ?",
                    (ts, ts, error[:500], self.agent_id),
                )
            else:
                # Clear any stale error note from a prior failed tick — otherwise a
                # single past exception (e.g. a one-off NameError) stays pinned in
                # agent_state.notes forever and makes a healthy, ticking agent read
                # as permanently dead. BUT preserve JSON state-notes (the mailer
                # stores sends_history in notes as '{...}') — only wipe plain-string
                # error notes.
                c.execute(
                    "UPDATE agent_state SET last_tick_at = ?, tick_count = tick_count + 1, "
                    "updated_at = ?, "
                    "notes = CASE WHEN notes LIKE '{%' THEN notes ELSE '' END "
                    "WHERE agent_id = ?",
                    (ts, ts, self.agent_id),
                )

    def state(self) -> dict[str, Any]:
        with db.conn() as c:
            row = c.execute(
                "SELECT * FROM agent_state WHERE agent_id = ?", (self.agent_id,)
            ).fetchone()
            return dict(row) if row else {}

    def is_active(self) -> bool:
        st = self.state()
        return st.get("status") == "active"

    def minutes_since_last_tick(self) -> float | None:
        st = self.state()
        if not st.get("last_tick_at"):
            return None
        last = dt.datetime.fromisoformat(st["last_tick_at"])
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.UTC)
        delta = dt.datetime.now(dt.UTC) - last
        return delta.total_seconds() / 60.0

    # ── Tick lifecycle ───────────────────────────────────────────────

    async def tick(self) -> dict[str, Any]:
        """Run one tick. Catches and records exceptions; agents should NOT
        let an LLM call failure crash the daemon."""
        if not self.is_active():
            return {"agent": self.agent_id, "skipped": True, "reason": "inactive"}
        result: dict[str, Any]
        try:
            result = await self._tick_impl()
            self._record_tick()
            result.setdefault("agent", self.agent_id)
            return result
        except Exception as e:
            self._record_tick(error=str(e))
            return {
                "agent": self.agent_id,
                "error": str(e)[:500],
                "type": type(e).__name__,
            }

    @abstractmethod
    async def _tick_impl(self) -> dict[str, Any]:
        """Subclass-specific tick body. Must return a JSON-serializable dict."""
        raise NotImplementedError

    # ── Log helper (uses telemetry's records via brain calls anyway) ─

    def log(self, msg: str) -> None:
        # Cheap stdout for now. Faz 6 wires this to the live UI feed.
        print(f"[{self.agent_id}] {msg}", flush=True)
