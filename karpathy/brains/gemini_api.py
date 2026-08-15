"""Google Gemini SDK adapter.

Uses the modern `google-genai>=0.5` (Mar 2026+) SDK — NOT the legacy
`google-generativeai` package. Entry point is `genai.Client(api_key=…)`
with async surface at `client.aio.models.*`.

Gemini quirks handled here:
  * Roles: "assistant" → "model"; tool results go in a user-role turn
    as `function_response` parts.
  * System: top-level `config.system_instruction` (NOT a message role).
  * Tools: `function_declarations` list inside a single `tools` entry.
  * Schema: Gemini rejects `additionalProperties`, `$ref`, and complex
    `anyOf`/`oneOf`. We strip / flatten before sending.
  * Caching: 2.5+ has IMPLICIT automatic caching. We only call the
    expensive `client.caches.create(...)` path when the prompt is large
    (≥32K tokens estimated) or `extra["use_explicit_cache"]` is True.
  * Stop reasons: STOP / MAX_TOKENS / SAFETY / RECITATION map to our
    "end_turn" / "max_tokens" / "stop_sequence" vocabulary.
"""
from __future__ import annotations

import os
from typing import Any, AsyncIterator

from .canonical import estimate_tokens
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


_EXPLICIT_CACHE_TOKEN_FLOOR = 32_000  # Gemini cachedContent minimum reusable size
_PROVIDER_KEY = "google"


# ─── Schema sanitization ──────────────────────────────────────────────


def _strip_gemini_unsupported(schema: Any, _defs: dict | None = None) -> Any:
    """Remove / flatten JSON-Schema constructs Gemini's `function_declarations`
    rejects.

    - drops: `additionalProperties`, `$schema`, `definitions`, `$defs`, `title`
    - resolves: `$ref` against the root `$defs` / `definitions`
    - flattens: `anyOf` of pure-type schemas → `type: [a, b]`; collapses
      singleton `anyOf`/`oneOf` to the inner schema
    - recurses into `properties`, `items`, nested keyword lists
    """
    if _defs is None and isinstance(schema, dict):
        _defs = dict(schema.get("$defs") or schema.get("definitions") or {})

    if not isinstance(schema, dict):
        if isinstance(schema, list):
            return [_strip_gemini_unsupported(s, _defs) for s in schema]
        return schema

    # Resolve $ref
    if "$ref" in schema:
        ref = schema["$ref"]
        # Local refs only: "#/$defs/Foo" or "#/definitions/Foo"
        if isinstance(ref, str) and ref.startswith("#/"):
            parts = ref.lstrip("#/").split("/")
            target: Any = {"$defs": _defs or {}, "definitions": _defs or {}}
            for p in parts:
                if isinstance(target, dict) and p in target:
                    target = target[p]
                else:
                    target = {}
                    break
            return _strip_gemini_unsupported(target, _defs)
        return {}

    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key in ("additionalProperties", "$schema", "definitions", "$defs",
                  "title", "examples", "default"):
            continue
        if key in ("anyOf", "oneOf"):
            # Collapse singleton
            if isinstance(val, list) and len(val) == 1:
                inner = _strip_gemini_unsupported(val[0], _defs)
                if isinstance(inner, dict):
                    for k, v in inner.items():
                        out.setdefault(k, v)
                continue
            # Try to flatten anyOf of pure-type schemas → type: [..]
            if key == "anyOf" and isinstance(val, list) and all(
                isinstance(s, dict) and set(s.keys()) <= {"type"} for s in val
            ):
                types = [s["type"] for s in val if "type" in s]
                if types:
                    out["type"] = types if len(types) > 1 else types[0]
                    continue
            # Keep `oneOf` (Gemini accepts plain oneOf) after recursing
            if key == "oneOf":
                out["oneOf"] = [_strip_gemini_unsupported(s, _defs) for s in val]
            # anyOf that we can't flatten → drop (Gemini will infer)
            continue
        if key == "properties" and isinstance(val, dict):
            out["properties"] = {
                pk: _strip_gemini_unsupported(pv, _defs) for pk, pv in val.items()
            }
            continue
        if key in ("items", "not"):
            out[key] = _strip_gemini_unsupported(val, _defs)
            continue
        out[key] = _strip_gemini_unsupported(val, _defs) if isinstance(
            val, (dict, list)
        ) else val
    return out


# ─── Message translation ──────────────────────────────────────────────


def _role_to_gemini(role: str) -> str:
    return "model" if role == "assistant" else "user"


def _messages_to_contents(messages: list[Message]) -> list[dict[str, Any]]:
    """Translate canonical Messages to Gemini `contents` list."""
    contents: list[dict[str, Any]] = []
    for msg in messages:
        parts: list[dict[str, Any]] = []
        for p in msg.content:
            if isinstance(p, TextPart):
                if p.text:
                    parts.append({"text": p.text})
            elif isinstance(p, ToolUsePart):
                parts.append({
                    "function_call": {"name": p.tool_name, "args": p.args or {}}
                })
            elif isinstance(p, ToolResultPart):
                parts.append({
                    "function_response": {
                        "name": p.tool_id,  # canonical stores name in tool_id for tool results
                        "response": {
                            "error" if p.is_error else "result": p.content
                        },
                    }
                })
        if parts:
            contents.append({"role": _role_to_gemini(msg.role), "parts": parts})
    return contents


def _tools_to_gemini(tools: list[ToolDef]) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    decls = [
        {
            "name": t.name,
            "description": t.description,
            "parameters": _strip_gemini_unsupported(t.parameters_schema),
        }
        for t in tools
    ]
    return [{"function_declarations": decls}]


_FINISH_REASON_MAP = {
    "STOP": "end_turn",
    "MAX_TOKENS": "max_tokens",
    "SAFETY": "stop_sequence",
    "RECITATION": "stop_sequence",
    "TOOL_CALLS": "tool_use",
    "FINISH_REASON_UNSPECIFIED": "",
}


def _map_finish(reason: Any, had_tool_calls: bool) -> str:
    if had_tool_calls:
        return "tool_use"
    name = getattr(reason, "name", None) or str(reason or "").upper()
    return _FINISH_REASON_MAP.get(name, "end_turn")


# ─── Error mapping ────────────────────────────────────────────────────


def _wrap_error(exc: Exception, model_id: str) -> ProviderError:
    msg = str(exc) or exc.__class__.__name__
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    name = exc.__class__.__name__.lower()
    if "auth" in name or status in (401, 403):
        kind = ProviderError.KIND_AUTH
    elif "ratelimit" in name or status == 429:
        kind = ProviderError.KIND_RATE_LIMIT
    elif "timeout" in name or status == 408:
        kind = ProviderError.KIND_TIMEOUT
    elif "badrequest" in name or "invalid" in name or status == 400:
        kind = ProviderError.KIND_BAD_REQUEST
    elif status and 500 <= int(status) < 600:
        kind = ProviderError.KIND_SERVER
    else:
        kind = ProviderError.KIND_UNKNOWN
    return ProviderError(kind, msg, provider=_PROVIDER_KEY, model=model_id)


# ─── Adapter ──────────────────────────────────────────────────────────


class GeminiAPIProvider:
    """Google Gemini adapter conforming to the brains `Provider` Protocol."""

    provider_key: str = _PROVIDER_KEY
    family: str = "google"
    supports_cache_control: bool = True   # via explicit cachedContent
    supports_tool_use: bool = True
    supports_streaming: bool = True

    def __init__(self, model_id: str = "gemini-2.5-pro", api_key: str | None = None):
        self.model_id = model_id
        key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise ProviderError(
                ProviderError.KIND_AUTH,
                "No Google API key (set GOOGLE_API_KEY or GEMINI_API_KEY).",
                provider=_PROVIDER_KEY, model=model_id,
            )
        try:
            from google import genai  # type: ignore
        except ImportError as e:
            raise ProviderError(
                ProviderError.KIND_AUTH,
                f"google-genai SDK not installed: {e}. pip install 'google-genai>=0.5'",
                provider=_PROVIDER_KEY, model=model_id,
            ) from e
        self._genai = genai
        self._client = genai.Client(api_key=key)

    # ─── Config assembly ─────────────────────────────────────────────

    def _build_config(self, req: CallRequest, cached_name: str | None) -> dict[str, Any]:
        cfg: dict[str, Any] = {"max_output_tokens": req.max_tokens}
        if req.temperature is not None:
            cfg["temperature"] = req.temperature
        if req.top_p is not None:
            cfg["top_p"] = req.top_p
        if cached_name:
            cfg["cached_content"] = cached_name
        else:
            if req.system:
                cfg["system_instruction"] = req.system
            tools = _tools_to_gemini(req.tools)
            if tools:
                cfg["tools"] = tools
        # 2.5-pro thinking budget (opt-in)
        if req.extra.get("include_thoughts"):
            cfg["thinking_config"] = {"include_thoughts": True}
        if "thinking_budget" in req.extra:
            cfg.setdefault("thinking_config", {})["thinking_budget"] = req.extra["thinking_budget"]
        # Safety (default permissive for personal use)
        if req.extra.get("safety_off", True):
            cfg["safety_settings"] = [
                {"category": c, "threshold": "BLOCK_NONE"}
                for c in (
                    "HARM_CATEGORY_HARASSMENT",
                    "HARM_CATEGORY_HATE_SPEECH",
                    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                    "HARM_CATEGORY_DANGEROUS_CONTENT",
                )
            ]
        return cfg

    async def _maybe_create_cache(self, req: CallRequest) -> str | None:
        """Decide whether to use explicit cachedContent. Returns cache name or None."""
        want = req.extra.get("use_explicit_cache")
        if want is False:
            return None
        size_ok = estimate_tokens(req) >= _EXPLICIT_CACHE_TOKEN_FLOOR
        if not want and not size_ok:
            return None  # implicit caching kicks in automatically on 2.5+
        if not req.cache_boundary_after_system:
            return None
        try:
            cache_cfg: dict[str, Any] = {"system_instruction": req.system}
            tools = _tools_to_gemini(req.tools)
            if tools:
                cache_cfg["tools"] = tools
            if "cache_ttl_sec" in req.extra:
                cache_cfg["ttl"] = f"{int(req.extra['cache_ttl_sec'])}s"
            cached = await self._client.aio.caches.create(
                model=self.model_id, config=cache_cfg,
            )
            return getattr(cached, "name", None)
        except Exception:
            # Caching is best-effort — fall back to inline system + tools
            return None

    # ─── Response extraction ─────────────────────────────────────────

    def _extract(self, response: Any) -> CallResult:
        text = getattr(response, "text", "") or ""
        tool_uses: list[ToolUsePart] = []
        fcs = getattr(response, "function_calls", None) or []
        for i, fc in enumerate(fcs):
            tool_uses.append(ToolUsePart(
                tool_id=getattr(fc, "id", None) or f"{fc.name}-{i}",
                tool_name=fc.name,
                args=dict(getattr(fc, "args", {}) or {}),
            ))
        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
        cache_read = int(getattr(usage, "cached_content_token_count", 0) or 0) if usage else 0
        candidates = getattr(response, "candidates", []) or []
        finish = candidates[0].finish_reason if candidates else None
        return CallResult(
            text=text,
            tool_uses=tool_uses,
            stop_reason=_map_finish(finish, bool(tool_uses)),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_read_tokens=cache_read,
            cache_write_tokens=0,
            model=getattr(response, "model_version", "") or self.model_id,
            raw={"finish_reason": str(finish) if finish is not None else ""},
        )

    # ─── Public API ──────────────────────────────────────────────────

    async def acomplete(self, req: CallRequest) -> CallResult:
        cached_name = await self._maybe_create_cache(req)
        cfg = self._build_config(req, cached_name)
        contents = _messages_to_contents(req.messages)
        try:
            response = await self._client.aio.models.generate_content(
                model=self.model_id, contents=contents, config=cfg,
            )
        except Exception as e:
            raise _wrap_error(e, self.model_id) from e
        return self._extract(response)

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        cached_name = await self._maybe_create_cache(req)
        cfg = self._build_config(req, cached_name)
        contents = _messages_to_contents(req.messages)

        full_text_parts: list[str] = []
        tool_uses: list[ToolUsePart] = []
        tokens_in = tokens_out = cache_read = 0
        last_finish: Any = None
        model_version = self.model_id

        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self.model_id, contents=contents, config=cfg,
            )
            async for chunk in stream:
                delta = getattr(chunk, "text", "") or ""
                if delta:
                    full_text_parts.append(delta)
                    yield StreamEvent(EventKind.RAW, {"delta": delta})
                fcs = getattr(chunk, "function_calls", None) or []
                for i, fc in enumerate(fcs):
                    tu = ToolUsePart(
                        tool_id=getattr(fc, "id", None) or f"{fc.name}-{len(tool_uses)+i}",
                        tool_name=fc.name,
                        args=dict(getattr(fc, "args", {}) or {}),
                    )
                    tool_uses.append(tu)
                    yield StreamEvent(EventKind.ITEM, {"tool_use": tu})
                usage = getattr(chunk, "usage_metadata", None)
                if usage:
                    tokens_in = int(getattr(usage, "prompt_token_count", tokens_in) or tokens_in)
                    tokens_out = int(getattr(usage, "candidates_token_count", tokens_out) or tokens_out)
                    cache_read = int(getattr(usage, "cached_content_token_count", cache_read) or cache_read)
                cands = getattr(chunk, "candidates", []) or []
                if cands and getattr(cands[0], "finish_reason", None):
                    last_finish = cands[0].finish_reason
                mv = getattr(chunk, "model_version", "")
                if mv:
                    model_version = mv
        except Exception as e:
            raise _wrap_error(e, self.model_id) from e

        result = CallResult(
            text="".join(full_text_parts),
            tool_uses=tool_uses,
            stop_reason=_map_finish(last_finish, bool(tool_uses)),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cache_read_tokens=cache_read,
            cache_write_tokens=0,
            model=model_version,
            raw={"finish_reason": str(last_finish) if last_finish is not None else ""},
        )
        yield StreamEvent(EventKind.ITEM, {"result": result})


__all__ = ["GeminiAPIProvider"]
