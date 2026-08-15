"""Worker — drains pending packets, runs council, writes findings.

Faz 2 minimal version:
  - List pending packets (default cap = 3 per tick).
  - For each:
      • mark running → call council (subscription path) → write finding
      • mark verified on success, failed on exception
  - Telemetry auto-logs per brain call (in router).

The council does the actual primary + verify (its peer-rank + chairman is
karpathy's "verify" semantic for now). In Faz 3+ workers will accept richer
packet types (verify-cite, address-critic, action) routing to specific
sub-brains.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import json

from ..brains.factory import build_default_router, default_council
from ..core import db, events, packet
from .base import BaseAgent


def _read_packet_notes(packet_id: str) -> dict:
    with db.conn() as c:
        row = c.execute(
            "SELECT notes FROM packets WHERE id = ?", (packet_id,)
        ).fetchone()
    if not row or not row["notes"]:
        return {}
    try:
        return json.loads(row["notes"])
    except json.JSONDecodeError:
        # legacy plain-text notes — wrap.
        return {"_legacy": row["notes"]}


def _merge_notes(packet_id: str, *, extra: dict) -> str:
    base = _read_packet_notes(packet_id)
    base.update(extra)
    return json.dumps(base)


# Attach helpers as instance methods to keep Worker callsites readable.
def _attach_helpers(cls):
    def _packet_auto_level(self, packet_id: str) -> str:
        notes = _read_packet_notes(packet_id)
        level = (notes.get("auto_level") or "high").lower()
        return level if level in ("high", "med", "low") else "high"
    cls._packet_auto_level = _packet_auto_level
    return cls


@_attach_helpers
class Worker(BaseAgent):
    agent_id = "worker"
    role = "worker"

    def __init__(self, *, drain_limit: int = 3,
                 transcripts_root: Path | None = None):
        super().__init__()
        self.drain_limit = drain_limit
        # Default transcripts root is karpathy/goals/_session/transcripts;
        # per-packet sessions go under it.
        self.transcripts_root = (
            transcripts_root
            or Path(__file__).resolve().parent.parent.parent / "goals" / "_worker"
        )
        self.transcripts_root.mkdir(parents=True, exist_ok=True)

        # Build router + council ONCE per Worker instance (factory is cheap
        # but constructing the council is a few imports).
        self._router, self._skipped = build_default_router()

    async def _tick_impl(self) -> dict[str, Any]:
        pending = packet.list_pending(limit=self.drain_limit * 3)
        if not pending:
            return {"drained": 0, "skipped_reason": "no pending packets"}

        processed = []
        runnable_count = 0
        for p in pending:
            if runnable_count >= self.drain_limit:
                break

            auto = self._packet_auto_level(p["id"])
            if auto == "low":
                # 'low' = never auto-run; needs Alperen's approval. Flip pending →
                # deferred so it LEAVES the drain queue (instead of rotting in
                # 'pending' forever and inflating the director's cap), and surface
                # a one-time HIGH 'approval' thought so it actually reaches him —
                # narrator surfaces 'approval' unconditionally now.
                self.log(f"defer {p['id']} (auto: low — needs approval)")
                packet.set_status(p["id"], "deferred",
                                  notes="awaiting Alperen approval (auto_level=low)")
                self._emit_approval_thought(p)
                continue
            if auto == "med":
                # karpathy is autonomous-by-default for Alperen. Treat med as
                # high so the daemon makes progress overnight without a human
                # in the loop. Use `low` for vectors that should NEVER auto-run
                # (e.g. self-edit core code). See feedback_karpathy_subscription_primary.
                self.log(f"auto-run {p['id']} (auto: med promoted → autonomous goal)")

            # auto == high or med (auto-promoted) — run it
            try:
                outcome = await self._process_one(p)
                processed.append(outcome)
                runnable_count += 1
            except Exception as e:
                # Should never happen since _process_one catches; belt+suspenders.
                packet.set_status(p["id"], "failed",
                                  notes=f"worker outer: {str(e)[:300]}")
                processed.append({
                    "packet_id": p["id"], "status": "failed",
                    "error": str(e)[:300],
                })

        return {"drained": len(processed), "outcomes": processed}

    async def _process_one(self, p: dict) -> dict:
        pid = p["id"]
        goal_key = p["goal_key"]
        body_path = Path(p["body_path"])
        body = body_path.read_text() if body_path.exists() else p["title"]
        packet_type = p.get("type", "compute")

        self.log(f"running packet {pid} (goal: {goal_key}, type: {packet_type})")
        packet.set_status(pid, "running")

        # ─── Action packets route to ActionRunner, not the council. ──
        if packet_type == "action":
            return await self._process_action(pid, goal_key, body)

        # Build a per-packet council instance with goal-scoped transcript dir
        from pathlib import Path as _P
        transcripts = (_P(__file__).resolve().parent.parent.parent
                       / "goals" / goal_key / "transcripts")

        try:
            council = default_council(
                self._router, transcripts_dir=transcripts,
            )
        except RuntimeError as e:
            self.log(f"  council unavailable: {e}")
            packet.set_status(pid, "failed",
                              notes=f"no council: {str(e)[:200]}")
            return {"packet_id": pid, "status": "failed",
                    "error": "no council"}

        t0 = time.time()
        try:
            result = await council.ask(
                question=body,
                agent=self.agent_id,
                goal_key=goal_key,
                packet_id=pid,
            )
        except Exception as e:
            self.log(f"  council call FAILED: {e}")
            packet.set_status(pid, "failed",
                              notes=f"council: {type(e).__name__}: {str(e)[:200]}")
            return {"packet_id": pid, "status": "failed",
                    "error": f"{type(e).__name__}: {str(e)[:200]}"}

        elapsed = time.time() - t0

        # Persist the chairman's text as the primary finding.
        packet.write_finding(
            pid,
            role="primary",
            agent="council",
            target=f"{result.chairman_real_provider}:{result.chairman_real_model}",
            content=result.final,
            status="ok",
            cost_usd=result.cost_usd_total,
            duration_sec=elapsed,
        )

        # Per-proposer findings → audit substrate (for council debug + future
        # training data). Cheap files, on the same goal's findings/.
        for prop in result.proposals:
            packet.write_finding(
                pid,
                role=f"council_propose_{prop.proposer_label}",
                agent=f"council:{prop.persona}",
                target=f"{prop.real_provider}:{prop.real_model}",
                content=prop.text,
                status="ok",
                cost_usd=prop.cost_usd,
                duration_sec=0.0,
            )

        packet.set_status(pid, "verified",
                          notes=f"council triage={result.triage_tier} "
                                f"cost=${result.cost_usd_total:.4f}")
        self.log(
            f"  ✓ verified: triage={result.triage_tier} "
            f"cost=${result.cost_usd_total:.4f} "
            f"chairman={result.chairman_real_provider}:"
            f"{result.chairman_real_model}"
        )

        # Self-eval packets emit a HIGH thought so mailer + narrator surface score.
        if (p.get("title") or "").startswith("Self-evaluation:"):
            self._emit_self_eval_thought(pid, goal_key, p["title"], result.final)
        return {
            "packet_id": pid,
            "status": "verified",
            "triage": result.triage_tier,
            "cost_usd": result.cost_usd_total,
            "chairman": f"{result.chairman_real_provider}:{result.chairman_real_model}",
        }

    def _emit_approval_thought(self, p: dict) -> None:
        """Surface a one-time HIGH 'approval' thought for an auto_level=low packet
        so it reaches Alperen instead of silently rotting. Deduped per packet."""
        pid = p["id"]
        goal_key = p.get("goal_key", "")
        title = f"Onay bekliyor: {(p.get('title') or '')[:64]}"
        body = (
            f"Packet {pid} (goal {goal_key}) auto_level=low — otomatik koşmaz, senin "
            f"onayın gerekiyor. Onayla: `karpathy approve {pid}` (sonra worker koşturur)."
        )
        ts = db.now()
        with db.conn() as c:
            exists = c.execute(
                "SELECT 1 FROM thoughts WHERE kind='approval' AND status IN "
                "('pending','surfaced') AND body LIKE ?", (f"%{pid}%",),
            ).fetchone()
            if exists:
                return
            c.execute(
                "INSERT INTO thoughts "
                "(ts, source, goal_key, kind, priority, title, body, status) "
                "VALUES (?, ?, ?, 'approval', 'high', ?, ?, 'pending')",
                (ts, "worker:approval", goal_key, title, body),
            )
        self.log(f"  ⏸ approval thought emitted for {pid}")

    def _emit_self_eval_thought(self, pid: str, goal_key: str,
                                title: str, finding_text: str) -> None:
        """Parse score + verdict from self-eval finding, write a HIGH thought."""
        import re
        score = None
        for pat in [r"Score\s*[:\-]?\s*(\d{1,3})\s*/\s*100",
                    r"Score\s*[:\-]?\s*(\d{1,3})",
                    r"\b(\d{2,3})\s*/\s*100\b"]:
            m = re.search(pat, finding_text, re.IGNORECASE)
            if m:
                try:
                    n = int(m.group(1))
                    if 0 <= n <= 100:
                        score = n
                        break
                except ValueError:
                    pass
        verdict = "?"
        m = re.search(r"\bverdict\b[^A-Z]{0,30}\b(KEEP|REVISE|REJECT)\b",
                      finding_text, re.IGNORECASE)
        if m:
            verdict = m.group(1).upper()
        else:
            # Fallback: any standalone KEEP/REVISE/REJECT in the text
            m2 = re.search(r"\b(KEEP|REVISE|REJECT)\b", finding_text)
            if m2:
                verdict = m2.group(1).upper()

        goal_label = title.replace("Self-evaluation:", "").strip()[:60]
        if score is not None:
            t_title = f"Goal scored {score}/100 — verdict {verdict}: {goal_label}"
        else:
            t_title = f"Goal self-evaluated (verdict {verdict}): {goal_label}"

        # Extract first 'lessons' or main verdict line as body
        body_snippet = ""
        for marker in ("lesson", "verdict", "criteria-met", "score"):
            idx = finding_text.lower().find(marker)
            if idx > 0:
                body_snippet = " ".join(finding_text[idx: idx + 400].split())
                break
        if not body_snippet:
            body_snippet = " ".join(finding_text.split())[:400]

        ts = db.now()
        with db.conn() as c:
            c.execute(
                "INSERT INTO thoughts "
                "(ts, source, goal_key, kind, priority, title, body, status, surfaced_at) "
                "VALUES (?, ?, ?, 'self-improve', 'high', ?, ?, 'surfaced', ?)",
                (ts, f"director:{goal_key}:eval", goal_key,
                 t_title, body_snippet, ts),
            )
        self.log(f"  ⭐ self-eval thought emitted: {t_title[:70]}")

    async def _process_action(self, pid: str, goal_key: str, body: str) -> dict:
        """Action packets execute via ActionRunner instead of council."""
        from .action_runner import ActionRunner
        runner = ActionRunner()
        t0 = __import__("time").time()
        run = await runner.run_packet_body(body)
        elapsed = __import__("time").time() - t0

        # Write a finding with the markdown summary.
        packet.write_finding(
            pid,
            role="action",
            agent="executor",
            target="bwrap+files",
            content=run.to_markdown(),
            status="ok" if run.ok else "fail",
            cost_usd=0.0,
            duration_sec=elapsed,
        )

        if run.aborted:
            packet.set_status(pid, "failed",
                              notes=f"action aborted: {run.abort_reason[:200]}")
            self.log(f"  ✗ action ABORTED: {run.abort_reason}")
            return {
                "packet_id": pid, "status": "failed",
                "reason": run.abort_reason,
                "steps_ok": sum(1 for s in run.steps if s.ok),
                "steps_total": len(run.steps),
            }
        if not run.ok:
            packet.set_status(pid, "failed",
                              notes=f"action partial fail "
                                    f"{sum(1 for s in run.steps if s.ok)}/"
                                    f"{len(run.steps)}")
            self.log(f"  ✗ action PARTIAL: "
                     f"{sum(1 for s in run.steps if s.ok)}/{len(run.steps)} ok")
            return {
                "packet_id": pid, "status": "failed",
                "steps_ok": sum(1 for s in run.steps if s.ok),
                "steps_total": len(run.steps),
            }

        packet.set_status(pid, "verified",
                          notes=f"action {len(run.steps)} steps OK")
        self.log(f"  ✓ action verified: {len(run.steps)} steps")
        return {
            "packet_id": pid,
            "status": "verified",
            "steps_total": len(run.steps),
            "steps_ok": len(run.steps),
        }
