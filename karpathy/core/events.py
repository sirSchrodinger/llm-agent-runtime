"""Event bus — sync DB-based, simple by design.

Design choice (Faz 2): keep the bus SYNC + DB-poll for now. Async + WebSocket
fan-out is a Faz 6 concern (live UI). Until then, every component reads
the same SQLite event table.

Event kinds (extend liberally; no fixed schema enforced):
    goal_created
    goal_decomposed
    packet_pending
    packet_running
    packet_verified
    packet_failed
    packet_conflict
    thought_emitted
    notification_pending
    cost_throttle
    quota_warning
    master_ticked
    director_ticked
    worker_drained

Usage:
    events.emit("packet_pending", goal_key="bsc-paper", packet_id="X",
                payload={"reason": "fresh"})
    for ev in events.fetch_unhandled(handler_id="worker", kinds=["packet_pending"]):
        ...
    events.mark_handled([ev["id"] for ev in batch], handler_id="worker")
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any, Iterable

from . import db


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def emit(
    kind: str,
    *,
    goal_key: str | None = None,
    packet_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """Insert an event row. Returns the event id."""
    payload_json = json.dumps(payload or {}, default=str)
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO events (kind, goal_key, packet_id, payload_json, ts) "
            "VALUES (?, ?, ?, ?, ?)",
            (kind, goal_key, packet_id, payload_json, now()),
        )
        return int(cur.lastrowid)


def fetch_unhandled(
    *,
    handler_id: str | None = None,
    kinds: Iterable[str] | None = None,
    limit: int = 200,
) -> list[dict]:
    """Fetch events that haven't been marked handled by `handler_id` yet.

    Note: a single event may be processed by multiple handlers (workers AND
    director both want packet_pending). For now we use ONE shared
    handled_at column — events are "handled" once a handler claims them.
    A handler_id discriminator is logged for audit but not used for
    per-handler bookkeeping.

    If you need per-handler bookkeeping later, add a `events_handled
    (event_id, handler_id, ts)` table and filter against it.
    """
    q = "SELECT * FROM events WHERE handled_at IS NULL"
    args: list = []
    if kinds:
        ks = list(kinds)
        q += " AND kind IN (" + ",".join("?" * len(ks)) + ")"
        args.extend(ks)
    q += " ORDER BY id ASC LIMIT ?"
    args.append(limit)
    with db.conn() as c:
        rows = c.execute(q, args).fetchall()
        return [
            {
                **dict(r),
                "payload": json.loads(r["payload_json"] or "{}"),
            }
            for r in rows
        ]


def mark_handled(event_ids: Iterable[int], handler_id: str) -> int:
    """Mark a batch of events handled. Returns the number actually flipped."""
    ids = list(event_ids)
    if not ids:
        return 0
    ts = now()
    placeholders = ",".join("?" * len(ids))
    with db.conn() as c:
        cur = c.execute(
            f"UPDATE events "
            f"SET handled_at = ?, handler_id = ? "
            f"WHERE id IN ({placeholders}) AND handled_at IS NULL",
            (ts, handler_id, *ids),
        )
        return cur.rowcount


def has_hot(
    kind: str | None = None,
    *,
    handler_id: str | None = None,
) -> bool:
    """Quick check: are there unhandled events (optionally of a given kind)?

    Used by `karpathy-tick` to skip a worker drain when there's nothing
    pending."""
    q = "SELECT 1 FROM events WHERE handled_at IS NULL"
    args: list = []
    if kind:
        q += " AND kind = ?"
        args.append(kind)
    q += " LIMIT 1"
    with db.conn() as c:
        return c.execute(q, args).fetchone() is not None


def stats(window_min: int = 30) -> dict[str, Any]:
    """Rollup of recent event activity — for `karpathy status`."""
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=window_min)
              ).isoformat(timespec="seconds")
    with db.conn() as c:
        per_kind = c.execute(
            "SELECT kind, COUNT(*) AS n "
            "FROM events WHERE ts >= ? "
            "GROUP BY kind ORDER BY n DESC",
            (cutoff,),
        ).fetchall()
        unhandled = c.execute(
            "SELECT COUNT(*) AS n FROM events WHERE handled_at IS NULL"
        ).fetchone()
    return {
        "window_min": window_min,
        "unhandled": unhandled["n"],
        "per_kind": [dict(r) for r in per_kind],
    }


def archive_handled_older_than(hours: int = 24) -> int:
    """Delete handled events older than `hours`. Returns count deleted.

    Keep the table small. Audit trail lives in `master_decisions` +
    transcripts; the events table is just a queue."""
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
              ).isoformat(timespec="seconds")
    with db.conn() as c:
        cur = c.execute(
            "DELETE FROM events WHERE handled_at IS NOT NULL AND handled_at < ?",
            (cutoff,),
        )
        return cur.rowcount
