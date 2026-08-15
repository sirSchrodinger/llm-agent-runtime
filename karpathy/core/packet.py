"""Packet CRUD — sub-task primitive under goals.

In Faz 2 packets are added manually (`karpathy packet add ...`). In Faz 3
the per-goal Director auto-spawns them.

Lifecycle:
    pending → running → verified | failed | deferred → archived

Packet body lives at `goals/<goal-key>/packets/<packet-id>.md`.
"""
from __future__ import annotations

import secrets
from pathlib import Path

from . import db, events
from .goal import GOALS_DIR

VALID_TYPES = {
    "compute", "literature", "discussion", "action",
    "verify-cite", "address-critic", "fill-gap", "explore",
}
VALID_STATUSES = {"pending", "running", "verified", "failed",
                  "deferred", "archived"}


def make_id(goal_key: str) -> str:
    return f"{goal_key[:30]}-{secrets.token_hex(3)}"


def add(
    goal_key: str,
    *,
    title: str,
    body: str = "",
    type: str = "compute",
    assigned_to: str = "",
    verify_by: str = "",
    depends_on: str = "",
    parent_packet_id: str | None = None,
    spawned_by: str = "user",
) -> str:
    """Create a packet under a goal. Returns the packet id."""
    if type not in VALID_TYPES:
        raise ValueError(f"type must be one of {sorted(VALID_TYPES)}, got {type!r}")
    with db.conn() as c:
        goal = c.execute(
            "SELECT key FROM goals WHERE key = ?", (goal_key,)
        ).fetchone()
        if goal is None:
            raise ValueError(f"no such goal: {goal_key!r}")

    pid = make_id(goal_key)
    body_dir = GOALS_DIR / goal_key / "packets"
    body_dir.mkdir(parents=True, exist_ok=True)
    body_path = body_dir / f"{pid}.md"
    body_path.write_text(_render_packet_md(
        packet_id=pid, goal_key=goal_key, title=title, type=type, body=body,
    ))

    ts = db.now()
    with db.conn() as c:
        c.execute(
            "INSERT INTO packets "
            "(id, goal_key, type, title, body_path, assigned_to, verify_by, "
            " depends_on, status, parent_packet_id, spawned_by, "
            " created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (pid, goal_key, type, title, str(body_path),
             assigned_to, verify_by, depends_on,
             parent_packet_id, spawned_by, ts, ts),
        )

    events.emit("packet_pending", goal_key=goal_key, packet_id=pid)
    return pid


def _render_packet_md(*, packet_id, goal_key, title, type, body) -> str:
    body_txt = body.strip() or "_(no body — caller should fill in)_"
    return (
        f"# {title}\n\n"
        f"- **id:** `{packet_id}`\n"
        f"- **goal:** `{goal_key}`\n"
        f"- **type:** {type}\n"
        f"- **status:** pending\n\n"
        f"## Body\n\n{body_txt}\n"
    )


def get(packet_id: str) -> dict | None:
    with db.conn() as c:
        row = c.execute("SELECT * FROM packets WHERE id = ?",
                        (packet_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        try:
            out["body"] = Path(out["body_path"]).read_text()
        except Exception:
            out["body"] = ""
        out["findings"] = [
            dict(r) for r in c.execute(
                "SELECT * FROM findings WHERE packet_id = ? ORDER BY created_at",
                (packet_id,),
            ).fetchall()
        ]
        return out


def list_by_goal(goal_key: str, status: str | None = None) -> list[dict]:
    q = ("SELECT id, type, title, status, assigned_to, created_at "
         "FROM packets WHERE goal_key = ?")
    args: tuple = (goal_key,)
    if status:
        q += " AND status = ?"
        args = args + (status,)
    q += " ORDER BY created_at"
    with db.conn() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def list_pending(limit: int = 50) -> list[dict]:
    """Pending packets across active goals — drained by Worker.

    Filters out packets whose owning goal is paused/done so worker never
    burns council calls on goals the user has shelved.
    """
    with db.conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT p.id, p.goal_key, p.type, p.title, p.body_path, "
            "       p.assigned_to, p.verify_by, p.depends_on, p.created_at "
            "FROM packets p "
            "JOIN goals g ON g.key = p.goal_key "
            "WHERE p.status = 'pending' AND g.status = 'active' "
            "ORDER BY p.created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()]


def set_status(packet_id: str, status: str, *, notes: str = "") -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}")
    ts = db.now()
    with db.conn() as c:
        c.execute(
            "UPDATE packets SET status = ?, updated_at = ?, "
            "attempts = attempts + (CASE WHEN ? = 'running' THEN 1 ELSE 0 END), "
            "notes = CASE WHEN ? != '' THEN ? ELSE notes END "
            "WHERE id = ?",
            (status, ts, status, notes, notes, packet_id),
        )
    if status == "running":
        events.emit("packet_running", packet_id=packet_id)
    elif status == "verified":
        events.emit("packet_verified", packet_id=packet_id)
    elif status == "failed":
        events.emit("packet_failed", packet_id=packet_id)


def write_finding(
    packet_id: str,
    *,
    role: str,
    agent: str,
    target: str,
    content: str,
    status: str = "ok",
    cost_usd: float = 0.0,
    duration_sec: float = 0.0,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cache_hit_ratio: float | None = None,
) -> int:
    """Persist a finding (primary or verify output)."""
    pkt = get(packet_id)
    if pkt is None:
        raise ValueError(f"no such packet: {packet_id}")

    findings_dir = GOALS_DIR / pkt["goal_key"] / "findings"
    findings_dir.mkdir(parents=True, exist_ok=True)
    content_path = findings_dir / f"{packet_id}-{role}.md"
    content_path.write_text(
        f"# {role} — {packet_id}\n\n"
        f"- **agent:** {agent}\n"
        f"- **target:** {target}\n"
        f"- **status:** {status}\n"
        f"- **cost_usd:** {cost_usd:.6f}\n"
        f"- **duration_sec:** {duration_sec:.2f}\n\n"
        f"---\n\n{content.strip()}\n"
    )

    ts = db.now()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO findings "
            "(packet_id, role, agent, target, content_path, status, "
            " cost_usd, duration_sec, tokens_in, tokens_out, "
            " cache_hit_ratio, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (packet_id, role, agent, target, str(content_path), status,
             cost_usd, duration_sec, tokens_in, tokens_out,
             cache_hit_ratio, ts),
        )
        return int(cur.lastrowid)
