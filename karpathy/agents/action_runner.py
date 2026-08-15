"""ActionRunner — converts an `action`-type packet's body into Executor calls.

A Worker, when it sees `packet.type='action'`, hands the packet to this
runner instead of the council. The runner:

  1. Parses the packet body's code fences.
  2. For each block, dispatches to Executor based on the language tag:
        ```bash         → run_bash(...)
        ```write:<path> → write_file(...)
        ```delete:<path>→ delete_file(dangerous=True if explicitly requested)
        ```diff         → apply_diff(...)
  3. Aggregates per-step outputs into a single finding.

Safety:
  - Each block runs sequentially. First failure aborts the rest UNLESS the
    block is tagged `continue-on-fail` in the language line.
  - Executor's NEVER_WRITABLE + WRITABLE_ROOTS + self_edit_allowed all apply.
  - `delete:` blocks REQUIRE `dangerous` in the tag line — defense in depth
    against malicious / hallucinated destructive ops.

This is FAZ 5.5 — body parsing only. Faz 5.6 will add an Architect-step
that converts free-form action descriptions into structured fences.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .executor import Executor, ShellResult, FileOpResult, DiffApplyResult
from .mcp_client import MCPCallResult


@dataclass
class ActionStep:
    language: str          # "bash" | "write" | "delete" | "diff" | "mcp"
    target: str            # path (write/delete), "server:tool" (mcp), or "" (bash/diff)
    flags: set[str]        # e.g. {"continue-on-fail", "dangerous", "no-sandbox", "dry-run"}
    content: str           # body of the fence


@dataclass
class StepResult:
    step: ActionStep
    ok: bool
    summary: str
    raw: Any = None        # ShellResult / FileOpResult / DiffApplyResult


@dataclass
class ActionRunResult:
    steps: list[StepResult] = field(default_factory=list)
    aborted: bool = False
    abort_reason: str | None = None

    @property
    def ok(self) -> bool:
        return not self.aborted and all(s.ok for s in self.steps)

    def to_markdown(self) -> str:
        lines = [f"# Action run — {len(self.steps)} steps "
                 f"({sum(1 for s in self.steps if s.ok)} ok, "
                 f"{sum(1 for s in self.steps if not s.ok)} fail)\n"]
        if self.aborted:
            lines.append(f"**ABORTED:** {self.abort_reason}\n")
        for i, s in enumerate(self.steps, 1):
            tag = "✓" if s.ok else "✗"
            lines.append(f"## step {i} {tag}  `{s.step.language}`"
                         + (f" → `{s.step.target}`" if s.step.target else ""))
            if s.step.flags:
                lines.append(f"flags: {', '.join(sorted(s.step.flags))}")
            lines.append("")
            lines.append(s.summary)
            lines.append("")
        return "\n".join(lines)


# ─── Parser ─────────────────────────────────────────────────────────


_FENCE_RE = re.compile(
    r"```([^\n]*)\n(.*?)\n```",
    re.DOTALL,
)


def parse_action_body(body: str) -> list[ActionStep]:
    """Extract action steps from a packet body's markdown fences."""
    steps: list[ActionStep] = []
    for m in _FENCE_RE.finditer(body):
        tag = (m.group(1) or "").strip()
        content = m.group(2)
        if not tag:
            continue
        # Split tag into language + flags by whitespace OR by ':' for path
        # e.g. "write:/tmp/foo.txt" or "bash continue-on-fail" or "delete:/tmp/old dangerous"
        # SPECIAL: mcp:<server>:<tool> — server names can contain spaces
        # (e.g. "claude.ai Gmail") so we use `|` as the flag separator for
        # mcp tags. Format: `mcp:server:tool | flag1 flag2`
        if tag.startswith("mcp:") and "|" in tag:
            head, flag_str = tag.split("|", 1)
            head = head.strip()
            flag_parts = flag_str.split()
        elif tag.startswith("mcp:"):
            head, flag_parts = tag.strip(), []
        else:
            head, *flag_parts = tag.split()
        flags = {f.strip() for f in flag_parts if f.strip()}

        if head.startswith("write:"):
            steps.append(ActionStep(
                language="write", target=head[len("write:"):], flags=flags,
                content=content,
            ))
        elif head.startswith("delete:"):
            steps.append(ActionStep(
                language="delete", target=head[len("delete:"):], flags=flags,
                content=content,
            ))
        elif head.startswith("mcp:"):
            # Format: ```mcp:<server>:<tool>  [flags...]
            # body = JSON object of args.
            target = head[len("mcp:"):]
            steps.append(ActionStep(
                language="mcp", target=target, flags=flags, content=content,
            ))
        elif head in ("bash", "shell", "sh"):
            steps.append(ActionStep(
                language="bash", target="", flags=flags, content=content,
            ))
        elif head in ("diff", "patch"):
            steps.append(ActionStep(
                language="diff", target="", flags=flags, content=content,
            ))
        # else: silently skip non-action fences (e.g. ```python, ```json)
    return steps


# ─── Runner ─────────────────────────────────────────────────────────


class ActionRunner:
    """Owns an Executor; runs an action packet end-to-end."""

    def __init__(self, executor: Executor | None = None):
        self.executor = executor or Executor()

    async def run_packet_body(
        self,
        body: str,
        *,
        dry_run: bool = False,
    ) -> ActionRunResult:
        steps = parse_action_body(body)
        result = ActionRunResult()

        if not steps:
            result.aborted = True
            result.abort_reason = (
                "no action fences found in body. Use fenced blocks: "
                "```bash, ```write:<path>, ```delete:<path>, ```diff, "
                "```mcp:<server>:<tool>"
            )
            return result

        for step in steps:
            try:
                sr = await self._run_step(step, dry_run=dry_run)
            except Exception as e:
                sr = StepResult(
                    step=step, ok=False,
                    summary=f"runner exception: {type(e).__name__}: {e}",
                )
            result.steps.append(sr)
            if not sr.ok and "continue-on-fail" not in step.flags:
                result.aborted = True
                result.abort_reason = (
                    f"step {len(result.steps)} ({step.language}) failed; "
                    f"no `continue-on-fail` flag — aborting"
                )
                break

        return result

    async def _run_step(
        self, step: ActionStep, *, dry_run: bool,
    ) -> StepResult:
        is_dangerous = "dangerous" in step.flags
        step_dry = dry_run or "dry-run" in step.flags

        if step.language == "bash":
            sandbox = "no-sandbox" not in step.flags
            sh = await self.executor.run_bash(
                step.content, sandbox=sandbox, dry_run=step_dry,
            )
            summary = self._bash_summary(sh)
            return StepResult(
                step=step, ok=(sh.dry_run or sh.returncode == 0),
                summary=summary, raw=sh,
            )

        if step.language == "write":
            fr = self.executor.write_file(
                step.target, step.content,
                dangerous=is_dangerous, dry_run=step_dry,
            )
            return StepResult(
                step=step, ok=fr.ok,
                summary=self._file_summary(fr), raw=fr,
            )

        if step.language == "delete":
            fr = self.executor.delete_file(
                step.target, dangerous=is_dangerous, dry_run=step_dry,
            )
            return StepResult(
                step=step, ok=fr.ok,
                summary=self._file_summary(fr), raw=fr,
            )

        if step.language == "diff":
            dr = self.executor.apply_diff(step.content, dry_run=step_dry)
            ok = not dr.failures
            summary = self._diff_summary(dr)
            return StepResult(step=step, ok=ok, summary=summary, raw=dr)

        if step.language == "mcp":
            # target = "<server>:<tool>"
            if ":" not in step.target:
                return StepResult(
                    step=step, ok=False,
                    summary=f"mcp fence target must be `server:tool`, got "
                            f"`{step.target}`",
                )
            server, tool = step.target.split(":", 1)
            import json as _json
            body = (step.content or "").strip()
            try:
                args = _json.loads(body) if body else {}
            except _json.JSONDecodeError as e:
                return StepResult(
                    step=step, ok=False,
                    summary=f"mcp args JSON parse error: {e}",
                )
            if not isinstance(args, dict):
                return StepResult(
                    step=step, ok=False,
                    summary=f"mcp args must be a JSON object, got "
                            f"{type(args).__name__}",
                )
            mr = await self.executor.mcp_call(
                server, tool, args,
                dangerous=is_dangerous, dry_run=step_dry,
            )
            return StepResult(
                step=step, ok=mr.ok,
                summary=self._mcp_summary(mr), raw=mr,
            )

        return StepResult(
            step=step, ok=False,
            summary=f"unknown language `{step.language}`",
        )

    # ── summaries ────────────────────────────────────────────────────

    def _bash_summary(self, sh: ShellResult) -> str:
        if sh.dry_run:
            return f"[dry-run] would run: `{sh.cmd[:200]}`"
        head = (f"`{sh.cmd[:200]}`\n"
                f"rc={sh.returncode}  elapsed={sh.elapsed_sec:.2f}s  "
                f"sandbox={sh.sandbox}")
        parts = [head]
        if sh.stdout:
            parts.append(f"\nstdout:\n```\n{sh.stdout[:2000]}\n```")
        if sh.stderr:
            parts.append(f"\nstderr:\n```\n{sh.stderr[:1000]}\n```")
        return "\n".join(parts)

    def _file_summary(self, fr: FileOpResult) -> str:
        if not fr.ok:
            return f"`{fr.op}` on `{fr.path}` FAILED — {fr.error}"
        verb = {"read": "read", "write": "wrote", "delete": "deleted"}[fr.op]
        prefix = "[dry-run] would " if fr.dry_run else ""
        return f"{prefix}{verb} `{fr.path}` ({fr.bytes_io} bytes)"

    def _mcp_summary(self, mr: MCPCallResult) -> str:
        head = f"`{mr.server}:{mr.tool}` "
        if mr.dry_run:
            return head + f"[dry-run] would send: {mr.result}"
        if not mr.ok:
            return head + f"FAILED — {mr.error}"
        out = mr.result or {}
        snippet = (str(out)[:600] + "…") if len(str(out)) > 600 else str(out)
        return (head + f"OK  elapsed={mr.elapsed_sec:.2f}s\n"
                + f"result: {snippet}")

    def _diff_summary(self, dr: DiffApplyResult) -> str:
        if dr.failures:
            lines = ["diff apply FAILED:"]
            for f in dr.failures:
                lines.append(f"  - {f['path']}: {f['error']}")
            return "\n".join(lines)
        prefix = "[dry-run] would " if dr.dry_run else ""
        if not dr.paths:
            return f"{prefix}apply diff (no paths extracted)"
        return f"{prefix}patch {len(dr.paths)} files: " + ", ".join(dr.paths)
