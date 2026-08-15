# DEPRECATED 2026-06-15 — Anthropic billing split.
"""Anthropic Claude CLI subprocess provider — Pro subscription path.

Until 2026-06-15, `claude -p` runs against the user's Pro subscription
quota at $0 marginal cost. After the billing split, the CLI continues to
work but draws from a separate (limited) pool — this adapter remains the
zero-marginal-cost fallback when the API path is rate-limited or out of
budget.

Capabilities:
  - supports_tool_use = False (CLI does not expose the tool API).
  - supports_cache_control = False (no cache hooks via CLI).
  - supports_streaming = False (CLI batches output; `astream` synthesises
    a single ITEM event from `acomplete`).
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncIterator

from ._cli_util import (
    estimate_tokens,
    flatten_messages_to_prompt,
    run_subprocess,
)
from .provider import Provider
from .types import (
    CallRequest,
    CallResult,
    EventKind,
    ProviderError,
    StreamEvent,
)


_MODEL_FLAG_MAP = {
    "fresh_opus": "opus",
    "opus": "opus",
    "sonnet": "sonnet",
    "haiku": "haiku",
}


_RE_RATE = re.compile(r"rate[\s_-]*limit|quota|\b429\b", re.IGNORECASE)
_RE_AUTH = re.compile(r"\bauth\w*|\b401\b|unauthori[sz]ed|login", re.IGNORECASE)


def _classify_stderr(stderr: str, model_id: str) -> ProviderError:
    """Map stderr text to a ProviderError kind."""
    msg = stderr.strip() or "claude CLI failed"
    if _RE_RATE.search(stderr):
        return ProviderError(
            ProviderError.KIND_RATE_LIMIT, msg,
            provider="anthropic-sub", model=model_id,
        )
    if _RE_AUTH.search(stderr):
        return ProviderError(
            ProviderError.KIND_AUTH, msg,
            provider="anthropic-sub", model=model_id,
        )
    return ProviderError(
        ProviderError.KIND_UNKNOWN, msg,
        provider="anthropic-sub", model=model_id,
    )


def _parse_output(stdout: str) -> tuple[str, dict[str, Any]]:
    """Parse `--output-format json` payload; fall back to plain text."""
    stripped = stdout.strip()
    if not stripped:
        return "", {}
    try:
        data = json.loads(stripped)
    except (ValueError, json.JSONDecodeError):
        return stripped, {"raw_stdout": stripped}
    # Claude CLI JSON shape (as of 2026-Q1): {"result": "...", "usage": {...}}
    text = ""
    for key in ("result", "text", "content", "response"):
        v = data.get(key)
        if isinstance(v, str) and v:
            text = v
            break
    if not text and isinstance(data.get("messages"), list):
        bits: list[str] = []
        for m in data["messages"]:
            c = m.get("content") if isinstance(m, dict) else None
            if isinstance(c, str):
                bits.append(c)
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and isinstance(b.get("text"), str):
                        bits.append(b["text"])
        text = "\n".join(bits).strip()
    if not text:
        text = stripped
    return text, data


class ClaudeSubProvider(Provider):
    """`claude -p` subprocess adapter (Pro subscription)."""

    provider_key: str = "anthropic-sub"
    family: str = "anthropic"
    supports_cache_control: bool = False
    supports_tool_use: bool = False
    supports_streaming: bool = False

    def __init__(
        self,
        model_id: str = "fresh_opus",
        cli_path: str = "claude",
        timeout: float = 180.0,
    ) -> None:
        self.model_id = model_id
        self._cli_path = cli_path
        self._timeout = timeout
        self._model_flag = _MODEL_FLAG_MAP.get(model_id, model_id)

    async def acomplete(self, req: CallRequest) -> CallResult:
        if req.tools:
            raise ProviderError(
                ProviderError.KIND_BAD_REQUEST,
                "CLI adapter doesn't support tool_use; use API adapter",
                provider=self.provider_key, model=self.model_id,
            )

        prompt = flatten_messages_to_prompt(req.messages)
        cmd = [
            self._cli_path, "-p",
            "--model", self._model_flag,
            "--output-format", "json",
            "--max-turns", "1",
        ]
        if req.system:
            cmd += ["--system-prompt", req.system]

        # Up to 2 attempts: the claude CLI occasionally returns a transient
        # non-zero (empty stderr -> KIND_UNKNOWN) or an empty body under heavy
        # concurrent tick load. Retry once so HIGH_STAKE Opus calls survive a
        # blip instead of silently falling back to a weaker model. NEVER retry
        # rate-limit/auth (rate worsens; auth won't self-recover).
        for _attempt in range(2):
            try:
                stdout, stderr, rc = await run_subprocess(
                    cmd, stdin=prompt, timeout=self._timeout,
                )
            except asyncio.TimeoutError as exc:
                raise ProviderError(
                    ProviderError.KIND_TIMEOUT,
                    f"claude CLI exceeded {self._timeout}s",
                    provider=self.provider_key, model=self.model_id,
                ) from exc

            if rc != 0:
                err = _classify_stderr(stderr, self.model_id)
                if err.kind == ProviderError.KIND_UNKNOWN and _attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise err

            text, raw = _parse_output(stdout)
            if not text:
                if _attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise ProviderError(
                    ProviderError.KIND_UNKNOWN, "empty response",
                    provider=self.provider_key, model=self.model_id,
                )

            usage = raw.get("usage") if isinstance(raw, dict) else None
            if isinstance(usage, dict):
                tokens_in = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                tokens_out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            else:
                tokens_in = estimate_tokens(req.system + prompt)
                tokens_out = estimate_tokens(text)

            return CallResult(
                text=text,
                stop_reason="end_turn",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=self.model_id,
                raw=raw if isinstance(raw, dict) else {"raw_stdout": stdout},
            )

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        """Synthesize a single ITEM event from the batch response."""
        result = await self.acomplete(req)
        yield StreamEvent(EventKind.ITEM, {"phase": "final", "result": result})
