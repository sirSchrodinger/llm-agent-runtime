"""karpathy auditor v2 checks — heuristic-only (no LLM).

Each function returns the standard finding shape:
    [{"category": str, "summary": str, "details"?: str, "proposals": list[dict]}]

Wired into agents/auditor.run_audit() — see check_X numbering from Wave 1 spec.
All checks gated on real telemetry / repo state; pre-filtered so zero LLM calls
on a clean run.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterable

from ..core import db

KARPATHY_ROOT = Path("<home>/karpathy")
MEMORY_DIR = Path("<home>/.claude/projects/-home-user/memory")

ALLOWLIST_FILES = [
    "karpathy/brains/claude_api.py", "karpathy/brains/claude_sub.py",
    "karpathy/brains/openai_api.py", "karpathy/brains/codex_cli.py",
    "karpathy/brains/gemini_api.py", "karpathy/brains/gemini_cli.py",
    "karpathy/brains/deepseek.py", "karpathy/brains/openrouter.py",
    "karpathy/brains/_cli_util.py",
]


# ─── CHECK_9: stuck_running_packets ────────────────────────────────────────


def stuck_running(window_hours: int = 24) -> list[dict]:
    with db.conn() as c:
        rows = c.execute(
            "SELECT id, goal_key, title, "
            "  (julianday('now')-julianday(updated_at))*24 AS hrs "
            "FROM packets WHERE status='running' "
            "  AND (julianday('now')-julianday(updated_at))*24 > 2 "
            "ORDER BY hrs DESC LIMIT 5"
        ).fetchall()
    if not rows: return []
    details = "\n".join(f"  - {r['id'][-6:]} {r['hrs']:.1f}h {(r['title'] or '')[:60]}"
                       for r in rows)
    return [{
        "category": "stuck_running",
        "summary": f"{len(rows)} packet 'running' >2h",
        "details": details,
        "proposals": [{
            "title": "Lower stuck-running watchdog from 20m to 25m soft-poke + 75m hard-fail",
            "target_path": "karpathy/brains/_cli_util.py",
            "rationale": (
                f"Last {window_hours}h: {len(rows)} packets stuck in 'running' "
                f">2h. Master's 20min cutoff in _recover_stuck_running is too "
                "lenient for the long-tail; long packets (chairman/pessimist) "
                "legitimately take 30-50min, but anything >75min is dead. "
                "Two-tier watchdog: 25m → re-emit packet_running heartbeat; "
                "75m → force-fail + retry."
            ),
            "expected_impact": "Reclaims wedged worker seats faster; clearer "
                               "signal between long-tail packets and dead ones.",
        }],
    }]


# ─── CHECK_25: memory_md_size_budget ───────────────────────────────────────


def memory_md_size() -> list[dict]:
    p = MEMORY_DIR / "MEMORY.md"
    if not p.exists(): return []
    sz = p.stat().st_size
    LIMIT = 24576
    if sz <= LIMIT: return []
    text = p.read_text()
    long_lines = [L for L in text.splitlines() if len(L) > 200]
    return [{
        "category": "memory_hygiene",
        "summary": f"MEMORY.md {sz} B / {LIMIT} B limit ({100*sz/LIMIT:.0f}% — over budget)",
        "details": (f"  {len(long_lines)} index lines >200 chars\n"
                    f"  total lines: {len(text.splitlines())}"),
        "proposals": [],  # RED — cannot self-edit MEMORY.md
    }]


# ─── CHECK_26: broken_memory_links ─────────────────────────────────────────


def broken_memory_links() -> list[dict]:
    p = MEMORY_DIR / "MEMORY.md"
    if not p.exists(): return []
    text = p.read_text()
    refs = re.findall(r"\(([a-zA-Z0-9_./-]+\.md)\)", text)
    broken = [r for r in refs if not (MEMORY_DIR / r).exists()]
    if not broken: return []
    return [{
        "category": "memory_hygiene",
        "summary": f"{len(broken)} broken topic-file links in MEMORY.md",
        "details": "\n".join(f"  - {b}" for b in broken[:8]),
        "proposals": [],  # RED — cannot self-edit MEMORY.md
    }]


# ─── CHECK_27: memory_exclusion_violations ─────────────────────────────────
# Mirrors Anthropic Claude Code's "What NOT to save in memory" discipline
# (cc-prompt.md:158-166). Flag memory entries whose body matches patterns
# that should be derived from code/git rather than persisted.


_NOT_MEMORY_PATTERNS = [
    (re.compile(r"\bgit log\b|\bgit blame\b|\bwho changed\b", re.I),
     "git history (use `git log`/`blame` instead)"),
    (re.compile(r"\bdebug(ging)? solution\b|\bfix recipe\b|\bworkaround for bug\b", re.I),
     "debug solution (the fix is in the code; commit msg has context)"),
    (re.compile(r"\bin progress\b|\bephemeral\b|\bcurrent conversation\b", re.I),
     "ephemeral task state (use plan/tasks, not memory)"),
    (re.compile(r"\bcode pattern\b|\bfile structure\b|\bdirectory layout\b", re.I),
     "code pattern (derivable from current project state)"),
]


def memory_exclusion_violations() -> list[dict]:
    if not MEMORY_DIR.exists():
        return []
    hits: list[tuple[str, str]] = []
    for p in MEMORY_DIR.glob("*.md"):
        if p.name == "MEMORY.md":
            continue
        try:
            body = p.read_text(errors="ignore")
        except Exception:
            continue
        for pat, label in _NOT_MEMORY_PATTERNS:
            if pat.search(body):
                hits.append((p.name, label))
                break
    if not hits:
        return []
    return [{
        "category": "memory_hygiene",
        "summary": f"{len(hits)} memory entries match 'do-not-save' patterns",
        "details": "\n".join(f"  - {n}: {why}" for n, why in hits[:10]),
        "proposals": [],  # RED — cannot self-edit Alperen's memory
    }]


# ─── CHECK_33: subprocess_security_audit ───────────────────────────────────


def subprocess_security() -> list[dict]:
    patterns = [
        (re.compile(r"shell\s*=\s*True"), "shell=True"),
        (re.compile(r"\bos\.system\("), "os.system"),
        (re.compile(r"create_subprocess_shell\("), "subprocess_shell"),
    ]
    hits: list[tuple[str, int, str]] = []
    for rel in ALLOWLIST_FILES:
        p = KARPATHY_ROOT / rel
        if not p.exists(): continue
        try: text = p.read_text()
        except Exception: continue
        for pat, name in patterns:
            for m in pat.finditer(text):
                line = text[:m.start()].count("\n") + 1
                hits.append((rel, line, name))
    if not hits: return []
    details = "\n".join(f"  - {f}:{l}  {n}" for f, l, n in hits[:8])
    # File with most hits gets the proposal
    by_file: dict[str, list] = {}
    for f, l, n in hits:
        by_file.setdefault(f, []).append((l, n))
    worst = max(by_file, key=lambda k: len(by_file[k]))
    return [{
        "category": "security",
        "summary": f"{len(hits)} unsafe subprocess pattern(s) in allowlist files",
        "details": details,
        "proposals": [{
            "title": f"Remove unsafe subprocess patterns from {worst}",
            "target_path": worst,
            "rationale": (
                "Patterns: " + ", ".join(f"L{l}:{n}" for l, n in by_file[worst][:5])
                + ". `shell=True` and `os.system` expose shell-injection risk via "
                "prompt content reaching subprocess args. Use list-form args or "
                "create_subprocess_exec."
            ),
            "expected_impact": "Closes shell-injection vector from prompt → subprocess.",
        }],
    }]


# ─── CHECK_34: hardcoded_secret_scan ───────────────────────────────────────


def hardcoded_secrets() -> list[dict]:
    patterns = [
        (re.compile(r"sk-[A-Za-z0-9]{20,}"), "OpenAI/Anthropic key"),
        (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "Google key"),
        (re.compile(r"xoxb-[0-9-]+"), "Slack token"),
        (re.compile(r"(API_KEY|TOKEN|SECRET)\s*=\s*[\"'][A-Za-z0-9_-]{16,}[\"']"),
         "generic credential literal"),
    ]
    hits: list[tuple[str, int, str]] = []
    for rel in ALLOWLIST_FILES:
        p = KARPATHY_ROOT / rel
        if not p.exists(): continue
        try: text = p.read_text()
        except Exception: continue
        if "# noqa: secret" in text: continue
        for pat, label in patterns:
            for m in pat.finditer(text):
                line = text[:m.start()].count("\n") + 1
                hits.append((rel, line, label))
    if not hits: return []
    return [{
        "category": "security",
        "summary": f"{len(hits)} possible hardcoded secret pattern(s) in allowlist",
        "details": "\n".join(f"  - {f}:{l}  ({label})" for f, l, label in hits[:5]),
        "proposals": [{
            "title": f"Move secret in {hits[0][0]}:{hits[0][1]} to environment",
            "target_path": hits[0][0],
            "rationale": (f"Pattern matched at {hits[0][0]}:{hits[0][1]} "
                          f"({hits[0][2]}). Move to .env + load via os.environ.get(); "
                          "add `# noqa: secret` if false positive."),
            "expected_impact": "Prevents credential leak to git history.",
        }],
    }]


# ─── CHECK_18: dead_functions_in_allowlist ─────────────────────────────────


def dead_functions() -> list[dict]:
    out: list[dict] = []
    all_src = ""
    for p in KARPATHY_ROOT.rglob("*.py"):
        try: all_src += "\n" + p.read_text()
        except Exception: pass

    for rel in ALLOWLIST_FILES:
        path = KARPATHY_ROOT / rel
        if not path.exists(): continue
        try: src = path.read_text()
        except Exception: continue
        defs = set(re.findall(r"^(?:async )?def ([a-z][a-z0-9_]*)\(", src, re.M))
        defs = {d for d in defs if not d.startswith("_")}
        # Dead = defined here, referenced only here (or not at all elsewhere)
        dead = []
        for d in defs:
            n_total = all_src.count(d + "(")
            n_local = src.count(d + "(")
            if n_total - n_local < 1:  # zero external callers
                dead.append(d)
        if dead:
            out.append({
                "category": "code_hygiene",
                "summary": f"{len(dead)} dead function(s) in {rel}",
                "details": "\n".join(f"  - {d}" for d in dead),
                "proposals": [{
                    "title": f"Remove {len(dead)} dead function(s) from {Path(rel).name}",
                    "target_path": rel,
                    "rationale": (
                        f"Functions defined in {rel} with zero call sites in "
                        f"karpathy/ (grep `{{name}}(` count = 1): {', '.join(dead[:5])}"
                        ". Either delete or document why public-API."
                    ),
                    "expected_impact": "Reduces module surface; cleaner adapter contract.",
                }],
            })
    return out


# ─── CHECK_31: unhandled_events_backlog ────────────────────────────────────


def events_backlog() -> list[dict]:
    with db.conn() as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM events WHERE handled_at IS NULL"
        ).fetchone()["n"]
        by_kind = list(c.execute(
            "SELECT kind, COUNT(*) AS n FROM events "
            "WHERE handled_at IS NULL GROUP BY kind ORDER BY n DESC LIMIT 5"
        ))
    if n < 100: return []
    return [{
        "category": "telemetry",
        "summary": f"Event reaper backlog: {n} unhandled events",
        "details": "\n".join(f"  - {r['kind']}: {r['n']}" for r in by_kind),
        "proposals": [],  # RED — events.py + agents/ in denylist
    }]
