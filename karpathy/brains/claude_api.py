"""Anthropic Claude API provider adapter.

Native SDK wrapper around `anthropic.AsyncAnthropic` (>=0.42, Dec 2025+).
Translates the provider-neutral `CallRequest` into Anthropic's native
message/tool/cache_control format, and folds the response back into a
`CallResult`. Supports prompt caching (≤4 breakpoints), tool use,
streaming, and extended thinking.

Cache budget layout (max 4 ephemeral breakpoints):
  1. system   — when tools present or req.cache_boundary_after_system
  2. tools    — last tool gets cache_control if cache_boundary_after_tools
  3. messages — last user message (if req.extra["cache_messages"]) — 2 slots
"""
from __future__ import annotations

import os
from typing import Any, AsyncIterator

import anthropic

from .provider import Provider
from .types import (
    CallRequest,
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


# ─── Conversion helpers ───────────────────────────────────────────────


def _content_part_to_native(part: TextPart | ToolUsePart | ToolResultPart) -> dict[str, Any]:
    """Convert a canonical ContentPart into Anthropic's native block dict."""
    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}
    if isinstance(part, ToolUsePart):
        return {
            "type": "tool_use",
            "id": part.tool_id,
            "name": part.tool_name,
            "input": part.args,
        }
    if isinstance(part, ToolResultPart):
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": part.tool_id,
            "content": part.content,
        }
        if part.is_error:
            block["is_error"] = True
        return block
    raise ProviderError(
        ProviderError.KIND_BAD_REQUEST,
        f"Unknown ContentPart kind: {type(part).__name__}",
        provider="anthropic",
    )


def _messages_to_native(messages: list[Message]) -> list[dict[str, Any]]:
    """Convert canonical Message list to Anthropic message dicts.

    Anthropic accepts only roles 'user' and 'assistant' in messages;
    'tool' role gets folded into a user message with tool_result blocks
    (Anthropic convention). System messages are passed out-of-band.
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "system":
            continue  # passed via `system` parameter, not in messages
        role = "user" if m.role in ("user", "tool") else "assistant"
        out.append(
            {
                "role": role,
                "content": [_content_part_to_native(p) for p in m.content],
            }
        )
    return out


def _build_system_param(
    req: CallRequest,
) -> str | list[dict[str, Any]]:
    """Return the `system` parameter — plain str unless caching needed."""
    use_cache = bool(
        req.cache_boundary_after_system or req.tools
    )
    if not use_cache or not req.system:
        return req.system
    return [
        {
            "type": "text",
            "text": req.system,
            "cache_control": {"type": "ephemeral"},
        }
    ]


def _build_tools_param(req: CallRequest) -> list[dict[str, Any]]:
    """Serialize ToolDef list to Anthropic tool spec; last gets cache_control."""
    if not req.tools:
        return []
    tools: list[dict[str, Any]] = []
    for t in req.tools:
        tools.append(
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters_schema,
            }
        )
    if req.cache_boundary_after_tools and tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def _apply_message_cache(
    native_messages: list[dict[str, Any]], req: CallRequest
) -> None:
    """Mark the last user message for caching when req.extra['cache_messages']."""
    if not req.extra.get("cache_messages"):
        return
    for msg in reversed(native_messages):
        if msg["role"] != "user":
            continue
        content = msg["content"]
        if isinstance(content, list) and content:
            last = content[-1]
            if isinstance(last, dict):
                last["cache_control"] = {"type": "ephemeral"}
        break


def _build_kwargs(req: CallRequest, model_id: str) -> dict[str, Any]:
    """Assemble kwargs for messages.create / messages.stream."""
    native_messages = _messages_to_native(req.messages)
    _apply_message_cache(native_messages, req)

    kwargs: dict[str, Any] = {
        "model": model_id,
        "max_tokens": req.max_tokens,
        "messages": native_messages,
    }
    sys_param = _build_system_param(req)
    if sys_param:
        kwargs["system"] = sys_param
    tools = _build_tools_param(req)
    if tools:
        kwargs["tools"] = tools
    if req.temperature is not None:
        kwargs["temperature"] = req.temperature
    if req.top_p is not None:
        kwargs["top_p"] = req.top_p

    thinking_budget = req.extra.get("thinking_budget")
    if thinking_budget:
        kwargs["thinking"] = {
            "type": "enabled",
            "budget_tokens": int(thinking_budget),
        }
    stop_sequences = req.extra.get("stop_sequences")
    if stop_sequences:
        kwargs["stop_sequences"] = list(stop_sequences)
    return kwargs


def _extract_result(response: Any, model_id: str) -> CallResult:
    """Convert Anthropic Message response → CallResult."""
    text_parts: list[str] = []
    tool_uses: list[ToolUsePart] = []
    for block in getattr(response, "content", []) or []:
        btype = getattr(block, "type", None)
        if btype == "text":
            text_parts.append(getattr(block, "text", ""))
        elif btype == "tool_use":
            tool_uses.append(
                ToolUsePart(
                    tool_id=getattr(block, "id", ""),
                    tool_name=getattr(block, "name", ""),
                    args=dict(getattr(block, "input", {}) or {}),
                )
            )
        # thinking blocks are intentionally not surfaced in .text
    usage = getattr(response, "usage", None)
    tokens_in = getattr(usage, "input_tokens", 0) or 0
    tokens_out = getattr(usage, "output_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0

    raw: dict[str, Any]
    try:
        raw = response.model_dump()  # pydantic v2 on modern SDK
    except Exception:
        raw = {"id": getattr(response, "id", "")}

    return CallResult(
        text="".join(text_parts),
        tool_uses=tool_uses,
        stop_reason=getattr(response, "stop_reason", "") or "",
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        model=getattr(response, "model", model_id) or model_id,
        raw=raw,
    )


def _wrap_error(exc: Exception, model_id: str) -> ProviderError:
    """Map an Anthropic SDK exception to a ProviderError."""
    if isinstance(exc, anthropic.RateLimitError):
        retry_after = None
        resp = getattr(exc, "response", None)
        if resp is not None:
            ra = resp.headers.get("retry-after") if hasattr(resp, "headers") else None
            try:
                retry_after = float(ra) if ra is not None else None
            except (TypeError, ValueError):
                retry_after = None
        return ProviderError(
            ProviderError.KIND_RATE_LIMIT,
            str(exc),
            retry_after_sec=retry_after,
            provider="anthropic",
            model=model_id,
        )
    if isinstance(exc, anthropic.AuthenticationError):
        return ProviderError(
            ProviderError.KIND_AUTH, str(exc),
            provider="anthropic", model=model_id,
        )
    if isinstance(exc, anthropic.BadRequestError):
        return ProviderError(
            ProviderError.KIND_BAD_REQUEST, str(exc),
            provider="anthropic", model=model_id,
        )
    if isinstance(exc, anthropic.APITimeoutError):
        return ProviderError(
            ProviderError.KIND_TIMEOUT, str(exc),
            provider="anthropic", model=model_id,
        )
    if isinstance(exc, anthropic.APIStatusError):
        return ProviderError(
            ProviderError.KIND_SERVER, str(exc),
            provider="anthropic", model=model_id,
        )
    return ProviderError(
        ProviderError.KIND_UNKNOWN, str(exc),
        provider="anthropic", model=model_id,
    )


# ─── Provider implementation ──────────────────────────────────────────


class ClaudeAPIProvider(Provider):
    """Anthropic Claude API adapter — native SDK, no CLI subprocess.

    Identity: provider_key='anthropic', family='anthropic'.
    Capabilities: cache_control, tool_use, streaming all supported.
    """

    provider_key: str = "anthropic"
    family: str = "anthropic"
    supports_cache_control: bool = True
    supports_tool_use: bool = True
    supports_streaming: bool = True

    def __init__(
        self,
        model_id: str = "claude-opus-4-8",
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise ProviderError(
                ProviderError.KIND_AUTH,
                "ANTHROPIC_API_KEY not set and no api_key passed.",
                provider="anthropic",
                model=model_id,
            )
        self.model_id = model_id
        client_kwargs: dict[str, Any] = {"api_key": key}
        if base_url:
            client_kwargs["base_url"] = base_url
        self._client = anthropic.AsyncAnthropic(**client_kwargs)

    async def acomplete(self, req: CallRequest) -> CallResult:
        """Non-streaming completion."""
        kwargs = _build_kwargs(req, self.model_id)
        try:
            response = await self._client.messages.create(**kwargs)
        except ProviderError:
            raise
        except Exception as exc:
            raise _wrap_error(exc, self.model_id) from exc
        return _extract_result(response, self.model_id)

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        """Streaming completion. Yields RAW deltas, ITEM on tool boundaries,
        and a final ITEM whose payload['result'] is the assembled CallResult."""
        kwargs = _build_kwargs(req, self.model_id)
        try:
            async with self._client.messages.stream(**kwargs) as stream:
                async for event in stream:
                    etype = getattr(event, "type", "")
                    if etype == "content_block_delta":
                        delta = getattr(event, "delta", None)
                        text = getattr(delta, "text", None) if delta else None
                        if text:
                            yield StreamEvent(
                                EventKind.RAW, {"delta": text}
                            )
                    elif etype == "content_block_start":
                        block = getattr(event, "content_block", None)
                        if block is not None and getattr(block, "type", "") == "tool_use":
                            yield StreamEvent(
                                EventKind.ITEM,
                                {
                                    "phase": "tool_use_start",
                                    "tool_id": getattr(block, "id", ""),
                                    "tool_name": getattr(block, "name", ""),
                                },
                            )
                    elif etype == "content_block_stop":
                        index = getattr(event, "index", None)
                        yield StreamEvent(
                            EventKind.ITEM,
                            {"phase": "block_stop", "index": index},
                        )
                final = await stream.get_final_message()
        except ProviderError:
            raise
        except Exception as exc:
            raise _wrap_error(exc, self.model_id) from exc

        result = _extract_result(final, self.model_id)
        yield StreamEvent(EventKind.ITEM, {"phase": "final", "result": result})
