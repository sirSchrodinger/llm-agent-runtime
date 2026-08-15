"""Director — per-goal owner that auto-decomposes a goal into packets.

One Director per active goal. agent_id = `director:<goal-key>`.

Tick logic:
  1. Read goal.md + state.yaml + template (templates/<template>.md).
  2. Check existing packets — if there are already ≥N pending/running, skip
     (no over-spawning).
  3. Call frontier model (router T3 — claude_sub:opus by default) with a
     structured decomposition prompt that includes:
        - goal text
        - template content
        - recent findings (to avoid spawning duplicates)
        - SELF_EDIT_ALLOWLIST awareness (meta template only)
  4. Parse JSON spawn list.
  5. For each spawn: packet.add() with auto_level annotation in notes.

Auto-level convention (stored in packets.notes as a JSON marker):
  notes JSON shape: {"auto_level": "high|med|low", "spawned_by": "director", ...}

The Worker (Faz 3.4) reads this and respects the gate.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..brains.canonical import build
from ..brains.factory import build_default_router
from ..brains.provider import family_of
from ..brains.router import RouteRequest, TIER_T3
from ..core import db, packet, user_context, memory
from ..core.goal import GOALS_DIR
from .base import BaseAgent


MAX_PENDING_PER_GOAL = 5         # skip if ≥ this many pending+running
DECOMPOSE_MAX_TOKENS = 3000

TEMPLATES_DIR = (
    Path(__file__).resolve().parent.parent.parent / "templates"
)


DIRECTOR_SYSTEM = (
    "You are the DIRECTOR brain for one Alperen-owned goal in karpathy. "
    "You DECOMPOSE the goal into 3-5 concrete packets. You are an autonomous "
    "extension of Alperen — every packet must either move the goal forward "
    "or honestly clarify a blocker.\n\n"
    "Your output is a single JSON object — NO prose, NO meta-commentary:\n"
    "{\n"
    "  \"summary\": \"<one paragraph: what this decomposition pass does>\",\n"
    "  \"packets\": [\n"
    "    {\n"
    "      \"type\": \"<one of the template's packet types>\",\n"
    "      \"title\": \"<concise, ≤60 chars>\",\n"
    "      \"body\": \"<full prompt for the worker: question, deliverable, "
    "                 acceptance criteria>\",\n"
    "      \"auto_level\": \"high|low\",\n"
    "      \"rationale\": \"<one sentence: why this packet now>\"\n"
    "    }\n"
    "  ],\n"
    "  \"lessons\": [   // OPTIONAL, usually empty — see rule 9\n"
    "    {\n"
    "      \"pattern_name\": \"<short-kebab-id of a DURABLE, goal-agnostic "
    "methodology rule you just learned>\",\n"
    "      \"description\": \"<one line: the rule itself>\",\n"
    "      \"content\": \"<≤1 sentence: when / how to apply it>\"\n"
    "    }\n"
    "  ]\n"
    "}\n\n"
    "Rules:\n"
    " 1. Use packet types from the template's 'Typical packet types' list.\n"
    " 2. auto_level: 'high' = auto-run (default for almost everything). "
    "    'low' = NEVER auto-run, only Alperen can trigger (use only for "
    "    code self-edits or actions with external side-effects like email "
    "    sends). Never use 'med' — karpathy is autonomous-by-default.\n"
    " 3. Each packet body is self-contained — the worker won't see the goal "
    "    again. Include the question + what 'done' looks like.\n"
    " 4. Don't spawn duplicates of packets that already exist or have "
    "    findings (the existing-packets summary lists them).\n"
    " 5. Prefer 3 strong packets over 5 mediocre ones.\n"
    " 6. Packet body discipline: reference code as `file_path:line_number` "
    "when applicable, name concrete deliverables ('function X must return "
    "Y'), and brief the worker like a smart colleague who just walked in "
    "— enough context to make judgment calls. Never write 'based on the "
    "research, do Z' — that delegates synthesis you should be doing.\n"
    " 7. compute/literature/discussion packets run in a TEXT-ONLY brain with "
    "NO filesystem access — it cannot read or write files. NEVER instruct a "
    "non-action packet to 'read findings/X.json' or 'write findings/Y.md'. If "
    "a packet needs prior results, INLINE the actual content it needs into the "
    "body; the worker returns its answer as text, not a file. Only 'action' "
    "packets touch the filesystem.\n"
    " 8. ACTIONABILITY BEFORE RANKING — when the goal asks you to rank, "
    "select, or recommend among EXTERNAL options (channels, platforms, jobs, "
    "tools, bounties, opportunities, leads), you MUST spawn one ground-truth "
    "VERIFICATION packet per top candidate that confirms the success path is "
    "actually OPEN, and that packet MUST be verified before any "
    "scorecard / ranking / synthesis packet. For each candidate verify: (a) "
    "LIVE — reachable, not dead / acquired / archived / 404; (b) OPEN — the "
    "slot is unclaimed, no existing winner / merged-or-pending PR / assignee "
    "already holds it; (c) UNGATED — no 'reserved' / eligibility / interview "
    "wall that excludes Alperen; (d) REACHES HIM — the payoff actually lands "
    "(TR-payable rail, real contract, etc.). Surface fit + nominal eligibility "
    "is NOT sufficient — a recommendation built on unverified actionability is "
    "a DEFECT (e.g. ranking a bounty board #1 when every live bounty is "
    "claimed, on a frozen repo, or interview-gated). If a candidate cannot be "
    "verified actionable, label it UNVERIFIED and never rank it #1.\n"
    " 9. LESSONS (the `lessons` field) — usually EMPTY. Emit a lesson ONLY when "
    "this tick taught you a DURABLE, goal-agnostic methodology rule worth "
    "applying to FUTURE goals (not a fact about this goal, not a per-tick "
    "observation). The 'LESSONS LEARNED' block above is your own accumulated "
    "memory; add to it sparingly and never restate a lesson already shown there."
)


_TITLE_STOP = {
    "a", "an", "the", "of", "for", "to", "and", "or", "in", "on", "into",
    "with", "from", "by", "per", "via", "that", "this", "over", "existing",
}


def _title_sig(title: str) -> set[str]:
    """Significant-token signature of a packet title (lowercase, drop
    stopwords / pure numbers / 1-2 char tokens). Used for dedup matching."""
    toks = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {t for t in toks if t not in _TITLE_STOP and not t.isdigit() and len(t) > 2}


def _titles_dup(a: set[str], b: set[str]) -> bool:
    """True if two title signatures are ~the same packet (Jaccard ≥ 0.55 with
    ≥3 shared significant tokens). Catches 'Synthesize Final Leads & Craft
    Opening Lines' ≈ 'Synthesize ≥10 local leads + opening lines'."""
    if not a or not b:
        return False
    inter = a & b
    if len(inter) < 3:
        return False
    return len(inter) / len(a | b) >= 0.55


class Director(BaseAgent):
    """Per-goal director.

    Construct with Director(goal_key) — agent_id becomes `director:<goal-key>`.
    """

    role = "director"

    def __init__(self, goal_key: str, *, router=None):
        self.goal_key = goal_key
        agent_id = f"director:{goal_key}"
        super().__init__(agent_id=agent_id, role="director")
        # Lazy router — share if provided (worker passes its own).
        self._router = router or build_default_router()[0]

    # ── public API ───────────────────────────────────────────────────

    async def _tick_impl(self) -> dict[str, Any]:
        with db.conn() as c:
            goal_row = c.execute(
                "SELECT * FROM goals WHERE key = ?", (self.goal_key,)
            ).fetchone()
        if not goal_row:
            return {"skipped": True, "reason": f"no goal {self.goal_key}"}
        goal = dict(goal_row)
        if goal["status"] != "active":
            return {"skipped": True, "reason": f"goal status={goal['status']}"}

        # Don't over-spawn. Count deferred too — they're "open work" awaiting
        # approval; spawning more on top of them is queue inflation.
        existing = packet.list_by_goal(self.goal_key)
        open_count = sum(
            1 for p in existing if p["status"] in ("pending", "running", "deferred")
        )
        if open_count >= MAX_PENDING_PER_GOAL:
            return {
                "skipped": True,
                "reason": f"{open_count} packets already open (pending/running/deferred) "
                          f"≥ cap {MAX_PENDING_PER_GOAL}",
                "goal_key": self.goal_key,
            }

        # End-of-goal self-evaluation: when all existing packets are terminal
        # (verified/failed/archived) AND there's at least one verified output
        # AND no eval packet exists yet → spawn ONE evaluation packet.
        terminal = ("verified", "failed", "archived", "abandoned")
        all_terminal = bool(existing) and all(p["status"] in terminal for p in existing)
        has_verified = any(p["status"] == "verified" for p in existing)
        has_eval = any(p["title"].startswith("Self-evaluation:") for p in existing)
        if all_terminal and has_verified and not has_eval:
            eval_id = self._spawn_self_eval(goal, existing)
            return {
                "goal_key": self.goal_key,
                "spawned": [{"id": eval_id, "auto": "high", "kind": "self-eval"}],
                "skipped_existing": len(existing),
                "phase": "self-eval",
            }
        if has_eval and open_count == 0:
            # Eval already done, goal truly complete — no more spawning.
            return {
                "skipped": True,
                "reason": "goal complete — self-eval done, no more packets",
                "goal_key": self.goal_key,
            }

        spawn_list = await self.decompose(goal, existing)
        if not spawn_list:
            return {
                "skipped": True,
                "reason": "decompose returned empty",
                "goal_key": self.goal_key,
            }

        # Inherited context from parent goal(s) via cross_goal_link.
        # Computed once per tick, prepended to every spawned packet's body
        # so council subprocesses see prior-round findings without extra setup.
        from ..core.goal_inheritance import get_inherited_context
        inherited = get_inherited_context(self.goal_key)
        if inherited:
            self.log(f"inherited context: {len(inherited)} chars "
                     f"(~{len(inherited)//4} tokens) from parent goal(s)")

        # Spawn — with deterministic dedup so we never re-create a packet whose
        # title is ~equivalent to one that already exists (ANY status, incl.
        # archived). The LLM is *told* not to dup (rule 4) but doesn't reliably
        # honor it, and it only sees the last 20 existing titles — so enforce it
        # in code. Without this, goals loop forever re-spawning the same
        # "Synthesize leads" packet and never converge.
        existing_sigs = [_title_sig(p.get("title", "")) for p in existing]
        spawned = []
        deduped = 0
        for spec in spawn_list:
            try:
                sig = _title_sig(spec.get("title", ""))
                if any(_titles_dup(sig, es) for es in existing_sigs):
                    deduped += 1
                    self.log(f"  dedup-skip (≈existing): {spec.get('title', '')[:50]}")
                    continue
                notes = json.dumps({
                    "auto_level": spec.get("auto_level", "med"),
                    "spawned_by": self.agent_id,
                    "rationale": spec.get("rationale", "")[:300],
                })
                body = spec.get("body", "")
                if inherited:
                    body = inherited + body
                # Ground the worker (it only ever sees this body, never the goal
                # or director system) in who Alperen is — fixes the no-user-context
                # / generic-matching gap (feedback_karpathy_no_user_context).
                body = (
                    "## Context — this work is for Alperen (real profile; tailor "
                    "to it, don't invent facts):\n\n"
                    + user_context.preamble()
                    + "\n\n---\n\n"
                    + body
                )
                pid = packet.add(
                    self.goal_key,
                    title=spec.get("title", "(untitled)")[:80],
                    body=body,
                    type=spec.get("type", "compute") if spec.get("type") in
                         {"compute","literature","discussion","action",
                          "verify-cite","address-critic","fill-gap","explore"}
                         else "compute",
                    spawned_by=self.agent_id,
                )
                # Persist notes (auto_level marker) — packet.add doesn't take notes.
                with db.conn() as c:
                    c.execute(
                        "UPDATE packets SET notes = ? WHERE id = ?",
                        (notes, pid),
                    )
                spawned.append({"id": pid, "auto": spec.get("auto_level", "med")})
                existing_sigs.append(sig)   # block within-batch dups too
                self.log(
                    f"spawn {pid}  auto={spec.get('auto_level', 'med')}  "
                    f"{spec.get('title', '')[:50]}"
                )
            except Exception as e:
                self.log(f"  spawn FAILED: {e}")

        if deduped:
            self.log(f"deduped {deduped} near-duplicate spawn(s) this tick")
        return {
            "goal_key": self.goal_key,
            "spawned": spawned,
            "deduped": deduped,
            "skipped_existing": open_count,
        }

    def _spawn_self_eval(self, goal: dict, existing: list[dict]) -> str:
        """Spawn one final self-evaluation packet that scores the goal vs
        acceptance criteria. Auto-level high so worker drains it on next tick.
        """
        n_verified = sum(1 for p in existing if p["status"] == "verified")
        n_failed = sum(1 for p in existing if p["status"] == "failed")
        n_archived = sum(1 for p in existing if p["status"] == "archived")

        body = (
            f"# Self-evaluation: {goal['title']}\n\n"
            f"This goal has reached terminal state: "
            f"{n_verified} verified, {n_failed} failed, {n_archived} archived.\n\n"
            f"## Your task\n\n"
            f"Score this goal HONESTLY against its acceptance criteria. "
            f"You must produce:\n\n"
            f"1. **Score**: integer 0-100. Be calibrated — 90+ is rare, "
            f"80-89 is 'mostly delivered with caveats', 60-79 is 'partially "
            f"delivered, useful but incomplete', <60 is 'underdelivered or off-target'.\n"
            f"2. **Criteria-met**: bulleted list of acceptance criteria that "
            f"were genuinely satisfied (cite the finding that satisfies each).\n"
            f"3. **Criteria-missed**: bulleted list of criteria NOT met — "
            f"with the honest reason (insufficient data? wrong framing? "
            f"council disagreement? execution failure?).\n"
            f"4. **3 lessons**: what would make the NEXT goal of similar shape "
            f"deliver higher? Concrete, not generic.\n"
            f"5. **Verdict line**: 'KEEP' (output usable as-is) / "
            f"'REVISE' (output needs another pass) / "
            f"'REJECT' (output not worth using; goal mis-scoped).\n\n"
            f"## Acceptance criteria (from goal definition)\n\n"
            f"{(goal.get('acceptance_criteria') or '(not specified — use goal title as proxy)')[:1500]}\n\n"
            f"## Available evidence\n\n"
            f"All verified findings live under `goals/{self.goal_key}/findings/`. "
            f"Reason from goal title + criteria + the verified-count summary above.\n\n"
            f"Output format: prose with the 5 sections above. Lead with the "
            f"Score on its own line for easy parsing."
        )

        pid = packet.add(
            self.goal_key,
            title=f"Self-evaluation: {goal['title'][:60]}",
            body=body,
            type="compute",
            spawned_by=f"{self.agent_id}:self-eval",
        )
        with db.conn() as c:
            c.execute(
                "UPDATE packets SET notes = ? WHERE id = ?",
                (json.dumps({
                    "auto_level": "high",
                    "spawned_by": f"{self.agent_id}:self-eval",
                    "rationale": "all packets terminal — final goal score",
                }), pid),
            )
        self.log(f"spawn self-eval {pid}  goal={self.goal_key}")
        return pid

    # ── decompose ────────────────────────────────────────────────────

    async def decompose(
        self,
        goal: dict,
        existing_packets: list[dict],
    ) -> list[dict]:
        """Call frontier model to produce a JSON spawn list."""
        template_text = self._load_template(goal.get("template") or "investigation")
        goal_text = self._read_goal_md(goal["key"])
        existing_summary = self._summarize_existing(existing_packets)

        lessons_block = memory.render_procedural()
        system = (
            DIRECTOR_SYSTEM
            + (("\n\n" + lessons_block) if lessons_block else "")
            + "\n\n## WHO ALPEREN IS — ground every packet in this real profile\n"
            + "(this goal exists for Alperen; tailor targets and recommendations to "
            + "his actual skills, shipped work, and constraints; never invent — if a "
            + "needed fact isn't here, say 'verify with Alperen')\n\n"
            + user_context.preamble()
            + "\n\n## goal template guidance\n\n"
            + template_text
        )
        user = (
            f"## goal\n{goal_text}\n\n"
            f"## existing packets\n{existing_summary}\n\n"
            f"## task\nProduce the spawn JSON now."
        )

        req = build(system=system, user=user, max_tokens=DECOMPOSE_MAX_TOKENS)

        try:
            rr = await self._router.route(RouteRequest(
                req=req, role="director_decompose", agent=self.agent_id,
                goal_key=self.goal_key,
                tier_preference=TIER_T3,
                preferred_family="anthropic",   # claude_sub:opus is the workhorse
            ))
        except Exception as e:
            self.log(f"decompose router FAILED: {e}")
            return []

        parsed = _parse_decomposition(rr.result.text)
        self._persist_lessons(rr.result.text)
        return parsed

    @staticmethod
    def _persist_lessons(text: str) -> None:
        """Pull an optional `lessons` array out of the decomposition JSON and
        write each into procedural memory (upsert + cap handled downstream).
        Soft-fails: a malformed/absent lessons field never breaks a tick."""
        try:
            m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", text)
            raw = m.group(1) if m else None
            if raw is None:
                m = re.search(r"\{[\s\S]*\}", text)
                raw = m.group(0) if m else None
            if not raw:
                return
            obj = json.loads(raw)
            for L in (obj.get("lessons") or [])[:3]:
                if isinstance(L, dict) and L.get("pattern_name") and L.get("description"):
                    memory.add_procedural(
                        L["pattern_name"], L["description"], L.get("content", ""))
        except Exception:
            pass

    # ── helpers ──────────────────────────────────────────────────────

    def _load_template(self, template_key: str) -> str:
        path = TEMPLATES_DIR / f"{template_key}.md"
        if not path.exists():
            path = TEMPLATES_DIR / "investigation.md"
        try:
            return path.read_text()
        except Exception:
            return ""

    def _read_goal_md(self, goal_key: str) -> str:
        md_path = GOALS_DIR / goal_key / "goal.md"
        if md_path.exists():
            try:
                return md_path.read_text()
            except Exception:
                pass
        # Fall back to title.
        with db.conn() as c:
            row = c.execute(
                "SELECT title, intake_raw FROM goals WHERE key = ?",
                (goal_key,),
            ).fetchone()
            if row:
                return f"# {row['title']}\n\n{row['intake_raw']}"
        return ""

    def _summarize_existing(self, packets_: list[dict]) -> str:
        if not packets_:
            return "(none — fresh goal)"
        lines = []
        for p in packets_[-20:]:
            lines.append(
                f"- [{p['status']}] {p['type']} — {p['title'][:80]}"
            )
        return "\n".join(lines)


def _parse_decomposition(text: str) -> list[dict]:
    """Pull the spawn list out of the director's JSON response."""
    # Try fenced JSON first
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [m.group(1)] if m else []
    # Then bare object
    if not candidates:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            candidates.append(m.group(0))
    for c in candidates:
        try:
            obj = json.loads(c)
            packets = obj.get("packets") or []
            if isinstance(packets, list) and packets:
                # Sanitize entries — only well-formed ones survive.
                cleaned = []
                for p in packets:
                    if not isinstance(p, dict):
                        continue
                    if not p.get("title") or not p.get("body"):
                        continue
                    al = (p.get("auto_level") or "med").lower()
                    if al not in ("high", "med", "low"):
                        al = "med"
                    p["auto_level"] = al
                    cleaned.append(p)
                return cleaned
        except json.JSONDecodeError:
            continue
    return []
