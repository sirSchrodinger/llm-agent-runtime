"""Self-improve proposals — data layer + apply pipeline.

karpathy auditor produces a list of concrete improvement Proposals. Each
proposal has a tier (green/yellow/red) and lives in the `proposals` table.

Workflow:
    1. Auditor emits Proposals (status=pending, no diff yet).
    2. `generate_diff(proposal_id)` calls coding_loop to produce a unified
       diff, validates path against SELF_EDIT_ALLOWLIST, writes to
       proposals/<id>.diff, marks status=diff_ready.
    3. `apply(proposal_id)` runs executor.apply_diff + pytest; on success
       commits with auto-generated msg, on failure reverts + records error.

Tier policy (gates auto-apply OR mail format):
    - green: ≤30 line diff, target in SELF_EDIT_ALLOWLIST, no test files
             skipped. Eligible for auto-apply by daemon (if enabled).
    - yellow: any larger / behaviorally-meaningful change. Mail Alperen
             with diff embed; user runs `karpathy proposal apply`.
    - red: cannot be auto-edited (denylist target). Proposal stays as
           description-only; Alperen applies manually.

In Alperen's away-session (22 May): auto-apply DISABLED. Auditor produces
proposals; Alperen reviews + applies on return.
"""
from __future__ import annotations

import datetime as dt
import secrets
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

from . import db

KARPATHY_ROOT = Path("<home>/karpathy")
PROPOSALS_DIR = KARPATHY_ROOT / "proposals"
PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)

VALID_TIERS = ("green", "yellow", "red")
VALID_STATUS = (
    "pending", "diff_ready", "approved", "applied",
    "rejected", "failed", "superseded",
)


# ─── Tier classifier ──────────────────────────────────────────────────────


def classify_tier(target_path: str, diff_text: Optional[str] = None) -> str:
    """Classify the tier of a proposal.

    GREEN if target in SELF_EDIT_ALLOWLIST AND (no diff yet OR diff ≤30 lines
    AND no new file / no test file delete).
    RED if target in SELF_EDIT_DENYLIST.
    YELLOW otherwise (e.g. allowlist target but big diff).
    """
    from ..brains.coding_loop import self_edit_allowed, SELF_EDIT_DENYLIST

    rel = target_path.lstrip("/").replace("\\", "/")
    if any(rel.startswith(p) for p in SELF_EDIT_DENYLIST):
        return "red"
    if not self_edit_allowed(rel):
        return "red"

    if diff_text:
        n_lines = sum(1 for L in diff_text.splitlines()
                      if L.startswith(("+", "-")) and not L.startswith(("+++", "---")))
        if n_lines > 30:
            return "yellow"
        if "\nnew file mode" in diff_text or "\ndeleted file mode" in diff_text:
            return "yellow"

    return "green"


# ─── Data layer ───────────────────────────────────────────────────────────


@dataclass
class Proposal:
    id: str
    audit_id: str
    title: str
    tier: str
    target_path: str
    rationale: str
    expected_impact: str = ""
    diff_path: Optional[str] = None
    diff_lines: int = 0
    status: str = "pending"
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    applied_at: Optional[str] = None
    applied_commit: Optional[str] = None


def _new_id() -> str:
    return secrets.token_hex(4)


def add(*, audit_id: str, title: str, target_path: str, rationale: str,
        expected_impact: str = "", tier: Optional[str] = None) -> str:
    """Create a new proposal row. Returns the id (existing dup id if found).

    Dedupe: if an open proposal (pending/diff_ready/approved) with same
    title+target_path already exists, return its id without inserting.
    Pattern-12 fix: previously two audit runs 14 min apart produced 3×2=6
    rows for the same 3 problems.
    """
    if tier is None:
        tier = classify_tier(target_path)
    assert tier in VALID_TIERS, tier

    with db.conn() as c:
        existing = c.execute(
            "SELECT id FROM proposals WHERE title=? AND target_path=? "
            "AND status IN ('pending','diff_ready','approved') LIMIT 1",
            (title[:200], target_path),
        ).fetchone()
    if existing:
        return existing["id"]

    pid = _new_id()
    ts = db.now()
    with db.conn() as c:
        c.execute(
            "INSERT INTO proposals (id, audit_id, title, tier, target_path, "
            "rationale, expected_impact, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (pid, audit_id, title[:200], tier, target_path,
             rationale, expected_impact, ts, ts),
        )
    return pid


def get(proposal_id: str) -> Optional[Proposal]:
    with db.conn() as c:
        r = c.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
    return _row_to_obj(r) if r else None


def list_all(status: Optional[str] = None,
             tier: Optional[str] = None,
             limit: int = 50) -> list[Proposal]:
    q = "SELECT * FROM proposals WHERE 1=1"
    args: list = []
    if status:
        q += " AND status=?"; args.append(status)
    if tier:
        q += " AND tier=?"; args.append(tier)
    q += " ORDER BY created_at DESC LIMIT ?"; args.append(limit)
    with db.conn() as c:
        rows = c.execute(q, args).fetchall()
    return [_row_to_obj(r) for r in rows]


def _row_to_obj(row) -> Proposal:
    return Proposal(
        id=row["id"], audit_id=row["audit_id"] or "",
        title=row["title"], tier=row["tier"],
        target_path=row["target_path"], rationale=row["rationale"],
        expected_impact=row["expected_impact"] or "",
        diff_path=row["diff_path"], diff_lines=row["diff_lines"] or 0,
        status=row["status"], notes=row["notes"] or "",
        created_at=row["created_at"], updated_at=row["updated_at"],
        applied_at=row["applied_at"], applied_commit=row["applied_commit"],
    )


def set_status(proposal_id: str, status: str, *, notes: str = "") -> None:
    assert status in VALID_STATUS, status
    with db.conn() as c:
        if notes:
            c.execute(
                "UPDATE proposals SET status=?, notes=COALESCE(notes,'')||?, updated_at=? "
                "WHERE id=?",
                (status, f"\n[{db.now()}] {notes}", db.now(), proposal_id),
            )
        else:
            c.execute(
                "UPDATE proposals SET status=?, updated_at=? WHERE id=?",
                (status, db.now(), proposal_id),
            )


def attach_diff(proposal_id: str, diff_text: str) -> Path:
    """Write diff to proposals/<id>.diff, update tier+lines+status."""
    p = get(proposal_id)
    if not p:
        raise ValueError(f"no proposal {proposal_id}")
    diff_path = PROPOSALS_DIR / f"{proposal_id}.diff"
    diff_path.write_text(diff_text)
    n_lines = sum(1 for L in diff_text.splitlines()
                  if L.startswith(("+", "-")) and not L.startswith(("+++", "---")))
    tier = classify_tier(p.target_path, diff_text)
    with db.conn() as c:
        c.execute(
            "UPDATE proposals SET diff_path=?, diff_lines=?, tier=?, "
            "status='diff_ready', updated_at=? WHERE id=?",
            (str(diff_path), n_lines, tier, db.now(), proposal_id),
        )
    return diff_path


def read_diff(proposal_id: str) -> str:
    p = get(proposal_id)
    if not p or not p.diff_path:
        return ""
    try:
        return Path(p.diff_path).read_text()
    except Exception:
        return ""


# ─── Apply pipeline ───────────────────────────────────────────────────────


def apply_proposal(proposal_id: str, *, run_tests: bool = True,
                   commit: bool = True) -> dict:
    """Apply a proposal: executor.apply_diff → pytest → commit (or revert).

    Returns {ok, message, commit_sha?, test_output?}.
    Never raises — failures recorded in proposal.notes.
    """
    from ..agents.executor import Executor

    p = get(proposal_id)
    if not p:
        return {"ok": False, "message": f"no proposal {proposal_id}"}
    if p.status not in ("diff_ready", "approved"):
        return {"ok": False, "message": f"status {p.status} — not ready to apply"}
    if not p.diff_path or not Path(p.diff_path).exists():
        return {"ok": False, "message": "diff file missing"}

    diff_text = Path(p.diff_path).read_text()

    # Snapshot current HEAD (so we can revert)
    head_before = _git_head()

    executor = Executor()
    result = executor.apply_diff(diff_text)
    if result.failures:
        set_status(proposal_id, "failed",
                   notes=f"apply_diff: {result.failures}")
        return {"ok": False, "message": "apply_diff failed",
                "failures": result.failures}

    # Run tests (cheap suite — brain_layer)
    test_output = ""
    if run_tests:
        try:
            proc = subprocess.run(
                ["uv", "run", "pytest", "tests/test_brain_layer.py", "-x", "-q"],
                cwd=str(KARPATHY_ROOT), capture_output=True, text=True,
                timeout=120,
            )
            test_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
            if proc.returncode != 0:
                # Revert
                _git_revert_to(head_before)
                set_status(proposal_id, "failed",
                           notes=f"tests failed, reverted: {test_output[-400:]}")
                return {"ok": False, "message": "tests failed — reverted",
                        "test_output": test_output[-1000:]}
        except Exception as e:
            _git_revert_to(head_before)
            set_status(proposal_id, "failed",
                       notes=f"test runner crashed, reverted: {e}")
            return {"ok": False, "message": f"test runner crashed: {e}"}

    sha = None
    if commit:
        msg = f"karpathy self-improve: {p.title[:60]}\n\nproposal {p.id} (tier={p.tier})\n{p.rationale[:300]}"
        try:
            subprocess.run(
                ["git", "add", "-A"], cwd=str(KARPATHY_ROOT),
                capture_output=True, check=True, timeout=10,
            )
            subprocess.run(
                ["git", "commit", "-m", msg], cwd=str(KARPATHY_ROOT),
                capture_output=True, check=True, timeout=10,
            )
            sha = _git_head()
        except subprocess.CalledProcessError as e:
            set_status(proposal_id, "failed",
                       notes=f"git commit failed: {e.stderr or e}")
            return {"ok": False, "message": "git commit failed"}

    with db.conn() as c:
        c.execute(
            "UPDATE proposals SET status='applied', applied_at=?, "
            "applied_commit=?, updated_at=? WHERE id=?",
            (db.now(), sha, db.now(), proposal_id),
        )
    return {"ok": True, "message": "applied + tests pass + committed",
            "commit_sha": sha, "test_output": test_output[-400:] if test_output else ""}


# ─── Git helpers ──────────────────────────────────────────────────────────


def _git_head() -> Optional[str]:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(KARPATHY_ROOT),
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _git_revert_to(sha: Optional[str]) -> None:
    if not sha:
        # No prior HEAD — try `git checkout -- .` to discard working tree
        try:
            subprocess.run(["git", "checkout", "--", "."], cwd=str(KARPATHY_ROOT),
                           capture_output=True, timeout=10)
        except Exception:
            pass
        return
    try:
        subprocess.run(["git", "reset", "--hard", sha], cwd=str(KARPATHY_ROOT),
                       capture_output=True, timeout=10)
    except Exception:
        pass
