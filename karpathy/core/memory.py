"""Procedural + semantic long-term memory — wired into the director prompt.

The memory_procedural / memory_semantic tables shipped in the schema from day
one but were never read or written by any agent (only ideator read
memory_episodic). This module activates memory_procedural as karpathy's
accumulating "lessons learned" layer:

  WRITE — the director may emit a `lessons` array in its decomposition JSON
    when it learns a durable, goal-agnostic methodology insight. add_procedural
    upserts by pattern_name (no duplicates) and prunes to MAX_PROCEDURAL rows.
  READ — render_procedural() injects a BOUNDED top-K block into the director
    system prompt every tick, so past lessons shape future decompositions.

Safety guardrails ("zararı yoksa"):
  - render is hard-capped (top-K + char budget) → no prompt bloat, bounded
    cost, bounded blast radius if a bad lesson slips in.
  - write upserts by pattern_name and prunes the weakest rows → the table
    cannot grow unbounded or fill with duplicates.
  - a lesson whose fail_count outruns its success_count is hidden from render
    → a rule that proves harmful self-suppresses instead of poisoning goals.
"""
from __future__ import annotations

from . import db

MAX_PROCEDURAL = 40        # hard cap on stored lessons; weakest pruned beyond this
RENDER_LIMIT = 8           # max lessons injected into a prompt
RENDER_CHAR_BUDGET = 1800  # max chars of lessons block in a prompt
HIDE_IF_NET_FAIL = 3       # hide a lesson once fail_count - success_count >= this


# ── write ────────────────────────────────────────────────────────────

def add_procedural(pattern_name: str, description: str, content: str = "") -> None:
    """Upsert a methodology lesson. Dedups by pattern_name; prunes to cap."""
    pattern_name = (pattern_name or "").strip()[:80]
    if not pattern_name:
        return
    description = (description or "").strip()[:300]
    content = (content or "").strip()[:1200]
    with db.conn() as c:
        row = c.execute(
            "SELECT id FROM memory_procedural WHERE pattern_name = ?",
            (pattern_name,),
        ).fetchone()
        if row:
            c.execute(
                "UPDATE memory_procedural SET description = ?, content = ? WHERE id = ?",
                (description, content, row["id"]),
            )
        else:
            c.execute(
                "INSERT INTO memory_procedural "
                "(pattern_name, description, content, success_count, fail_count, created_at) "
                "VALUES (?, ?, ?, 0, 0, ?)",
                (pattern_name, description, content, db.now()),
            )
        _prune(c)


def _prune(c) -> None:
    n = c.execute("SELECT COUNT(*) AS n FROM memory_procedural").fetchone()["n"]
    if n <= MAX_PROCEDURAL:
        return
    # Drop the weakest: lowest net score, then least-recently-used / oldest.
    c.execute(
        "DELETE FROM memory_procedural WHERE id IN ("
        "  SELECT id FROM memory_procedural "
        "  ORDER BY (success_count - fail_count) ASC, "
        "           COALESCE(last_used_at, created_at) ASC "
        "  LIMIT ?)",
        (n - MAX_PROCEDURAL,),
    )


def mark_used(pattern_names) -> None:
    """Touch last_used_at so recently-applied lessons stay fresh in render."""
    pattern_names = [p for p in (pattern_names or []) if p]
    if not pattern_names:
        return
    ts = db.now()
    with db.conn() as c:
        for pn in pattern_names:
            c.execute(
                "UPDATE memory_procedural SET last_used_at = ? WHERE pattern_name = ?",
                (ts, pn),
            )


def record_outcome(pattern_name: str, ok: bool) -> None:
    """Increment success/fail for a lesson — lets harmful lessons self-suppress."""
    col = "success_count" if ok else "fail_count"
    with db.conn() as c:
        c.execute(
            f"UPDATE memory_procedural SET {col} = {col} + 1 WHERE pattern_name = ?",
            (pattern_name,),
        )


def add_semantic(entity: str, predicate: str, obj: str,
                 source: str = "director", confidence: float = 0.8) -> None:
    """Store a fact triple (entity, predicate, object). Currently write-only;
    kept for the director's optional factual notes."""
    with db.conn() as c:
        c.execute(
            "INSERT INTO memory_semantic "
            "(entity, predicate, object, source, confidence, ts) VALUES (?, ?, ?, ?, ?, ?)",
            ((entity or "")[:120], (predicate or "")[:80], (obj or "")[:300],
             (source or "")[:40], float(confidence), db.now()),
        )


# ── read ─────────────────────────────────────────────────────────────

def render_procedural(limit: int = RENDER_LIMIT,
                      char_budget: int = RENDER_CHAR_BUDGET) -> str:
    """Bounded markdown block of top lessons, for prompt injection. Side
    effect: marks the rendered lessons as used. Returns '' if none."""
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT pattern_name, description, content, success_count, fail_count "
            "FROM memory_procedural "
            "WHERE (fail_count - success_count) < ? "
            "ORDER BY (success_count - fail_count) DESC, "
            "         COALESCE(last_used_at, created_at) DESC, id DESC "
            "LIMIT ?",
            (HIDE_IF_NET_FAIL, limit),
        ).fetchall()]
    if not rows:
        return ""
    out = ["## LESSONS LEARNED — durable, goal-agnostic methodology from past "
           "goals (apply these; karpathy earned them the hard way)"]
    used, budget = [], char_budget
    for r in rows:
        net = r["success_count"] - r["fail_count"]
        tag = f" [+{net}]" if net > 0 else ""
        line = f"- **{r['pattern_name']}**{tag}: {r['description']}"
        if r["content"]:
            line += f"\n  {r['content']}"
        if len(line) > budget:
            break
        out.append(line)
        used.append(r["pattern_name"])
        budget -= len(line)
    mark_used(used)
    return "\n".join(out)


def list_procedural() -> list[dict]:
    with db.conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT pattern_name, description, content, success_count, fail_count, "
            "       created_at, last_used_at FROM memory_procedural "
            "ORDER BY (success_count - fail_count) DESC, id DESC"
        ).fetchall()]
