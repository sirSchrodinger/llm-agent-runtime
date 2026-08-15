"""User context loader — pipes Alperen's Claude-memory into karpathy agents.

Without this, every council call starts cold; the system feels like a search
engine. With it, council/ideator/narrator see Alperen's persona, preferences,
projects, and past feedback — same context Claude Code itself uses.

Composition (size-capped, ~8-12k tokens total):
  - MEMORY.md (index, first ~150 lines)
  - All user_*.md (3-4 files: persona, deep profile, personality)
  - Top 15 feedback_*.md by mtime (style/correction signals — recency matters)
  - Top 8 project_*.md by mtime, summary only (active work surface)

Cache: per-process, 1h TTL. Refresh on tick if older.
"""
from __future__ import annotations

import time
from pathlib import Path

MEMORY_DIR = Path.home() / ".claude" / "projects" / "-home-user" / "memory"
INDEX_FILE = MEMORY_DIR / "MEMORY.md"

CACHE_TTL_SEC = 3600
_cache: dict = {"ts": 0.0, "block": ""}


def _read_safe(p: Path, max_chars: int = 999_999) -> str:
    try:
        return p.read_text()[:max_chars]
    except Exception:
        return ""


def _strip_frontmatter(text: str) -> str:
    """Drop YAML frontmatter block at top, keep body."""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    return text[end + 4:].lstrip() if end > 0 else text


def _summarize(text: str, max_chars: int) -> str:
    body = _strip_frontmatter(text).strip()
    if len(body) <= max_chars:
        return body
    return body[: max_chars - 20].rstrip() + " […truncated]"


def _section(title: str, body: str) -> str:
    return f"\n### {title}\n\n{body.strip()}\n"


def _files_by_mtime(pattern: str, limit: int) -> list[Path]:
    paths = sorted(
        MEMORY_DIR.glob(pattern),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return paths[:limit]


def _build_block() -> str:
    if not MEMORY_DIR.exists():
        return ""

    parts: list[str] = []

    parts.append(
        "<alperen_context>\n"
        "Below is durable context about Alperen — the user this karpathy "
        "instance serves. This persists across conversations; use it to "
        "tailor advice, references, and tone. Do NOT quote it back wholesale; "
        "use it to inform your reasoning. When this context conflicts with "
        "the current packet body, packet body wins for THIS task but the "
        "persona/preferences here still hold."
    )

    # Index — orientation map
    idx = _read_safe(INDEX_FILE)
    if idx:
        # Keep ~first 180 lines (most-current entries at top? actually index is
        # mixed-order, but truncating is fine — the user_*/feedback_* files
        # below carry the actual content).
        idx_lines = idx.splitlines()[:180]
        parts.append(_section("MEMORY index (titles only)", "\n".join(idx_lines)))

    # User profile — persona, deep profile, personality (read fully)
    user_files = sorted(MEMORY_DIR.glob("user_*.md"))
    user_section = []
    for f in user_files:
        body = _summarize(_read_safe(f), max_chars=4000)
        user_section.append(f"\n--- {f.name} ---\n{body}")
    if user_section:
        parts.append(_section("User profile (persona, life, preferences)",
                              "\n".join(user_section)))

    # Feedback — recent style/correction signals (high signal density)
    feedback_files = _files_by_mtime("feedback_*.md", limit=15)
    fb_section = []
    for f in feedback_files:
        body = _summarize(_read_safe(f), max_chars=900)
        fb_section.append(f"\n--- {f.name} ---\n{body}")
    if fb_section:
        parts.append(_section("Recent feedback / corrections / preferences",
                              "\n".join(fb_section)))

    # Projects — most-recently-touched active work surface
    project_files = _files_by_mtime("project_*.md", limit=10)
    proj_section = []
    for f in project_files:
        body = _summarize(_read_safe(f), max_chars=700)
        proj_section.append(f"\n--- {f.name} ---\n{body}")
    if proj_section:
        parts.append(_section("Recent project state (most recently updated)",
                              "\n".join(proj_section)))

    parts.append(
        "\nIMPORTANT: A memory naming a file path, function, or flag is a "
        "claim about state at write-time. Before recommending action based "
        "on it, verify the file/function/flag still exists (Read or grep). "
        "For history/summarization questions you can quote memory directly."
    )
    parts.append("</alperen_context>")
    return "\n".join(parts)


def get_context_block(force_refresh: bool = False) -> str:
    """Return the cached preamble (refreshes after CACHE_TTL_SEC)."""
    now = time.time()
    if force_refresh or now - _cache["ts"] > CACHE_TTL_SEC:
        _cache["block"] = _build_block()
        _cache["ts"] = now
    return _cache["block"]


def get_self_state_block() -> str:
    """Live snapshot of karpathy's OWN state — not cached. Cheap DB queries.

    Enables the agent to answer 'ne ile uğraşıyorsun' / 'what are you doing
    right now' truthfully, instead of acting like a stateless chat bot.
    """
    from . import db, telemetry
    parts: list[str] = ["<karpathy_self_state>",
                        "Live snapshot of this karpathy instance — use this "
                        "when asked what you're working on, what's running, "
                        "or what's already been done. This is YOUR state, "
                        "not Alperen's."]
    try:
        with db.conn() as c:
            # Active goals + open packet counts
            goals = c.execute(
                "SELECT g.key, g.title, g.template, g.urgency, "
                "       (SELECT COUNT(*) FROM packets p WHERE p.goal_key=g.key AND p.status='pending') AS pending, "
                "       (SELECT COUNT(*) FROM packets p WHERE p.goal_key=g.key AND p.status='verified') AS verified, "
                "       (SELECT COUNT(*) FROM packets p WHERE p.goal_key=g.key AND p.status='deferred') AS deferred "
                "FROM goals g WHERE g.status='active' ORDER BY g.updated_at DESC"
            ).fetchall()
            parts.append("\n### Active goals (right now):")
            for g in goals:
                parts.append(
                    f"- `{g['key']}` ({g['template']}, urgency={g['urgency']}) — "
                    f"{g['pending']} pending, {g['verified']} verified, {g['deferred']} deferred"
                )
                parts.append(f"  Title: {g['title']}")
            # Currently running packets
            running = c.execute(
                "SELECT id, goal_key, title, updated_at FROM packets "
                "WHERE status='running' ORDER BY updated_at DESC LIMIT 3"
            ).fetchall()
            if running:
                parts.append("\n### Currently running packets:")
                for r in running:
                    parts.append(f"- {r['id']} ({r['goal_key'][:40]}) — {r['title'][:80]}")
            # Most recent verified findings
            recent = c.execute(
                "SELECT p.id, p.goal_key, p.title, p.updated_at FROM packets p "
                "WHERE p.status='verified' ORDER BY p.updated_at DESC LIMIT 5"
            ).fetchall()
            if recent:
                parts.append("\n### Most recent verified packets:")
                for r in recent:
                    parts.append(f"- {r['id']} ({r['goal_key'][:40]}) — {r['title'][:80]} @ {r['updated_at']}")
            # Daemon tick state
            master = c.execute(
                "SELECT last_tick_at, tick_count FROM agent_state WHERE agent_id='master'"
            ).fetchone()
            if master:
                parts.append(f"\n### Daemon: master last_tick_at={master['last_tick_at']}, "
                             f"total ticks={master['tick_count']}")
        # 24h cost
        u24 = telemetry.usage_24h()
        parts.append(
            f"\n### Last 24h activity: {u24.get('calls', 0)} brain calls, "
            f"${float(u24.get('cost', 0.0) or 0.0):.4f} spent"
        )
    except Exception as e:
        parts.append(f"\n(self-state query failed: {e})")
    parts.append("</karpathy_self_state>")
    return "\n".join(parts)


def with_user_context(system_prompt: str) -> str:
    """Prepend the Alperen context block + karpathy live self-state to a
    stage-specific system prompt.

    Use this everywhere council/ideator/narrator construct system prompts so
    the agent reasons with Alperen-specific context AND with awareness of
    its own current work.
    """
    user_block = get_context_block()
    self_block = get_self_state_block()
    blocks = [b for b in (user_block, self_block) if b]
    if not blocks:
        return system_prompt
    return "\n\n".join(blocks) + "\n\n---\n\n" + system_prompt


def context_token_estimate() -> int:
    """Rough token count of the context block (for budget sanity)."""
    block = get_context_block()
    return max(1, len(block) // 4)


def goal_context_block(goal_key: str, finding_count: int = 3) -> str:
    """Goal-scoped context for drill-down chat — packets + recent findings.

    Used when the user opens a goal's detail modal and asks 'how is this
    going?'. Injected as a preamble to the council question.
    """
    from . import db
    parts: list[str] = [f"<goal_context goal=\"{goal_key}\">"]
    try:
        with db.conn() as c:
            g = c.execute(
                "SELECT key, title, template, urgency, status, intake_raw, "
                "       acceptance_criteria, created_at, updated_at "
                "FROM goals WHERE key=?", (goal_key,)
            ).fetchone()
            if not g:
                return f"<goal_context goal=\"{goal_key}\">(not found)</goal_context>"
            parts.append(f"Title: {g['title']}")
            parts.append(f"Template: {g['template']}  Urgency: {g['urgency']}  Status: {g['status']}")
            parts.append(f"Created: {g['created_at']}  Last touched: {g['updated_at']}")
            if g["acceptance_criteria"]:
                ac = g["acceptance_criteria"][:600]
                parts.append(f"\nAcceptance criteria (truncated):\n{ac}")
            # Packet rollup
            pkt_counts = c.execute(
                "SELECT status, COUNT(*) AS n FROM packets WHERE goal_key=? GROUP BY status",
                (goal_key,)
            ).fetchall()
            parts.append("\nPacket counts:")
            for r in pkt_counts:
                parts.append(f"  - {r['status']}: {r['n']}")
            # Recent findings
            findings = c.execute(
                "SELECT p.id, p.title, p.updated_at, f.content_path "
                "FROM packets p JOIN findings f ON f.packet_id=p.id "
                "WHERE p.goal_key=? AND f.role='primary' "
                "ORDER BY p.updated_at DESC LIMIT ?",
                (goal_key, finding_count)
            ).fetchall()
            if findings:
                parts.append(f"\nMost recent verified findings (TL;DR, oldest→newest reversed):")
                from pathlib import Path
                for f in findings:
                    try:
                        body = Path(f["content_path"]).read_text()
                    except Exception:
                        body = ""
                    # extract first paragraph after --- separator
                    sep = body.find("\n---\n")
                    if sep > 0:
                        body = body[sep + 5:]
                    body_lines = [ln for ln in body.splitlines() if ln.strip()]
                    while body_lines and body_lines[0].lstrip().startswith("#"):
                        body_lines.pop(0)
                    first_para = " ".join(" ".join(body_lines).split())[:500]
                    parts.append(f"\n## {f['title']} (verified {f['updated_at']})")
                    parts.append(first_para)
            # Director state
            director_state = c.execute(
                "SELECT last_tick_at, tick_count, notes FROM agent_state "
                "WHERE agent_id=?", (f"director:{goal_key}",)
            ).fetchone()
            if director_state:
                parts.append(
                    f"\nDirector for this goal: last tick "
                    f"{director_state['last_tick_at']}, {director_state['tick_count']} total ticks"
                )
    except Exception as e:
        parts.append(f"(goal context query failed: {e})")
    parts.append("</goal_context>")
    return "\n".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# Compact professional profile — for per-packet grounding (director system +
# every packet body). DELIBERATELY SMALL and capability-only: unlike
# get_context_block() (full memory, incl. private life), this is safe to fan out
# to external LLM providers on every packet. Source: ~/karpathy/USER_PROFILE.md.
# ─────────────────────────────────────────────────────────────────────────────
_PROFILE_PATH = Path.home() / "karpathy" / "USER_PROFILE.md"

_PROFILE_FALLBACK = (
    "Alperen — Bilkent University (Turkey) undergraduate; physics background, "
    "heavily self-taught software/AI engineer who ships complete systems solo, fast. "
    "Shipped: sirschrodinger.com (full-stack Cloudflare Workers/D1/R2/Pages), "
    "papers-net & karpathy (multi-LLM agent orchestration), a Freqtrade trading stack + "
    "dashboard, defter/thelecturenotes.com, warmap, a Three.js+Blender 3D room, and "
    "physics papers via his own LLM tooling. Stack: Python, JS/React/Vite, Cloudflare, "
    "SQLite, multi-provider LLM orchestration, systemd, Three.js, LaTeX. Based in Turkey, "
    "remote-only; needs TR-receivable payment (Wise/Payoneer); some api.* endpoints are "
    "DPI-blocked by TR ISPs. Goal: paid remote AI/software contract work toward ~15-month "
    "self-sufficiency. Prefers warm, grounded outreach over cold spam; wants honest, "
    "concrete assessments. Do NOT invent his personal connections — mark a claimed warm "
    "path VERIFY unless grounded."
)


def preamble() -> str:
    """Compact, capability-only Alperen profile for per-packet grounding.

    Re-reads ~/karpathy/USER_PROFILE.md each call (cheap; edits apply next tick).
    Distinct from get_context_block(): small + no private-life data, so it is
    safe to include on every packet body that fans out to external providers.
    Never raises.
    """
    try:
        if _PROFILE_PATH.exists():
            text = _PROFILE_PATH.read_text(encoding="utf-8").strip()
            if text:
                return text
    except Exception:
        pass
    return _PROFILE_FALLBACK
