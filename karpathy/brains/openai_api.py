"""OpenAI provider adapter — pure OpenAI (api.openai.com).

DeepSeek / OpenRouter / other OpenAI-compatible vendors live in sibling
adapters. This file targets the official OpenAI Python SDK >=1.50 (2026)
and the `chat.completions` surface (still the most stable path for
tool_use as of 2026; `responses.create` remains beta-flavoured for tools).

Prompt caching on OpenAI is automatic (>=1024 tok stable prefix) — no
flags needed; the canonical builder already places the HEAD region first.
"""
from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import openai

from .canonical import CallRequest
from .types import (
    CallResult,
    EventKind,
    Message,
    ProviderError,
    StreamEvent,
    TextPart,
    ToolDef,
    ToolResultPart,
    ToolUsePart,
)


# ─── Serialization helpers ────────────────────────────────────────────


def _serialize_tools(tools: list[ToolDef]) -> list[dict[str, Any]]:
    """ToolDef -> OpenAI function-tool schema."""
    out: list[dict[str, Any]] = []
    for t in tools:
        fn: dict[str, Any] = {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters_schema,
        }
        if t.strict:
            fn["strict"] = True
        out.append({"type": "function", "function": fn})
    return out


def _serialize_messages(system: str, messages: list[Message]) -> list[dict[str, Any]]:
    """Canonical messages -> OpenAI chat.completions message list.

    OpenAI's role model:
      - system goes first as role="system"
      - assistant tool requests live in `tool_calls` (sibling to content)
      - tool results are role="tool" with `tool_call_id`
    """
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})

    for m in messages:
        # Tool results: each ToolResultPart becomes its own role="tool" msg.
        tool_results = [p for p in m.content if isinstance(p, ToolResultPart)]
        if tool_results:
            for tr in tool_results:
                out.append({
                    "role": "tool",
                    "tool_call_id": tr.tool_id,
                    "content": tr.content,
                })
            # OpenAI requires tool messages stand alone; skip mixing.
            other = [p for p in m.content if not isinstance(p, ToolResultPart)]
            if not other:
                continue
            content_parts = other
        else:
            content_parts = list(m.content)

        # Split into text + tool_uses
        texts = [p.text for p in content_parts if isinstance(p, TextPart)]
        tool_uses = [p for p in content_parts if isinstance(p, ToolUsePart)]

        msg: dict[str, Any] = {"role": m.role}
        if texts:
            msg["content"] = "\n".join(texts) if len(texts) > 1 else texts[0]
        else:
            msg["content"] = None

        if tool_uses:
            msg["tool_calls"] = [
                {
                    "id": tu.tool_id,
                    "type": "function",
                    "function": {
                        "name": tu.tool_name,
                        "arguments": json.dumps(tu.args, ensure_ascii=False),
                    },
                }
                for tu in tool_uses
            ]
        out.append(msg)

    return out


def _parse_tool_calls(tool_calls: list[Any] | None) -> list[ToolUsePart]:
    """OpenAI tool_calls -> canonical ToolUsePart list."""
    if not tool_calls:
        return []
    out: list[ToolUsePart] = []
    for tc in tool_calls:
        fn = getattr(tc, "function", None) or tc.get("function", {})
        name = getattr(fn, "name", None) or fn.get("name", "")
        raw_args = getattr(fn, "arguments", None) or fn.get("arguments", "{}")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            args = {"_raw": raw_args}
        tid = getattr(tc, "id", None) or tc.get("id", "")
        out.append(ToolUsePart(tool_id=tid, tool_name=name, args=args))
    return out


def _wrap_error(e: Exception, *, provider: str, model: str) -> ProviderError:
    """Normalize OpenAI SDK exceptions into ProviderError."""
    if isinstance(e, openai.RateLimitError):
        retry_after: float | None = None
        resp = getattr(e, "response", None)
        if resp is not None:
            ra = resp.headers.get("retry-after") if hasattr(resp, "headers") else None
            try:
                retry_after = float(ra) if ra else None
            except (TypeError, ValueError):
                retry_after = None
        return ProviderError(
            ProviderError.KIND_RATE_LIMIT, str(e),
            retry_after_sec=retry_after, provider=provider, model=model,
        )
    if isinstance(e, openai.AuthenticationError):
        return ProviderError(ProviderError.KIND_AUTH, str(e), provider=provider, model=model)
    if isinstance(e, openai.BadRequestError):
        return ProviderError(ProviderError.KIND_BAD_REQUEST, str(e), provider=provider, model=model)
    if isinstance(e, openai.APITimeoutError):
        return ProviderError(ProviderError.KIND_TIMEOUT, str(e), provider=provider, model=model)
    if isinstance(e, openai.APIStatusError):
        return ProviderError(ProviderError.KIND_SERVER, str(e), provider=provider, model=model)
    return ProviderError(ProviderError.KIND_UNKNOWN, str(e), provider=provider, model=model)


# ─── Adapter ──────────────────────────────────────────────────────────


class OpenAIAPIProvider:
    """Pure OpenAI provider (api.openai.com).

    Use sibling adapters for DeepSeek / OpenRouter even though they speak
    the OpenAI wire protocol — keeps capability flags and quirks honest.
    """

    family = "openai"
    supports_cache_control = True   # automatic, no flag needed
    supports_tool_use = True
    supports_streaming = True

    def __init__(
        self,
        model_id: str = "gpt-5.5",
        api_key: str | None = None,
        base_url: str | None = None,
    ):
        self.model_id = model_id
        self.provider_key = "openai"
        key = api_key or os.environ.get("OPENAI_API_KEY")
        if not key:
            raise ProviderError(
                ProviderError.KIND_AUTH,
                "OPENAI_API_KEY not set and no api_key passed",
                provider="openai", model=model_id,
            )
        client_kwargs: dict[str, Any] = {"api_key": key}
        if base_url:
            client_kwargs["base_url"] = base_url
        self._client = openai.AsyncOpenAI(**client_kwargs)

    # ─── Request assembly ─────────────────────────────────────────────

    def _build_kwargs(self, req: CallRequest, *, stream: bool) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.model_id,
            "messages": _serialize_messages(req.system, req.messages),
            "max_completion_tokens": req.max_tokens,
        }
        if req.temperature is not None:
            kwargs["temperature"] = req.temperature
        if req.top_p is not None:
            kwargs["top_p"] = req.top_p
        if req.tools:
            kwargs["tools"] = _serialize_tools(req.tools)
        if stream:
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}

        # Reasoning models (o-series, gpt-5.x): pass effort if requested.
        effort = req.extra.get("reasoning_effort")
        if effort:
            kwargs["reasoning"] = {"effort": effort}

        # Allow passthrough of extra fields the caller knows about.
        for k in ("response_format", "seed", "parallel_tool_calls", "tool_choice"):
            if k in req.extra:
                kwargs[k] = req.extra[k]
        return kwargs

    # ─── Non-streaming ────────────────────────────────────────────────

    async def acomplete(self, req: CallRequest) -> CallResult:
        """One-shot completion. Raises ProviderError on failure."""
        try:
            resp = await self._client.chat.completions.create(**self._build_kwargs(req, stream=False))
        except Exception as e:  # noqa: BLE001
            raise _wrap_error(e, provider=self.provider_key, model=self.model_id) from e

        choice = resp.choices[0]
        msg = choice.message
        text = msg.content or ""
        tool_uses = _parse_tool_calls(getattr(msg, "tool_calls", None))

        usage = getattr(resp, "usage", None)
        tokens_in = getattr(usage, "prompt_tokens", 0) if usage else 0
        tokens_out = getattr(usage, "completion_tokens", 0) if usage else 0
        cache_read = 0
        if usage is not None:
            details = getattr(usage, "prompt_tokens_details", None)
            if details is not None:
                cache_read = getattr(details, "cached_tokens", 0) or 0

        return CallResult(
            text=text,
            tool_uses=tool_uses,
            stop_reason=choice.finish_reason or "",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_read_tokens=cache_read,
            cache_write_tokens=0,  # OpenAI doesn't bill cache writes separately
            model=getattr(resp, "model", self.model_id),
            raw={"id": getattr(resp, "id", ""), "finish_reason": choice.finish_reason},
        )

    # ─── Streaming ────────────────────────────────────────────────────

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        """Stream chunks as RAW events; emit one ITEM at the end with the
        consolidated CallResult."""
        try:
            stream = await self._client.chat.completions.create(**self._build_kwargs(req, stream=True))
        except Exception as e:  # noqa: BLE001
            raise _wrap_error(e, provider=self.provider_key, model=self.model_id) from e

        text_buf: list[str] = []
        # Accumulator: tool_call index -> {"id": str, "name": str, "args": str}
        tc_acc: dict[int, dict[str, str]] = {}
        finish_reason = ""
        usage_obj: Any = None
        model_returned = self.model_id

        try:
            async for chunk in stream:
                model_returned = getattr(chunk, "model", model_returned)
                if getattr(chunk, "usage", None):
                    usage_obj = chunk.usage
                if not chunk.choices:
                    continue
                ch = chunk.choices[0]
                delta = ch.delta
                if ch.finish_reason:
                    finish_reason = ch.finish_reason
                # Text delta
                if delta and getattr(delta, "content", None):
                    text_buf.append(delta.content)
                    yield StreamEvent(EventKind.RAW, {"delta": delta.content})
                # Tool-call delta
                for tc in (getattr(delta, "tool_calls", None) or []):
                    idx = getattr(tc, "index", 0) or 0
                    slot = tc_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["args"] += fn.arguments
        except Exception as e:  # noqa: BLE001
            raise _wrap_error(e, provider=self.provider_key, model=self.model_id) from e

        # Finalize tool_calls
        tool_uses: list[ToolUsePart] = []
        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            try:
                args = json.loads(slot["args"]) if slot["args"] else {}
            except json.JSONDecodeError:
                args = {"_raw": slot["args"]}
            tool_uses.append(ToolUsePart(
                tool_id=slot["id"] or f"call_{idx}",
                tool_name=slot["name"],
                args=args,
            ))

        tokens_in = getattr(usage_obj, "prompt_tokens", 0) if usage_obj else 0
        tokens_out = getattr(usage_obj, "completion_tokens", 0) if usage_obj else 0
        cache_read = 0
        if usage_obj is not None:
            details = getattr(usage_obj, "prompt_tokens_details", None)
            if details is not None:
                cache_read = getattr(details, "cached_tokens", 0) or 0

        result = CallResult(
            text="".join(text_buf),
            tool_uses=tool_uses,
            stop_reason=finish_reason,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_read_tokens=cache_read,
            cache_write_tokens=0,
            model=model_returned,
            raw={"finish_reason": finish_reason},
        )
        yield StreamEvent(EventKind.ITEM, {"result": result})
