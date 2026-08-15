"""Master agent — top-level "what should I do today" tick.

Faz 2 minimal version:
  - Snapshot active goals + open packets + recent event activity.
  - Update `master_state` row with current priority + timestamps.
  - Emit `master_ticked` event.

Faz 3+ extension:
  - Use the council to pick the highest-leverage goal each tick.
  - Spawn Director agents for active goals (governance).
  - Recommend pause/resume based on drift.

This file is intentionally LEAN — Master's job is choosing what matters,
not doing the work. Workers (Faz 2.4) actually run packets.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from ..core import db, events
from .base import BaseAgent


class Master(BaseAgent):
    agent_id = "master"
    role = "master"

    # `agent_state` row (created by BaseAgent.__init__) is the master's
    # state record. Current priority lives in agent_state.focus.

    async def _tick_impl(self) -> dict[str, Any]:
        ts = db.now()
        # 1. Recover stuck-running packets first (subprocess died, DB stayed running).
        recovered = self._recover_stuck_running()
        # 2. Retry transient failures (attempts < 3, claude CLI failed / timeout / etc.).
        retried = self._retry_transient_failures()
        # 3. Stall watchdog: emit HIGH thought if any active goal has gone silent.
        self._detect_stall()
        # 4. Self-metrics snapshot — 22 metric capture + SLO breach detection.
        try:
            from ..core import metrics
            n_rows = metrics.snapshot()
            n_breaches = metrics.evaluate_slos()
            if n_rows or n_breaches:
                self.log(f"metrics: {n_rows} rows, {n_breaches} SLO breach(es)")
        except Exception as e:
            self.log(f"metrics snapshot failed (non-fatal): {e}")
        snapshot = self._snapshot()

        # In Faz 2 minimal: just pick the most-recent active goal as priority.
        # In Faz 3 a council call here decides.
        priority = (
            snapshot["active_goals"][0]["key"]
            if snapshot["active_goals"] else ""
        )

        # priority stored on the agent_state row (focus column)
        with db.conn() as c:
            c.execute(
                "UPDATE agent_state SET focus = ?, updated_at = ? "
                "WHERE agent_id = 'master'",
                (priority, ts),
            )

        events.emit("master_ticked", payload={
            "priority": priority,
            "active_goals": len(snapshot["active_goals"]),
            "pending_packets": snapshot["pending_packets_count"],
        })

        self.log(
            f"tick: {len(snapshot['active_goals'])} active goals, "
            f"{snapshot['pending_packets_count']} pending packets, "
            f"priority={priority or '(none)'}"
        )

        return {
            "priority": priority,
            "active_goals": snapshot["active_goals"][:5],
            "pending_packets": snapshot["pending_packets_count"],
            "recent_event_kinds": snapshot["recent_event_kinds"],
        }

    def _recover_stuck_running(self, max_minutes: int = 20) -> int:
        """A 'running' packet should finish in <10min (systemd timeout=600s).
        If status='running' AND updated_at < now - max_minutes, the worker
        subprocess died/crashed — flip to 'failed' with a stuck note so
        _retry_transient_failures can promote it back to pending.
        """
        n = 0
        with db.conn() as c:
            cutoff = (dt.datetime.now(dt.UTC)
                      - dt.timedelta(minutes=max_minutes)).isoformat(timespec="seconds")
            stuck = c.execute(
                "SELECT id FROM packets WHERE status='running' AND updated_at < ?",
                (cutoff,),
            ).fetchall()
            for r in stuck:
                c.execute(
                    "UPDATE packets SET status='failed', updated_at=?, "
                    "notes='stuck running >20m, auto-recovered' WHERE id=?",
                    (db.now(), r["id"]),
                )
                n += 1
        if n:
            self.log(f"recovered {n} stuck-running packet(s) → failed (will retry)")
        return n

    def _retry_transient_failures(self) -> int:
        """Promote failed packets back to pending when failure was transient
        and we haven't burned 3 attempts yet.

        Transient markers in notes:
          - 'claude CLI failed'
          - 'timeout'
          - 'rate_limit' / 'ratelimit'
          - 'empty response'
          - 'connection'
        """
        markers = (
            "claude CLI failed", "timeout", "rate_limit", "ratelimit",
            "empty response", "connection", "stuck running",
            "trusted directory", "reading additional input",
        )
        n = 0
        with db.conn() as c:
            failed = c.execute(
                "SELECT p.id, p.notes, p.attempts FROM packets p "
                "JOIN goals g ON g.key=p.goal_key "
                "WHERE p.status='failed' AND p.attempts < 3 "
                "  AND g.status='active'"
            ).fetchall()
            for r in failed:
                notes = (r["notes"] or "").lower()
                if any(m in notes for m in markers):
                    c.execute(
                        "UPDATE packets SET status='pending', updated_at=? WHERE id=?",
                        (db.now(), r["id"]),
                    )
                    n += 1
        if n:
            self.log(f"retried {n} transient-failed packet(s)")
        return n

    def _detect_stall(self, silence_minutes: int = 90, alert_cooldown_h: int = 6) -> int:
        """For each active goal: if no packet has been verified/updated in
        `silence_minutes` AND it has open work (pending/running/deferred), emit
        a HIGH alert thought so mailer surfaces it. Avoid spam via cooldown.
        """
        n = 0
        cutoff = (dt.datetime.now(dt.UTC)
                  - dt.timedelta(minutes=silence_minutes)).isoformat(timespec="seconds")
        cooldown_cutoff = (dt.datetime.now(dt.UTC)
                           - dt.timedelta(hours=alert_cooldown_h)).isoformat(timespec="seconds")
        with db.conn() as c:
            active = c.execute(
                "SELECT key, title, created_at FROM goals WHERE status='active'"
            ).fetchall()
            for g in active:
                # Pattern-7 fix: clamp by goal age. New goals (created <
                # silence window) cannot be "stalled". Previously emitted
                # false-positive HIGH alert within 2.5 min of goal creation.
                if g["created_at"] and g["created_at"] > cutoff:
                    continue
                last_progress = c.execute(
                    "SELECT MAX(updated_at) AS m FROM packets "
                    "WHERE goal_key=? AND status IN ('verified','failed','running')",
                    (g["key"],),
                ).fetchone()["m"]
                if last_progress and last_progress > cutoff:
                    continue
                open_n = c.execute(
                    "SELECT COUNT(*) AS n FROM packets WHERE goal_key=? "
                    "AND status IN ('pending','running','deferred')",
                    (g["key"],),
                ).fetchone()["n"]
                if open_n == 0:
                    continue
                # Avoid spam: skip if a stall thought already exists in cooldown window
                recent = c.execute(
                    "SELECT id FROM thoughts WHERE goal_key=? AND kind='stall' "
                    "AND ts > ?",
                    (g["key"], cooldown_cutoff),
                ).fetchone()
                if recent:
                    continue
                ts = db.now()
                title = f"Stall: {g['title'][:50]} — {silence_minutes}m no progress"
                body = (f"Goal '{g['key']}' has {open_n} open packets but no "
                        f"verified/failed/running update since {last_progress or 'never'}. "
                        f"Daemon may be deadlocked; check packet states + telemetry errors.")
                c.execute(
                    "INSERT INTO thoughts "
                    "(ts, source, goal_key, kind, priority, title, body, status, surfaced_at) "
                    "VALUES (?, 'master:stall_watchdog', ?, 'stall', 'high', ?, ?, 'surfaced', ?)",
                    (ts, g["key"], title, body, ts),
                )
                self.log(f"⚠ STALL detected on {g['key']} — HIGH thought emitted")
                n += 1
        return n

    def _snapshot(self) -> dict:
        with db.conn() as c:
            active_goals = [dict(r) for r in c.execute(
                "SELECT key, title, template, urgency, updated_at "
                "FROM goals WHERE status = 'active' "
                "ORDER BY "
                "  CASE urgency "
                "    WHEN 'now' THEN 0 "
                "    WHEN 'this-week' THEN 1 "
                "    WHEN 'drift' THEN 2 "
                "    ELSE 3 END, "
                "  updated_at DESC"
            ).fetchall()]
            pp_count = c.execute(
                "SELECT COUNT(*) AS n FROM packets WHERE status = 'pending'"
            ).fetchone()["n"]
            recent = [dict(r) for r in c.execute(
                "SELECT kind, COUNT(*) AS n FROM events "
                "WHERE ts >= datetime('now', '-30 minutes') "
                "GROUP BY kind ORDER BY n DESC"
            ).fetchall()]
        return {
            "active_goals": active_goals,
            "pending_packets_count": pp_count,
            "recent_event_kinds": recent,
        }

    def current_priority(self) -> str:
        st = self.state()
        return st.get("focus") or ""
