"""OpenRouter provider adapter — OpenAI-shape gateway to many backends.

Thin httpx wrapper around OpenRouter's `/chat/completions`. Helpers are
intentionally duplicated (not shared with deepseek.py) so each adapter
keeps its own defaults, attribution headers, and cache semantics.

Cache: model-specific via OpenRouter; we expose `supports_cache_control =
False` and route cache-sensitive Anthropic traffic via ClaudeAPIProvider.
Attribution: HTTP-Referer + X-Title required for higher rate limits.
"""
from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

from .provider import Provider
from .types import (
    CallRequest, CallResult, EventKind, Message, ProviderError,
    StreamEvent, TextPart, ToolDef, ToolResultPart, ToolUsePart,
)

_BASE_URL = "https://openrouter.ai/api/v1"
_DEFAULT_TIMEOUT = 120.0
_REFERER = "https://karpathy.local"
_TITLE = "karpathy"


# ─── Conversion helpers (private, inline) ─────────────────────────────


def _messages_to_openai(system: str, messages: list[Message]) -> list[dict[str, Any]]:
    """Canonical messages → OpenAI chat-completions array."""
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for m in messages:
        if m.role == "system":
            continue
        if m.role == "tool":
            for p in m.content:
                if isinstance(p, ToolResultPart):
                    out.append({"role": "tool", "tool_call_id": p.tool_id, "content": p.content})
            continue
        text_buf: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for p in m.content:
            if isinstance(p, TextPart):
                text_buf.append(p.text)
            elif isinstance(p, ToolUsePart):
                tool_calls.append({
                    "id": p.tool_id,
                    "type": "function",
                    "function": {"name": p.tool_name, "arguments": json.dumps(p.args)},
                })
            elif isinstance(p, ToolResultPart):
                out.append({"role": "tool", "tool_call_id": p.tool_id, "content": p.content})
        msg: dict[str, Any] = {"role": m.role, "content": "".join(text_buf) or None}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        if msg["content"] is None and not tool_calls:
            continue
        out.append(msg)
    return out


def _tools_to_openai(tools: list[ToolDef]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {
        "name": t.name, "description": t.description,
        "parameters": t.parameters_schema,
    }} for t in tools]


def _build_body(req: CallRequest, model_id: str, *, stream: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model_id,
        "messages": _messages_to_openai(req.system, req.messages),
        "max_tokens": req.max_tokens,
        "stream": stream,
    }
    if req.tools:
        body["tools"] = _tools_to_openai(req.tools)
    if req.temperature is not None:
        body["temperature"] = req.temperature
    if req.top_p is not None:
        body["top_p"] = req.top_p
    if (stop := req.extra.get("stop_sequences")):
        body["stop"] = list(stop)
    # OpenRouter-specific knobs: backend pinning, message transforms
    if "provider" in req.extra:
        body["provider"] = req.extra["provider"]
    if "transforms" in req.extra:
        body["transforms"] = req.extra["transforms"]
    return body


def _parse_tool_calls(raw_calls: list[dict[str, Any]]) -> list[ToolUsePart]:
    out: list[ToolUsePart] = []
    for tc in raw_calls or []:
        fn = tc.get("function") or {}
        args_raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(args_raw) if isinstance(args_raw, str) else dict(args_raw)
        except json.JSONDecodeError:
            args = {"_raw": args_raw}
        out.append(ToolUsePart(tool_id=tc.get("id", ""), tool_name=fn.get("name", ""), args=args))
    return out


def _cache_tokens(usage: dict[str, Any]) -> tuple[int, int]:
    """Pull cache hit/miss tokens; OpenRouter passes through upstream shape."""
    cache_read = int(
        usage.get("prompt_cache_hit_tokens")
        or usage.get("cache_read_input_tokens") or 0
    )
    cache_write = int(
        usage.get("prompt_cache_miss_tokens")
        or usage.get("cache_creation_input_tokens") or 0
    )
    return cache_read, cache_write


def _extract_result(data: dict[str, Any], model_id: str) -> CallResult:
    choices = data.get("choices") or []
    choice0 = choices[0] if choices else {}
    msg = choice0.get("message") or {}
    usage = data.get("usage") or {}
    cache_read, cache_write = _cache_tokens(usage)
    return CallResult(
        text=msg.get("content") or "",
        tool_uses=_parse_tool_calls(msg.get("tool_calls") or []),
        stop_reason=choice0.get("finish_reason", "") or "",
        tokens_in=int(usage.get("prompt_tokens", 0) or 0),
        tokens_out=int(usage.get("completion_tokens", 0) or 0),
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        model=data.get("model", model_id) or model_id,
        raw=data,
    )


_STATUS_KIND = {
    401: ProviderError.KIND_AUTH, 403: ProviderError.KIND_AUTH,
    400: ProviderError.KIND_BAD_REQUEST,
}


def _wrap_http_error(exc: Exception, model_id: str) -> ProviderError:
    pkw = {"provider": "openrouter", "model": model_id}
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError(ProviderError.KIND_TIMEOUT, str(exc), **pkw)
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        s = resp.status_code
        try:
            msg = (resp.json().get("error") or {}).get("message") or resp.text
        except Exception:
            msg = resp.text or str(exc)
        if s == 429:
            ra = resp.headers.get("retry-after")
            try:
                retry_after = float(ra) if ra else None
            except (TypeError, ValueError):
                retry_after = None
            return ProviderError(ProviderError.KIND_RATE_LIMIT, msg,
                                 retry_after_sec=retry_after, **pkw)
        if s in _STATUS_KIND:
            return ProviderError(_STATUS_KIND[s], msg, **pkw)
        if 500 <= s < 600:
            return ProviderError(ProviderError.KIND_SERVER, msg, **pkw)
        return ProviderError(ProviderError.KIND_UNKNOWN, msg, **pkw)
    return ProviderError(ProviderError.KIND_UNKNOWN, str(exc), **pkw)


def _consume_sse_delta(
    chunk: dict[str, Any],
    text_buf: list[str],
    tool_acc: dict[int, dict[str, Any]],
) -> tuple[str | None, str]:
    """Process one SSE chunk; returns (text_delta, finish_reason or '')."""
    delta_out = None
    finish = ""
    for ch in chunk.get("choices") or []:
        delta = ch.get("delta") or {}
        if ch.get("finish_reason"):
            finish = ch["finish_reason"]
        if (dtext := delta.get("content")):
            text_buf.append(dtext)
            delta_out = dtext
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            slot = tool_acc.setdefault(idx, {"id": "", "name": "", "args_buf": []})
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] = fn["name"]
            if fn.get("arguments"):
                slot["args_buf"].append(fn["arguments"])
    return delta_out, finish


def _finalize_tool_uses(tool_acc: dict[int, dict[str, Any]]) -> list[ToolUsePart]:
    out: list[ToolUsePart] = []
    for slot in tool_acc.values():
        args_raw = "".join(slot["args_buf"]) or "{}"
        try:
            args = json.loads(args_raw)
        except json.JSONDecodeError:
            args = {"_raw": args_raw}
        out.append(ToolUsePart(tool_id=slot["id"], tool_name=slot["name"], args=args))
    return out


# ─── Provider implementation ──────────────────────────────────────────


class OpenRouterProvider(Provider):
    """OpenRouter adapter — gateway to many models via one OpenAI-shape API.

    Identity: provider_key='openrouter', family='openrouter'.
    Default model: qwen/qwen3-max. Other examples: openai/gpt-5,
    mistralai/mistral-large. For Anthropic models prefer ClaudeAPIProvider
    so native cache_control works.
    """

    provider_key: str = "openrouter"
    family: str = "openrouter"
    supports_cache_control: bool = False  # model-specific; disabled by default
    supports_tool_use: bool = True
    supports_streaming: bool = True

    def __init__(
        self,
        model_id: str = "qwen/qwen3-max",
        api_key: str | None = None,
        base_url: str = _BASE_URL,
        timeout: float = _DEFAULT_TIMEOUT,
        referer: str = _REFERER,
        title: str = _TITLE,
    ) -> None:
        key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ProviderError(
                ProviderError.KIND_AUTH,
                "OPENROUTER_API_KEY not set and no api_key passed.",
                provider="openrouter", model=model_id,
            )
        self.model_id = model_id
        self._api_key = key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._referer = referer
        self._title = title
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        """Lazy-create the shared AsyncClient on first use."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "HTTP-Referer": self._referer,
                    "X-Title": self._title,
                },
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "OpenRouterProvider":
        self._get_client()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()

    async def acomplete(self, req: CallRequest) -> CallResult:
        """Non-streaming completion. Adapter does NOT retry — router decides."""
        body = _build_body(req, self.model_id, stream=False)
        try:
            resp = await self._get_client().post("/chat/completions", json=body)
            resp.raise_for_status()
            data = resp.json()
        except ProviderError:
            raise
        except Exception as exc:
            raise _wrap_http_error(exc, self.model_id) from exc
        return _extract_result(data, self.model_id)

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        """SSE streaming. RAW deltas + final ITEM with assembled CallResult."""
        body = _build_body(req, self.model_id, stream=True)
        text_buf: list[str] = []
        tool_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish_reason = ""
        model_seen = self.model_id

        try:
            async with self._get_client().stream(
                "POST", "/chat/completions", json=body,
                headers={"Accept": "text/event-stream"},
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()
                async for line in resp.aiter_lines():
                    # OpenRouter sends ": OPENROUTER PROCESSING" heartbeats; skip
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    model_seen = chunk.get("model", model_seen)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    dtext, finish = _consume_sse_delta(chunk, text_buf, tool_acc)
                    if dtext:
                        yield StreamEvent(EventKind.RAW, {"delta": dtext})
                    if finish:
                        finish_reason = finish
        except ProviderError:
            raise
        except Exception as exc:
            raise _wrap_http_error(exc, self.model_id) from exc

        cache_read, cache_write = _cache_tokens(usage)
        result = CallResult(
            text="".join(text_buf),
            tool_uses=_finalize_tool_uses(tool_acc),
            stop_reason=finish_reason,
            tokens_in=int(usage.get("prompt_tokens", 0) or 0),
            tokens_out=int(usage.get("completion_tokens", 0) or 0),
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            model=model_seen,
            raw={"usage": usage, "finish_reason": finish_reason},
        )
        yield StreamEvent(EventKind.ITEM, {"phase": "final", "result": result})
