"""OpenAI Codex CLI subprocess provider — ChatGPT Plus/Pro subscription.

Wraps `codex exec` so the user's existing ChatGPT subscription provides
zero-marginal-cost completions. The CLI emits plain text (no JSON output
flag is universally available across versions), so we treat the entire
stdout as the response body.

Note: OpenAI is expected to eventually split CLI billing from the
ChatGPT subscription similar to Anthropic, but the exact date is not
public — no DEPRECATED tag is added here. Telemetry will surface the
moment $0 stops being accurate.

Capabilities: tool_use, cache_control, streaming all unsupported.
"""
from __future__ import annotations

import asyncio
import re
from typing import AsyncIterator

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


_RE_RATE = re.compile(r"rate[\s_-]*limit|quota|\b429\b|too many requests", re.IGNORECASE)
_RE_AUTH = re.compile(r"\bauth\w*|\b401\b|unauthori[sz]ed|not logged in", re.IGNORECASE)


def _classify_stderr(stderr: str, model_id: str) -> ProviderError:
    msg = stderr.strip() or "codex CLI failed"
    if _RE_RATE.search(stderr):
        return ProviderError(
            ProviderError.KIND_RATE_LIMIT, msg,
            provider="openai-cli", model=model_id,
        )
    if _RE_AUTH.search(stderr):
        return ProviderError(
            ProviderError.KIND_AUTH, msg,
            provider="openai-cli", model=model_id,
        )
    return ProviderError(
        ProviderError.KIND_UNKNOWN, msg,
        provider="openai-cli", model=model_id,
    )


def _compose_prompt(system: str, messages_prompt: str) -> str:
    """Codex `exec` takes one positional prompt. Prepend system as a
    `[system] ...` block so the model sees instructions before history."""
    parts: list[str] = []
    if system.strip():
        parts.append(f"[system]\n{system.strip()}")
    if messages_prompt:
        parts.append(messages_prompt)
    return "\n\n".join(parts)


class CodexCLIProvider(Provider):
    """`codex exec` subprocess adapter (ChatGPT subscription)."""

    provider_key: str = "openai-cli"
    family: str = "openai"
    supports_cache_control: bool = False
    supports_tool_use: bool = False
    supports_streaming: bool = False

    def __init__(
        self,
        model_id: str = "gpt-5.5",
        cli_path: str = "codex",
        timeout: float = 180.0,
    ) -> None:
        self.model_id = model_id
        self._cli_path = cli_path
        self._timeout = timeout

    async def acomplete(self, req: CallRequest) -> CallResult:
        if req.tools:
            raise ProviderError(
                ProviderError.KIND_BAD_REQUEST,
                "CLI adapter doesn't support tool_use; use API adapter",
                provider=self.provider_key, model=self.model_id,
            )

        messages_prompt = flatten_messages_to_prompt(req.messages)
        prompt = _compose_prompt(req.system, messages_prompt)
        cmd = [self._cli_path, "exec", "--skip-git-repo-check", "--model", self.model_id, prompt]

        try:
            stdout, stderr, rc = await run_subprocess(
                cmd, stdin=None, timeout=self._timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderError(
                ProviderError.KIND_TIMEOUT,
                f"codex CLI exceeded {self._timeout}s",
                provider=self.provider_key, model=self.model_id,
            ) from exc

        if rc != 0:
            raise _classify_stderr(stderr, self.model_id)

        text = stdout.strip()
        if not text:
            raise ProviderError(
                ProviderError.KIND_UNKNOWN, "empty response",
                provider=self.provider_key, model=self.model_id,
            )

        return CallResult(
            text=text,
            stop_reason="end_turn",
            tokens_in=estimate_tokens(prompt),
            tokens_out=estimate_tokens(text),
            model=self.model_id,
            raw={"raw_stdout": stdout, "raw_stderr": stderr},
        )

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        result = await self.acomplete(req)
        yield StreamEvent(EventKind.ITEM, {"phase": "final", "result": result})
