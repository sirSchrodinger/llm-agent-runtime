"""Goal CRUD — Faz 0 minimal. Decomposition (director.spawn) comes in Faz 3."""
from __future__ import annotations

import re
import secrets
from pathlib import Path

from . import db

ROOT = Path(__file__).resolve().parent.parent.parent
GOALS_DIR = ROOT / "goals"

VALID_TEMPLATES = {"research", "coding", "investigation", "routine", "ops", "meta"}
VALID_URGENCY = {"now", "this-week", "drift"}


def slugify(title: str) -> str:
    s = title.lower().strip()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:50] or "goal"


def make_key(title: str) -> str:
    base = slugify(title)
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM goals WHERE key = ?", (base,)).fetchone():
            return base
        suffix = secrets.token_hex(2)
        return f"{base}-{suffix}"


def add(
    title: str,
    *,
    template: str = "investigation",
    urgency: str = "drift",
    intake_raw: str = "",
    acceptance_criteria: str = "",
) -> str:
    if template not in VALID_TEMPLATES:
        raise ValueError(
            f"template must be one of {sorted(VALID_TEMPLATES)}, got {template!r}"
        )
    if urgency not in VALID_URGENCY:
        raise ValueError(
            f"urgency must be one of {sorted(VALID_URGENCY)}, got {urgency!r}"
        )
    key = make_key(title)
    goal_dir = GOALS_DIR / key
    (goal_dir / "packets").mkdir(parents=True, exist_ok=True)
    (goal_dir / "findings").mkdir(parents=True, exist_ok=True)
    (goal_dir / "transcripts").mkdir(parents=True, exist_ok=True)

    goal_md = goal_dir / "goal.md"
    goal_md.write_text(_render_goal_md(
        title=title, key=key, template=template, urgency=urgency,
        intake_raw=intake_raw, acceptance_criteria=acceptance_criteria,
    ))

    state_yaml = goal_dir / "state.yaml"
    state_yaml.write_text(
        f"key: {key}\n"
        f"status: active\n"
        f"template: {template}\n"
        f"urgency: {urgency}\n"
        f"created_at: {db.now()}\n"
    )

    ts = db.now()
    with db.conn() as c:
        c.execute(
            "INSERT INTO goals (key, title, template, status, urgency, "
            "acceptance_criteria, intake_raw, created_at, updated_at) "
            "VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (key, title, template, urgency, acceptance_criteria,
             intake_raw or title, ts, ts),
        )
        c.execute(
            "INSERT INTO events (kind, goal_key, payload_json, ts) "
            "VALUES ('goal_created', ?, '{}', ?)",
            (key, ts),
        )
    return key


def _render_goal_md(*, title, key, template, urgency, intake_raw,
                    acceptance_criteria) -> str:
    ac_block = acceptance_criteria.strip() or "_(not specified yet — director will infer)_"
    raw_block = intake_raw.strip() or "_(none — title is the spec)_"
    return (
        f"# {title}\n\n"
        f"- **key:** `{key}`\n"
        f"- **template:** {template}\n"
        f"- **urgency:** {urgency}\n"
        f"- **status:** active\n\n"
        f"## Acceptance criteria\n\n{ac_block}\n\n"
        f"## Raw intake (user statement)\n\n{raw_block}\n\n"
        f"## Notes\n\n"
        f"_Findings will accumulate in `findings/`, packet decompositions in "
        f"`packets/`. Director (Faz 3) will populate these._\n"
    )


def list_all(status: str | None = None) -> list[dict]:
    q = "SELECT key, title, template, status, urgency, created_at, updated_at FROM goals"
    args: tuple = ()
    if status:
        q += " WHERE status = ?"
        args = (status,)
    q += " ORDER BY updated_at DESC"
    with db.conn() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def set_status(key: str, new_status: str, *, cascade: bool = True) -> int:
    """Transition a goal's status. Pattern-11 fix: when goal becomes
    terminal (done/paused/abandoned), cascade open child packets to
    'archived' so they stop polluting deferred backlog.

    Returns count of packets cascaded.
    """
    VALID = {'active', 'paused', 'done', 'abandoned'}
    assert new_status in VALID, f"invalid goal status: {new_status}"
    ts = db.now()
    cascaded = 0
    with db.conn() as c:
        c.execute("UPDATE goals SET status=?, updated_at=? WHERE key=?",
                  (new_status, ts, key))
        if cascade and new_status in ('done', 'paused', 'abandoned'):
            cur = c.execute(
                "UPDATE packets SET status='abandoned', "
                "  notes=COALESCE(notes,'')||?, archived_at=?, updated_at=? "
                "WHERE goal_key=? AND status IN ('pending','running','deferred')",
                (f"\ngoal→{new_status} cascade {ts}", ts, ts, key),
            )
            cascaded = cur.rowcount
    return cascaded


def get(key: str) -> dict | None:
    with db.conn() as c:
        row = c.execute(
            "SELECT * FROM goals WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["packets"] = [
            dict(r) for r in c.execute(
                "SELECT id, type, title, status FROM packets "
                "WHERE goal_key = ? ORDER BY created_at",
                (key,),
            ).fetchall()
        ]
        return out
