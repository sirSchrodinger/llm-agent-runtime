"""Cross-goal context inheritance.

When a new goal is a pivot/continuation of an old one, register the link
via `link_goals(child, parent)`. Director then auto-prepends the parent's
top verified findings to every spawned packet body — no manual copy/paste.

The `cross_goal_link` table is the persistence layer (was reserved in the
v1 schema; this is the first consumer).

Selection: top-N verified primary findings per parent, recency-ordered.
Bias toward chairman/synthesis/verdict/pessimist titles (load-bearing
distillates of an investigation goal).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from . import db


INHERITED_CONTEXT_HEADER = (
    "# PRIOR CONTEXT — inherited from parent goal(s)\n\n"
    "The findings below come from goal(s) linked via cross_goal_link. They "
    "are load-bearing context for this goal's work — read and build on them, "
    "do NOT redo the analysis they completed. The current goal's intake/brief "
    "explains how this round differs from the parent.\n\n"
)

THIS_PACKET_DIVIDER = (
    "\n\n---\n\n# THIS PACKET — apply prior context to the task below\n\n"
)

# Title patterns that mark load-bearing distillates (chairman/synthesis/verdict)
_PREFERRED_PATTERNS = [
    re.compile(r"chairman|synthes|verdict|pre.?mortem|pessimist|reject.filter|sweep|final.?\d", re.I),
]


def _is_preferred(title: str) -> bool:
    return any(p.search(title) for p in _PREFERRED_PATTERNS)


def parent_goals(goal_key: str) -> list[str]:
    """Return list of parent goal keys linked to this goal (source→target)."""
    with db.conn() as c:
        return [r["target_goal"] for r in c.execute(
            "SELECT target_goal FROM cross_goal_link "
            "WHERE source_goal=? ORDER BY id",
            (goal_key,),
        )]


def link_goals(source: str, target: str, rationale: str = "",
               approved_by: str = "system") -> int:
    """Create cross_goal_link row. Idempotent — returns existing id if dup."""
    with db.conn() as c:
        existing = c.execute(
            "SELECT id FROM cross_goal_link "
            "WHERE source_goal=? AND target_goal=?",
            (source, target),
        ).fetchone()
        if existing:
            return existing["id"]
        cur = c.execute(
            "INSERT INTO cross_goal_link "
            "(source_goal, target_goal, memory_table, memory_ref, "
            " approved_by, rationale, ts) "
            "VALUES (?, ?, 'findings', ?, ?, ?, ?)",
            (source, target, target, approved_by, rationale, db.now()),
        )
        return cur.lastrowid


def get_inherited_context(
    goal_key: str,
    *,
    max_findings_per_parent: int = 3,
    max_chars_per_finding: int = 4500,
) -> str:
    """Build prepend-able context block from parent goals.

    Returns empty string if no parents linked or no findings on disk.
    Token-aware via char budget (~4 chars/token).
    """
    parents = parent_goals(goal_key)
    if not parents:
        return ""

    chunks: list[str] = []
    for parent in parents:
        with db.conn() as c:
            rows = list(c.execute(
                "SELECT p.id, p.title, p.updated_at, f.content_path "
                "FROM packets p JOIN findings f ON f.packet_id=p.id "
                "WHERE p.goal_key=? AND p.status='verified' "
                "  AND f.role='primary' "
                "ORDER BY p.updated_at DESC",
                (parent,),
            ))
        # Bias toward preferred (chairman/synthesis/verdict) titles
        preferred = [r for r in rows if _is_preferred(r["title"])]
        rest = [r for r in rows if not _is_preferred(r["title"])]
        picks: Iterable = (preferred + rest)[:max_findings_per_parent]

        for r in picks:
            try:
                text = Path(r["content_path"]).read_text()
            except (FileNotFoundError, OSError):
                continue
            # Skip the standard finding metadata header to save tokens
            if "\n---\n" in text:
                text = text.split("\n---\n", 1)[1].lstrip()
            text = text[:max_chars_per_finding]
            chunks.append(
                f"## From parent goal `{parent}` — {r['title']}\n\n{text}"
            )

    if not chunks:
        return ""
    return (
        INHERITED_CONTEXT_HEADER
        + "\n\n---\n\n".join(chunks)
        + THIS_PACKET_DIVIDER
    )
