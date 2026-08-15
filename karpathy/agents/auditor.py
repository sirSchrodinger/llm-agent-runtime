"""Auditor agent — karpathy self-analysis + improvement proposals.

Reads its own telemetry + code patterns to surface concrete improvements.
First pass is HEURISTIC (deterministic SQL + grep patterns) — no LLM calls,
no hallucination risk. Output:
    1. audit_<ts>.md report (saved to ~/karpathy/audits/)
    2. proposals[] rows inserted via core.proposals.add()

Optional second pass (`use_council=True`): council-driven proposal generation
for ambiguous patterns (disabled by default in away-sessions).

Diff generation is a SEPARATE step: `karpathy proposal generate-diff <id>`
calls coding_loop.CodingLoop.run() to produce a unified diff.

Tier policy enforced by core.proposals.classify_tier() — auditor doesn't
need to know about it.
"""
from __future__ import annotations

import datetime as dt
import re
import secrets
import subprocess
from pathlib import Path
from typing import Optional

from ..core import db, proposals as proposals_mod


KARPATHY_ROOT = Path("<home>/karpathy")
AUDIT_DIR = KARPATHY_ROOT / "audits"
AUDIT_DIR.mkdir(parents=True, exist_ok=True)

# Files we scan for code-pattern proposals (provider adapters + templates + docs)
CODE_SCAN_PATHS = [
    "karpathy/brains/claude_api.py", "karpathy/brains/claude_sub.py",
    "karpathy/brains/openai_api.py", "karpathy/brains/codex_cli.py",
    "karpathy/brains/gemini_api.py", "karpathy/brains/gemini_cli.py",
    "karpathy/brains/deepseek.py", "karpathy/brains/openrouter.py",
    "karpathy/brains/_cli_util.py",
]


# ─── Audit run ────────────────────────────────────────────────────────────


def run_audit(*, window_hours: int = 24, use_council: bool = False) -> dict:
    """Execute one audit pass. Returns summary dict + writes report + proposals."""
    audit_id = f"audit-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    findings: list[dict] = []
    proposals_made: list[str] = []

    # ─── Heuristic checks (v1) ─────────────────────────────────────────
    findings += _check_provider_failures(window_hours)
    findings += _check_expensive_packets(window_hours)
    findings += _check_slow_packets(window_hours)
    findings += _check_retry_health(window_hours)
    findings += _check_provider_monoculture(window_hours)
    findings += _check_stall_history(window_hours)
    findings += _check_code_todos()
    findings += _check_deferred_backlog()

    # ─── Auditor v2 checks ─────────────────────────────────────────────
    from . import auditor_v2 as v2
    findings += v2.stuck_running(window_hours)
    findings += v2.memory_md_size()
    findings += v2.broken_memory_links()
    findings += v2.memory_exclusion_violations()
    findings += v2.subprocess_security()
    findings += v2.hardcoded_secrets()
    findings += v2.dead_functions()
    findings += v2.events_backlog()

    # ─── Materialize proposals ─────────────────────────────────────────
    for f in findings:
        for spec in f.get("proposals", []):
            try:
                pid = proposals_mod.add(
                    audit_id=audit_id,
                    title=spec["title"],
                    target_path=spec["target_path"],
                    rationale=spec.get("rationale", "")
                              + f"\n\n(finding: {f.get('summary','')})",
                    expected_impact=spec.get("expected_impact", ""),
                )
                proposals_made.append(pid)
            except Exception as e:
                # never let one bad proposal kill the audit
                pass

    # ─── Write report ──────────────────────────────────────────────────
    report = _render_report(audit_id, window_hours, findings, proposals_made)
    report_path = AUDIT_DIR / f"{audit_id}.md"
    report_path.write_text(report)

    return {
        "audit_id": audit_id,
        "report_path": str(report_path),
        "findings_count": len(findings),
        "proposals_count": len(proposals_made),
        "proposal_ids": proposals_made,
    }


# ─── Heuristic checks ─────────────────────────────────────────────────────


def _check_provider_failures(window_hours: int) -> list[dict]:
    """Provider error patterns → proposal to improve error handling/fallback."""
    findings = []
    with db.conn() as c:
        rows = c.execute(f"""
            SELECT provider, error, COUNT(*) AS n
            FROM telemetry
            WHERE datetime(ts) > datetime('now','-{window_hours} hours')
              AND error IS NOT NULL
            GROUP BY provider, error
            HAVING n >= 2
            ORDER BY n DESC
        """).fetchall()
    if not rows: return findings

    # Group by provider
    by_provider: dict[str, list] = {}
    for r in rows:
        by_provider.setdefault(r["provider"], []).append(dict(r))

    for provider, errs in by_provider.items():
        if provider not in {"openai-cli", "google-cli", "deepseek", "openrouter",
                            "anthropic-sub"}:
            continue  # skip API providers (adapters in denylist would be hit elsewhere)
        target = _provider_to_adapter(provider)
        if not target:
            continue
        total = sum(e["n"] for e in errs)
        top_errs = ", ".join(f'"{(e["error"] or "")[:50]}" ({e["n"]}×)' for e in errs[:3])
        findings.append({
            "category": "provider_failures",
            "summary": f"{provider}: {total} hata son {window_hours}h — {top_errs}",
            "proposals": [{
                "title": f"{provider}: classify + handle '{(errs[0]['error'] or '')[:30]}…' error",
                "target_path": target,
                "rationale": (
                    f"Last {window_hours}h: {total} failed calls on {provider}. "
                    f"Top error patterns:\n" + "\n".join(
                        f"  - {(e['error'] or '')[:120]} ({e['n']}×)" for e in errs[:5]
                    ) + "\n\nAdd specific classification + retry/fallback path "
                    "so the daemon doesn't lose council seats to a recurring "
                    "transient. Update _classify_stderr or equivalent."
                ),
                "expected_impact": (
                    f"Recover ~{total} failed council seats/24h, "
                    "improve Devil's Advocate diversity, less manual debug."
                ),
            }],
        })
    return findings


def _check_expensive_packets(window_hours: int) -> list[dict]:
    """High-cost packets → no direct fix unless pattern; informational only."""
    findings = []
    with db.conn() as c:
        rows = c.execute(f"""
            SELECT p.id, p.title, SUM(t.cost_usd) AS cost, COUNT(t.id) AS calls
            FROM telemetry t JOIN packets p ON p.id=t.packet_id
            WHERE datetime(t.ts) > datetime('now','-{window_hours} hours')
              AND t.packet_id IS NOT NULL
            GROUP BY t.packet_id
            HAVING cost > 0.05
            ORDER BY cost DESC LIMIT 5
        """).fetchall()
    if rows:
        details = "\n".join(
            f"  - {r['id'][-6:]}  ${r['cost']:.4f}  {r['calls']} call  {r['title'][:60]}"
            for r in rows
        )
        findings.append({
            "category": "expensive_packets",
            "summary": f"{len(rows)} packet >$0.05 son {window_hours}h",
            "details": details,
            "proposals": [],  # informational only — fix is task-shaped
        })
    return findings


def _check_slow_packets(window_hours: int) -> list[dict]:
    """Packets stuck >median*3 → may indicate timeout/hang patterns."""
    findings = []
    with db.conn() as c:
        med_row = c.execute(f"""
            SELECT (julianday(updated_at)-julianday(created_at))*86400 AS s
            FROM packets WHERE status='verified'
              AND datetime(updated_at) > datetime('now','-{window_hours} hours')
            ORDER BY s LIMIT 100
        """).fetchall()
        if not med_row: return findings
        vals = sorted([r["s"] for r in med_row if r["s"]])
        if not vals: return findings
        median = vals[len(vals)//2]
        slow = c.execute(f"""
            SELECT id, title,
                   (julianday(updated_at)-julianday(created_at))*86400 AS dur_s
            FROM packets
            WHERE status='verified'
              AND datetime(updated_at) > datetime('now','-{window_hours} hours')
              AND (julianday(updated_at)-julianday(created_at))*86400 > ?
            ORDER BY dur_s DESC LIMIT 3
        """, (median*3,)).fetchall()
    if slow:
        findings.append({
            "category": "slow_packets",
            "summary": f"{len(slow)} packet median süresinin 3×'ünü aştı (median {median:.0f}s)",
            "details": "\n".join(
                f"  - {r['id'][-6:]}  {r['dur_s']:.0f}s  {r['title'][:60]}"
                for r in slow
            ),
            "proposals": [],
        })
    return findings


def _check_retry_health(window_hours: int) -> list[dict]:
    findings = []
    with db.conn() as c:
        r = c.execute(f"""
            SELECT
              SUM(CASE WHEN attempts > 1 AND status='verified' THEN 1 ELSE 0 END) AS rec,
              SUM(CASE WHEN attempts > 1 THEN 1 ELSE 0 END) AS retried
            FROM packets WHERE datetime(updated_at) > datetime('now','-{window_hours} hours')
        """).fetchone()
    rec = r["rec"] or 0; retried = r["retried"] or 0
    if retried >= 5 and (rec / retried) < 0.5:
        findings.append({
            "category": "retry_health",
            "summary": f"Retry başarısı düşük: {rec}/{retried} ({100*rec/retried:.0f}%)",
            "proposals": [{
                "title": "Retry markers genişlet — 50% altı başarı = eksik pattern",
                "target_path": "karpathy/agents/master.py",  # denylist — RED tier
                "rationale": (
                    f"Last {window_hours}h: {rec}/{retried} retried packets verified. "
                    "Markers in _retry_transient_failures may miss the actual error "
                    "patterns. Investigate failed packet notes and extend marker list."
                ),
                "expected_impact": "Higher recovery rate → less manual unstick.",
            }],
        })
    return findings


def _check_provider_monoculture(window_hours: int) -> list[dict]:
    findings = []
    with db.conn() as c:
        rows = c.execute(f"""
            SELECT
              CASE
                WHEN provider IN ('anthropic-sub','anthropic') THEN 'anthropic'
                WHEN provider IN ('openai-cli','openai') THEN 'openai'
                WHEN provider IN ('google-cli','google') THEN 'google'
                WHEN provider='deepseek' THEN 'deepseek'
                WHEN provider='openrouter' THEN 'openrouter'
                ELSE 'other' END AS family,
              COUNT(*) AS n
            FROM telemetry
            WHERE datetime(ts) > datetime('now','-{window_hours} hours')
              AND role LIKE 'council%' AND error IS NULL
            GROUP BY family
        """).fetchall()
    if not rows: return findings
    total = sum(r["n"] for r in rows)
    if total == 0: return findings
    by_share = {r["family"]: r["n"]/total for r in rows}
    top_family = max(by_share, key=by_share.get)
    if by_share[top_family] > 0.75:
        findings.append({
            "category": "monoculture",
            "summary": f"Council %{100*by_share[top_family]:.0f} oranında '{top_family}' — Devil's Advocate diversity zayıf",
            "proposals": [],  # router-level — RED tier, skip auto-proposal
        })
    return findings


def _check_stall_history(window_hours: int) -> list[dict]:
    findings = []
    with db.conn() as c:
        n = c.execute(f"""
            SELECT COUNT(*) AS n FROM thoughts
            WHERE kind='stall' AND priority='high'
              AND datetime(ts) > datetime('now','-{window_hours} hours')
        """).fetchone()["n"]
    if n >= 2:
        findings.append({
            "category": "stalls",
            "summary": f"{n} stall alert son {window_hours}h — watchdog devreye giriyor ama kök neden tekrar ediyor",
            "proposals": [],
        })
    return findings


def _check_code_todos() -> list[dict]:
    findings = []
    todos: list[tuple] = []
    for rel in CODE_SCAN_PATHS:
        p = KARPATHY_ROOT / rel
        if not p.exists(): continue
        try:
            text = p.read_text()
        except Exception:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if re.search(r"\b(TODO|FIXME|XXX|HACK)\b", line):
                todos.append((rel, i, line.strip()[:120]))
    if len(todos) >= 3:
        details = "\n".join(f"  - {p}:{i}  {l}" for p, i, l in todos[:8])
        # Group by file
        by_file: dict[str, list] = {}
        for p, i, l in todos:
            by_file.setdefault(p, []).append((i, l))
        # Propose for the file with most TODOs (single proposal)
        worst_file = max(by_file, key=lambda k: len(by_file[k]))
        if len(by_file[worst_file]) >= 2:
            findings.append({
                "category": "code_todos",
                "summary": f"{len(todos)} TODO/FIXME açık (allowlist scope)",
                "details": details,
                "proposals": [{
                    "title": f"Resolve {len(by_file[worst_file])} TODO/FIXME in {worst_file}",
                    "target_path": worst_file,
                    "rationale": (
                        f"File has accumulated {len(by_file[worst_file])} open "
                        "TODO/FIXME markers. Review and either implement, "
                        "delete, or convert to GitHub issues.\n\nMarkers:\n" +
                        "\n".join(f"  L{i}: {l}" for i, l in by_file[worst_file][:6])
                    ),
                    "expected_impact": "Code hygiene; reduces tech debt visible to "
                                       "future audits.",
                }],
            })
    return findings


def _check_deferred_backlog() -> list[dict]:
    """After auto_level=med deprecation, deferred should be near 0. Sanity check."""
    findings = []
    with db.conn() as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM packets WHERE status='deferred'"
        ).fetchone()["n"]
    if n >= 3:
        findings.append({
            "category": "deferred_backlog",
            "summary": f"{n} deferred packet — med deprecation sonrası bu sıfıra yakın olmalı",
            "proposals": [],
        })
    return findings


# ─── Helpers ──────────────────────────────────────────────────────────────


def _provider_to_adapter(provider: str) -> Optional[str]:
    return {
        "anthropic-sub": "karpathy/brains/claude_sub.py",
        "anthropic": "karpathy/brains/claude_api.py",
        "openai-cli": "karpathy/brains/codex_cli.py",
        "openai": "karpathy/brains/openai_api.py",
        "google-cli": "karpathy/brains/gemini_cli.py",
        "google": "karpathy/brains/gemini_api.py",
        "deepseek": "karpathy/brains/deepseek.py",
        "openrouter": "karpathy/brains/openrouter.py",
    }.get(provider)


def _render_report(audit_id: str, window_hours: int, findings: list[dict],
                   proposal_ids: list[str]) -> str:
    lines = [
        f"# karpathy audit — {audit_id}",
        "",
        f"- **window**: last {window_hours}h",
        f"- **findings**: {len(findings)}",
        f"- **proposals queued**: {len(proposal_ids)}",
        f"- **generated**: {dt.datetime.now().isoformat(timespec='seconds')}",
        "",
        "Each finding represents a deterministic pattern detected from "
        "karpathy.db telemetry or repo grep. Proposals are queued in the "
        "`proposals` table; review with `karpathy proposal list` and apply "
        "with `karpathy proposal apply <id>`.",
        "",
        "---",
        "",
    ]
    for i, f in enumerate(findings, 1):
        lines += [
            f"## {i}. [{f['category']}] {f['summary']}",
            "",
        ]
        if f.get("details"):
            lines += ["```", f["details"], "```", ""]
        if f.get("proposals"):
            for pspec in f["proposals"]:
                lines += [
                    f"**Proposal**: {pspec['title']}",
                    f"- target: `{pspec['target_path']}`",
                    f"- impact: {pspec.get('expected_impact','')}",
                    "",
                ]
        else:
            lines += ["_(informational — no auto-proposal; manual review)_", ""]

    lines += [
        "",
        "---",
        "",
        f"## Queued proposals ({len(proposal_ids)})",
        "",
    ]
    if proposal_ids:
        for pid in proposal_ids:
            p = proposals_mod.get(pid)
            if p:
                lines += [
                    f"- **{pid}** [{p.tier}] {p.title} → `{p.target_path}`",
                ]
    else:
        lines.append("_(no proposals from this run)_")

    return "\n".join(lines) + "\n"
