"""Canonical message builder.

Why this exists: all three major providers (Anthropic, OpenAI, Gemini)
reward the SAME message layout for prompt caching:

  HEAD  →  system + tools + persistent memory  (stable, cache-hittable)
  TAIL  →  current user turn                   (changes every call)

So we build one canonical CallRequest centrally, then let each adapter
attach provider-specific cache markers in its own serializer. This means
swapping providers is a 1-line config change, not a prompt rewrite.

References (from Faz 1 research):
  - Anthropic prompt caching docs (cache_control on the LAST message of
    the prefix you want frozen, ≥4096 tok per checkpoint, max 4).
  - OpenAI prompt caching (automatic ≥1024 tok stable prefix).
  - Google cachedContent (explicit; ≥32K reusable).
"""
from __future__ import annotations

from .types import (
    CacheBoundary,
    CallRequest,
    ContentPart,
    Message,
    TextPart,
    ToolDef,
)


def build(
    *,
    system: str,
    user: str | list[ContentPart],
    tools: list[ToolDef] | None = None,
    memory: str | None = None,
    history: list[Message] | None = None,
    max_tokens: int = 4096,
    temperature: float | None = None,
    top_p: float | None = None,
    extra: dict | None = None,
) -> CallRequest:
    """Build a canonical CallRequest.

    Layout produced:
      system  : "<system>\\n\\n<memory>" (memory appended; provider adapters
                place cache_control at the *end* of system on Anthropic).
      messages: [history…, user_turn]

    The convention is that `history` is already cache-friendly (older first,
    stable); the tail is always the new user turn so cache hits are maximized.
    """
    tools = list(tools or [])
    history = list(history or [])

    system_block = system.strip()
    if memory:
        system_block += "\n\n## persistent memory\n" + memory.strip()

    # Build the user content
    if isinstance(user, str):
        user_parts: list[ContentPart] = [TextPart(text=user.strip())]
    else:
        user_parts = list(user)

    messages = history + [Message(role="user", content=user_parts)]

    return CallRequest(
        system=system_block,
        messages=messages,
        tools=tools,
        cache_boundary_after_system=True,
        cache_boundary_after_tools=True,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        extra=dict(extra or {}),
    )


def estimate_tokens(req: CallRequest) -> int:
    """Cheap token estimate (~4 chars / token). Used by router for budget
    decisions BEFORE the actual call. Not for billing — telemetry uses
    the provider's reported token count post-call."""
    chars = len(req.system)
    for m in req.messages:
        for p in m.content:
            if isinstance(p, TextPart):
                chars += len(p.text)
            elif hasattr(p, "content") and isinstance(getattr(p, "content"), str):
                chars += len(p.content)
            else:
                chars += 200  # tool_use payload — rough
    for t in req.tools:
        chars += len(t.description) + len(str(t.parameters_schema))
    return chars // 4


def split_for_anthropic_cache(req: CallRequest) -> tuple[str, list[Message]]:
    """Helper used by the Anthropic adapter — returns (system_with_marker,
    messages_unchanged). Anthropic adapter sets cache_control on the LAST
    block of `system` (and on the tools list separately).

    Centralised here so the boundary logic isn't duplicated across adapters."""
    return req.system, req.messages
