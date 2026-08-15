"""Coding loop — Architect/Editor split + Agentless 3-phase pipeline.

This module is the BRAIN side of self-coding. The actual file edits, git
ops, and subprocess execution live in `agents/executor.py` (Faz 5). Here
we only:

  1. ARCHITECT (frontier model)  →  plan
  2. LOCATE (cheap model + repo)  →  which files
  3. EDITOR (cheap model)         →  emit unified diff
  4. (deferred to executor)        →  apply diff, run tests, validate

References (Faz 1 research synthesis):
  - Aider Architect/Editor (Paul Gauthier 2025):
    https://generaitelabs.com/aider-implements-new-architect-editor-approach-for-ai-assisted-coding/
  - Agentless 3-phase pipeline (arXiv:2407.01489): locate → patch → validate
    https://arxiv.org/pdf/2407.01489
  - Anthropic Building Effective Agents (Dec 2024): orchestrator-workers
    + evaluator-optimizer.

# IMPORTANT SAFETY POLICY
# ─────────────────────────────────────────────────────────────────────
# Until karpathy v0.5:
#   - This module ONLY produces a TaskPlan + Patch dict.
#   - It NEVER writes to disk, NEVER runs commands, NEVER touches git.
#   - The caller (CLI or executor agent) decides whether to apply.
#   - Self-editing the core karpathy codebase (master/router/council) is
#     DISABLED. Only provider adaptors / docs / templates may be self-edited.
# This is to prevent v0.X karpathy from accidentally breaking its own loop
# while still in early development (per Faz 1 research recommendation).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .canonical import build
from .council import _parse_json_block
from .provider import family_of
from .router import RouteRequest, Router, TIER_T2, TIER_T3


# ─── Safety: which files karpathy is allowed to self-edit (v0.X) ──────


SELF_EDIT_ALLOWLIST = (
    "karpathy/brains/claude_api.py",
    "karpathy/brains/claude_sub.py",
    "karpathy/brains/openai_api.py",
    "karpathy/brains/codex_cli.py",
    "karpathy/brains/gemini_api.py",
    "karpathy/brains/gemini_cli.py",
    "karpathy/brains/deepseek.py",
    "karpathy/brains/openrouter.py",
    "karpathy/brains/_cli_util.py",
    "templates/",
    "prompts/",
    "docs/",
)

SELF_EDIT_DENYLIST = (
    "karpathy/brains/coding_loop.py",      # cannot self-modify the loop itself
    "karpathy/brains/council.py",
    "karpathy/brains/router.py",
    "karpathy/agents/",                    # master/director/worker/executor untouchable v0.X
    "karpathy/core/",
    "migrations/",
)


def self_edit_allowed(rel_path: str) -> bool:
    """Return True if karpathy may self-edit this path in v0.X.

    Logic: must match SELF_EDIT_ALLOWLIST AND not match SELF_EDIT_DENYLIST.
    Prefix matching."""
    rp = rel_path.lstrip("/").replace("\\", "/")
    if any(rp.startswith(p) for p in SELF_EDIT_DENYLIST):
        return False
    if any(rp == p or rp.startswith(p) for p in SELF_EDIT_ALLOWLIST):
        return True
    return False


# ─── Prompts ─────────────────────────────────────────────────────────


ARCHITECT_PROMPT = (
    "You are the ARCHITECT brain. You receive a coding task and produce a "
    "STRUCTURED plan that a cheaper editor brain can execute mechanically.\n\n"
    "Your output is JSON only:\n"
    "{\n"
    "  \"summary\": \"<one paragraph: what we are doing and why>\",\n"
    "  \"acceptance\": [\"<bullet>\", ...],\n"
    "  \"files_to_touch\": [\n"
    "    {\"path\": \"<relative>\", \"intent\": \"create|modify|delete\", \"why\": \"...\"}\n"
    "  ],\n"
    "  \"tests_to_add_or_run\": [\"<pytest path or command>\"],\n"
    "  \"risks\": [\"<bullet>\"],\n"
    "  \"out_of_scope\": [\"<things deliberately not done>\"]\n"
    "}\n\n"
    "Be concrete. NO code in this stage — that's the editor's job. If the "
    "task is ambiguous, list the ambiguity in `risks` AND pick the most "
    "defensible interpretation; do not stall."
)

LOCATE_PROMPT = (
    "You are the LOCATOR. You receive a coding task and a directory listing "
    "of the relevant repo. Identify the small set of files (≤6) most likely "
    "to need changes. Use filenames + your knowledge of typical Python "
    "package conventions — DO NOT speculate beyond what the listing shows.\n\n"
    "Output JSON: {\"candidates\": [{\"path\": \"...\", \"confidence\": "
    "\"high|med|low\", \"reason\": \"<short>\"}], \"open_questions\": [\"...\"]}"
)

EDITOR_PROMPT = (
    "You are the EDITOR brain. Apply the architect's plan to ONE specific "
    "file. Output ONLY a unified diff (`--- a/<path>` / `+++ b/<path>` / "
    "`@@` hunks). No prose, no fences, no commentary. If you cannot produce "
    "a clean diff because the file content is needed and not shown, output "
    "exactly the marker `NEEDS_FILE_CONTENT: <path>` and nothing else."
)


# ─── Data classes ────────────────────────────────────────────────────


@dataclass
class FileTarget:
    path: str
    intent: str          # "create" | "modify" | "delete"
    why: str
    confidence: str = "med"


@dataclass
class TaskPlan:
    task: str
    summary: str = ""
    acceptance: list[str] = field(default_factory=list)
    files_to_touch: list[FileTarget] = field(default_factory=list)
    tests_to_add_or_run: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    architect_real_provider: str = ""
    architect_real_model: str = ""
    cost_usd: float = 0.0
    elapsed_sec: float = 0.0


@dataclass
class PatchAttempt:
    file_path: str
    diff_text: str | None
    needs_content: bool          # True if editor said NEEDS_FILE_CONTENT
    error: str | None = None
    editor_real_provider: str = ""
    editor_real_model: str = ""
    cost_usd: float = 0.0
    elapsed_sec: float = 0.0


@dataclass
class CodingPlanResult:
    """What `plan()` returns — a complete blueprint, NOT applied changes."""
    task: str
    plan: TaskPlan
    patches: list[PatchAttempt]
    self_edit_blocked: list[str] = field(default_factory=list)   # paths denied by SELF_EDIT_DENYLIST
    cost_usd_total: float = 0.0
    elapsed_sec: float = 0.0

    def has_unapplied_questions(self) -> bool:
        return any(p.needs_content for p in self.patches) or bool(self.plan.risks)

    def to_audit_json(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "plan_summary": self.plan.summary,
            "files_planned": [vars(f) for f in self.plan.files_to_touch],
            "patches_attempted": [
                {
                    "path": p.file_path,
                    "diff_bytes": len(p.diff_text or ""),
                    "needs_content": p.needs_content,
                    "error": p.error,
                    "model": f"{p.editor_real_provider}:{p.editor_real_model}",
                } for p in self.patches
            ],
            "self_edit_blocked": self.self_edit_blocked,
            "cost_usd_total": round(self.cost_usd_total, 6),
            "elapsed_sec": round(self.elapsed_sec, 3),
        }


# ─── Orchestrator ────────────────────────────────────────────────────


@dataclass
class CodingLoopConfig:
    architect_provider: str           # frontier router key (Opus / Gemini 2.5 Pro / GPT-5.5)
    editor_provider: str              # cheap router key (Haiku / Flash / Sonnet)
    locator_provider: str             # cheap (could be same as editor)
    transcripts_dir: Path
    enable_self_edit_guard: bool = True
    max_files: int = 6


class CodingLoop:
    """Two-model Architect/Editor coding agent.

    Usage:
        loop = CodingLoop(router, config)
        plan_result = await loop.plan(
            task="Add timeout retry to deepseek adapter",
            repo_root=Path("~/karpathy"),
            agent="executor",
        )
        # caller (executor.py in Faz 5) applies plan_result.patches
    """

    def __init__(self, router: Router, config: CodingLoopConfig):
        self.router = router
        self.config = config
        self.config.transcripts_dir.mkdir(parents=True, exist_ok=True)

    # ── public API ───────────────────────────────────────────────────

    async def plan(
        self,
        *,
        task: str,
        repo_root: Path,
        agent: str,
        goal_key: str | None = None,
        packet_id: str | None = None,
        file_contents: dict[str, str] | None = None,
    ) -> CodingPlanResult:
        """Produce a complete blueprint (no execution).

        `file_contents` is an optional map of {rel_path: file_text} the caller
        provides. If a file the editor needs isn't here, the editor returns
        NEEDS_FILE_CONTENT and the caller (executor.py in Faz 5) is expected
        to read it and re-invoke. This keeps the loop pure (no I/O)."""
        started = dt.datetime.now(dt.UTC).timestamp()
        session_id = secrets.token_hex(6)
        cost_total = 0.0

        # 1) Architect — produce plan
        plan, plan_cost = await self._architect(task, agent, goal_key, packet_id)
        cost_total += plan_cost

        # 2) Optional locator pass — narrow file candidates if architect was vague
        if not plan.files_to_touch:
            located, loc_cost = await self._locate(task, repo_root, agent,
                                                   goal_key, packet_id)
            cost_total += loc_cost
            plan.files_to_touch = located[: self.config.max_files]

        # 3) Safety: filter against SELF_EDIT_DENYLIST
        safe_targets: list[FileTarget] = []
        blocked: list[str] = []
        for tgt in plan.files_to_touch[: self.config.max_files]:
            if self.config.enable_self_edit_guard and not self_edit_allowed(tgt.path):
                blocked.append(tgt.path)
                continue
            safe_targets.append(tgt)

        # 4) Editor — one patch per safe target
        patches: list[PatchAttempt] = []
        for tgt in safe_targets:
            patch, patch_cost = await self._editor(
                task, plan, tgt, file_contents, agent, goal_key, packet_id,
            )
            cost_total += patch_cost
            patches.append(patch)

        result = CodingPlanResult(
            task=task,
            plan=plan,
            patches=patches,
            self_edit_blocked=blocked,
            cost_usd_total=round(cost_total, 6),
            elapsed_sec=round(dt.datetime.now(dt.UTC).timestamp() - started, 3),
        )
        self._dump_audit(session_id, result, goal_key, packet_id)
        return result

    # ── stages ───────────────────────────────────────────────────────

    async def _architect(self, task, agent, goal_key, packet_id) -> tuple[TaskPlan, float]:
        req = build(system=ARCHITECT_PROMPT, user=task, max_tokens=2500)
        rr = await self.router.route(RouteRequest(
            req=req, role="coding_architect", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T3,
            preferred_family=family_of(self.config.architect_provider.split(":")[0]),
        ))
        parsed = _parse_json_block(rr.result.text) or {}
        plan = TaskPlan(
            task=task,
            summary=str(parsed.get("summary", ""))[:2000],
            acceptance=[str(x) for x in (parsed.get("acceptance") or [])][:20],
            files_to_touch=[
                FileTarget(
                    path=str(f.get("path", "")),
                    intent=str(f.get("intent", "modify")),
                    why=str(f.get("why", ""))[:200],
                )
                for f in (parsed.get("files_to_touch") or [])
            ],
            tests_to_add_or_run=[
                str(x) for x in (parsed.get("tests_to_add_or_run") or [])
            ],
            risks=[str(x) for x in (parsed.get("risks") or [])],
            out_of_scope=[str(x) for x in (parsed.get("out_of_scope") or [])],
            architect_real_provider=rr.provider_key,
            architect_real_model=rr.model_id,
        )
        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )
        plan.cost_usd = cost
        return plan, cost

    async def _locate(self, task, repo_root: Path, agent,
                      goal_key, packet_id) -> tuple[list[FileTarget], float]:
        # Cheap directory listing (top-level + common code dirs).
        listing = self._cheap_listing(repo_root)
        user = (
            f"## task\n{task}\n\n"
            f"## repo top-level listing\n```\n{listing}\n```\n"
        )
        req = build(system=LOCATE_PROMPT, user=user, max_tokens=1000)
        rr = await self.router.route(RouteRequest(
            req=req, role="coding_locate", agent=agent,
            goal_key=goal_key, packet_id=packet_id,
            tier_preference=TIER_T2,
            preferred_family=family_of(self.config.locator_provider.split(":")[0]),
        ))
        parsed = _parse_json_block(rr.result.text) or {}
        candidates = [
            FileTarget(
                path=str(c.get("path", "")),
                intent="modify",
                why=str(c.get("reason", ""))[:200],
                confidence=str(c.get("confidence", "med")),
            )
            for c in (parsed.get("candidates") or [])
            if c.get("path")
        ]
        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )
        return candidates, cost

    async def _editor(self, task, plan, target, file_contents,
                      agent, goal_key, packet_id) -> tuple[PatchAttempt, float]:
        content_block = ""
        if file_contents and target.path in file_contents:
            content_block = (
                f"\n## current file content ({target.path})\n```\n"
                + file_contents[target.path]
                + "\n```\n"
            )

        user = (
            f"## task\n{task}\n\n"
            f"## architect plan (relevant slice)\n"
            f"summary: {plan.summary}\n"
            f"acceptance: {plan.acceptance}\n"
            f"file: {target.path}\nintent: {target.intent}\n"
            f"why: {target.why}\n"
            + content_block +
            f"\nProduce ONLY the unified diff for {target.path} or "
            f"`NEEDS_FILE_CONTENT: {target.path}`."
        )
        req = build(system=EDITOR_PROMPT, user=user, max_tokens=4000)
        try:
            rr = await self.router.route(RouteRequest(
                req=req, role="coding_editor", agent=agent,
                goal_key=goal_key, packet_id=packet_id,
                tier_preference=TIER_T2,
                preferred_family=family_of(
                    self.config.editor_provider.split(":")[0]
                ),
            ))
        except Exception as e:
            return PatchAttempt(
                file_path=target.path,
                diff_text=None,
                needs_content=False,
                error=str(e)[:300],
            ), 0.0

        text = rr.result.text.strip()
        needs = text.startswith("NEEDS_FILE_CONTENT")
        diff = None if needs else _extract_diff(text)

        from ..core.prices import cost_usd as _cost
        cost = _cost(
            f"{rr.provider_key}:{rr.model_id}",
            tokens_in=rr.result.tokens_in, tokens_out=rr.result.tokens_out,
            cache_read_tokens=rr.result.cache_read_tokens,
            cache_write_tokens=rr.result.cache_write_tokens,
        )
        return PatchAttempt(
            file_path=target.path,
            diff_text=diff,
            needs_content=needs,
            editor_real_provider=rr.provider_key,
            editor_real_model=rr.model_id,
            cost_usd=cost,
        ), cost

    # ── helpers ──────────────────────────────────────────────────────

    def _cheap_listing(self, repo_root: Path, max_lines: int = 100) -> str:
        """Cheap directory tree for the locator brain."""
        lines: list[str] = []
        try:
            for p in sorted(repo_root.rglob("*.py")):
                rel = p.relative_to(repo_root)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                if "__pycache__" in rel.parts:
                    continue
                lines.append(str(rel))
                if len(lines) >= max_lines:
                    break
        except Exception:
            return "(unable to list)"
        return "\n".join(lines)

    def _dump_audit(self, session_id, result, goal_key, packet_id) -> None:
        path = self.config.transcripts_dir / f"coding-{session_id}.jsonl"
        try:
            with open(path, "w") as f:
                f.write(json.dumps({
                    "kind": "coding_session",
                    "session_id": session_id,
                    "goal_key": goal_key,
                    "packet_id": packet_id,
                    "audited_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                    **result.to_audit_json(),
                }, indent=2, default=str))
        except Exception:
            pass


def _extract_diff(text: str) -> str | None:
    """Pull a unified diff out of the editor's response.

    Editor is instructed to output ONLY the diff, but some models still wrap
    it in ``` fences. This handles both cases."""
    m = re.search(r"```(?:diff|patch)?\s*(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    if text.startswith("--- ") or "\n--- " in text:
        return text
    return None
