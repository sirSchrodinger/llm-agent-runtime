"""Narrator — surfaces thoughts to Alperen.

Faz 4 minimal: stdout + write surfaced-thoughts log file.
Faz 6 will wire this to /inbox UI + Telegram bot.

Priority policy (configurable):
  high : surface IMMEDIATELY (stdout + log; eventually push)
  med  : queue for /inbox (no immediate surface)
  low  : DB-only; visible via `karpathy thoughts list`

Frequency cap:
  - high : max N per day (default 5) to avoid alert fatigue.
  - med  : no cap (queued, Alperen reads when ready).
  - low  : no cap.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from ..core import db
from .base import BaseAgent


SURFACED_LOG = Path(__file__).resolve().parent.parent.parent / "goals" / "_narrator" / "surfaced.log"
DAILY_HIGH_CAP_DEFAULT = 5

# HIGH thoughts of these kinds ALWAYS surface — they carry deliverables,
# approval requests, blocked-on-human asks, and stall alerts. Routing them
# through the routine daily budget let them silently rot once the budget was
# spent on noisier alerts (the exact deadlock that hid finished work).
PRIORITY_KINDS = ("deliverable", "approval", "blocked", "stall")


class Narrator(BaseAgent):
    agent_id = "narrator"
    role = "narrator"

    def __init__(self, *, daily_high_cap: int = DAILY_HIGH_CAP_DEFAULT):
        super().__init__()
        self.daily_high_cap = daily_high_cap
        SURFACED_LOG.parent.mkdir(parents=True, exist_ok=True)

    async def _tick_impl(self) -> dict[str, Any]:
        # 1) High priority — count today's surface budget.
        today_iso = dt.datetime.now(dt.UTC).date().isoformat()
        qmarks = ",".join("?" * len(PRIORITY_KINDS))
        with db.conn() as c:
            high_surfaced_today = c.execute(
                "SELECT COUNT(*) AS n FROM thoughts "
                "WHERE priority = 'high' "
                "AND status = 'surfaced' "
                "AND surfaced_at >= ?",
                (today_iso,),
            ).fetchone()["n"]
            # Priority-kind HIGH thoughts surface unconditionally (no budget gate).
            priority_high = [dict(r) for r in c.execute(
                f"SELECT * FROM thoughts "
                f"WHERE status = 'pending' AND priority = 'high' "
                f"AND kind IN ({qmarks}) ORDER BY id ASC", PRIORITY_KINDS
            ).fetchall()]
        budget = max(0, self.daily_high_cap - high_surfaced_today)

        with db.conn() as c:
            # Routine HIGH thoughts respect the daily budget.
            routine_high = [dict(r) for r in c.execute(
                f"SELECT * FROM thoughts "
                f"WHERE status = 'pending' AND priority = 'high' "
                f"AND kind NOT IN ({qmarks}) "
                f"ORDER BY id ASC LIMIT ?", (*PRIORITY_KINDS, budget)
            ).fetchall()]
            pending_med = [dict(r) for r in c.execute(
                "SELECT * FROM thoughts "
                "WHERE status = 'pending' AND priority = 'med' "
                "ORDER BY id ASC LIMIT 50"
            ).fetchall()]

        surfaced_high = 0
        for th in priority_high + routine_high:
            self._surface(th)
            surfaced_high += 1

        # MED thoughts just flip to surfaced (queued for inbox view).
        queued_med = 0
        if pending_med:
            ts = db.now()
            with db.conn() as c:
                for th in pending_med:
                    c.execute(
                        "UPDATE thoughts SET status='surfaced', surfaced_at=? "
                        "WHERE id = ?", (ts, th["id"]),
                    )
                    queued_med += 1

        return {
            "surfaced_high": surfaced_high,
            "queued_med": queued_med,
            "high_budget_remaining": max(0, budget - surfaced_high),
            "daily_high_cap": self.daily_high_cap,
        }

    def _surface(self, th: dict) -> None:
        line = (
            f"[{dt.datetime.now(dt.UTC).isoformat(timespec='seconds')}] "
            f"HIGH · {th['kind']} · {th['title']}\n"
            f"  {th['body'][:500]}\n"
        )
        self.log(f"surface HIGH thought {th['id']}: {th['title']}")
        try:
            with open(SURFACED_LOG, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass
        ts = db.now()
        with db.conn() as c:
            c.execute(
                "UPDATE thoughts SET status='surfaced', surfaced_at=? "
                "WHERE id = ?", (ts, th["id"]),
            )
