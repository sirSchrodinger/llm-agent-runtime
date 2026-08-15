"""Google Gemini CLI subprocess provider — OAuth free tier.

Wraps the official `gemini` CLI in subprocess mode. The free tier
(60 RPM / 1000 RPD as of 2026) covers most ideation/critic work at
$0 marginal cost. No DEPRECATED tag — free remains free; we only
need to swing back when the quota model changes.

The CLI emits plain text on stdout; we keep the body verbatim and
estimate tokens via len/4. Tool use, cache_control, and native
streaming are not exposed through the CLI.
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


_RE_RATE = re.compile(
    r"rate[\s_-]*limit|quota|\b429\b|RESOURCE_EXHAUSTED", re.IGNORECASE,
)
_RE_AUTH = re.compile(
    r"\bauth\w*|\b401\b|unauthori[sz]ed|PERMISSION_DENIED|login", re.IGNORECASE,
)


def _classify_stderr(stderr: str, model_id: str) -> ProviderError:
    msg = stderr.strip() or "gemini CLI failed"
    if _RE_RATE.search(stderr):
        return ProviderError(
            ProviderError.KIND_RATE_LIMIT, msg,
            provider="google-cli", model=model_id,
        )
    if _RE_AUTH.search(stderr):
        return ProviderError(
            ProviderError.KIND_AUTH, msg,
            provider="google-cli", model=model_id,
        )
    return ProviderError(
        ProviderError.KIND_UNKNOWN, msg,
        provider="google-cli", model=model_id,
    )


def _compose_prompt(system: str, messages_prompt: str) -> str:
    """`gemini -p` takes one prompt argument; prepend system block."""
    parts: list[str] = []
    if system.strip():
        parts.append(f"[system]\n{system.strip()}")
    if messages_prompt:
        parts.append(messages_prompt)
    return "\n\n".join(parts)


class GeminiCLIProvider(Provider):
    """`gemini -p` subprocess adapter (Google OAuth free tier)."""

    provider_key: str = "google-cli"
    family: str = "google"
    supports_cache_control: bool = False
    supports_tool_use: bool = False
    supports_streaming: bool = False

    def __init__(
        self,
        model_id: str = "gemini-2.5-pro",
        cli_path: str = "gemini",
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
        cmd = [
            self._cli_path,
            "-p", prompt,
            "--model", self.model_id,
        ]

        try:
            stdout, stderr, rc = await run_subprocess(
                cmd, stdin=None, timeout=self._timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderError(
                ProviderError.KIND_TIMEOUT,
                f"gemini CLI exceeded {self._timeout}s",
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
