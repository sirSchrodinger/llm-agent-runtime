"""Shared subprocess helper for CLI-based provider adapters.

Used by `claude_sub.py`, `codex_cli.py`, `gemini_cli.py`. Keeps the asyncio
subprocess plumbing in one place so the adapters can focus on per-CLI
command construction and output parsing.
"""
from __future__ import annotations

import asyncio
from typing import Sequence

from .types import Message, TextPart


async def run_subprocess(
    cmd: Sequence[str],
    stdin: str | None = None,
    timeout: float = 120.0,
) -> tuple[str, str, int]:
    """Run a CLI command asynchronously.

    Args:
        cmd: argv list (already split; no shell).
        stdin: optional text to pipe into the child's stdin.
        timeout: seconds before the call is treated as TimeoutError.

    Returns:
        (stdout, stderr, returncode) — both stdout/stderr decoded as utf-8
        with 'replace' so a single bad byte doesn't crash the caller.

    Raises:
        asyncio.TimeoutError: when the child outlives `timeout`. The child
            is killed and reaped before re-raising.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(input=stdin.encode("utf-8") if stdin else None),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    return stdout, stderr, proc.returncode if proc.returncode is not None else -1


def flatten_messages_to_prompt(messages: list[Message]) -> str:
    """Flatten a canonical message list into a single CLI-friendly prompt.

    The CLI adapters don't get a multi-turn API — they take one prompt
    string. We render the history as `role: text` blocks and concatenate.
    Tool blocks are unsupported (adapters reject up-front), so we only
    surface text content.
    """
    chunks: list[str] = []
    for m in messages:
        text_parts = [p.text for p in m.content if isinstance(p, TextPart)]
        if not text_parts:
            continue
        body = "\n".join(text_parts).strip()
        if not body:
            continue
        chunks.append(f"{m.role}: {body}")
    return "\n\n".join(chunks)


def estimate_tokens(text: str) -> int:
    """Cheap len(text)//4 token estimate.

    CLI adapters get no real usage numbers, so callers should treat
    these as low-accuracy and tag telemetry accordingly.
    """
    return max(0, len(text) // 4)
