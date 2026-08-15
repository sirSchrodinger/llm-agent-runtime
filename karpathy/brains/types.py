"""Shared types for the brain layer — provider-neutral.

Single source of truth for messages, events, tool definitions, and call
results. Each provider adapter normalizes its native format into these.

Designed around the 2026 OpenAI-Agents event taxonomy (raw_response /
run_item / agent_updated) but provider-neutral.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


# ─── Roles & content ──────────────────────────────────────────────────


Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class TextPart:
    text: str
    kind: Literal["text"] = "text"


@dataclass(frozen=True)
class ToolUsePart:
    """Assistant requested a tool call."""
    tool_id: str
    tool_name: str
    args: dict[str, Any]
    kind: Literal["tool_use"] = "tool_use"


@dataclass(frozen=True)
class ToolResultPart:
    """User/tool returned a result for a tool_use."""
    tool_id: str
    content: str
    is_error: bool = False
    kind: Literal["tool_result"] = "tool_result"


ContentPart = TextPart | ToolUsePart | ToolResultPart


@dataclass(frozen=True)
class Message:
    role: Role
    content: list[ContentPart]


# ─── Tool definitions (Pydantic — single source for all providers) ────


class ToolDef(BaseModel):
    """Tool schema. Each provider adapter serializes this to native form."""
    name: str = Field(..., max_length=64)
    description: str = Field(..., max_length=1024)
    parameters_schema: dict[str, Any]  # JSON Schema (Draft 2020-12 subset)
    # Adapter hints — adapters may use or ignore:
    cache_control: bool = False  # for Anthropic: include cache_control marker
    strict: bool = True          # for OpenAI: strict structured outputs


# ─── Call request / response ──────────────────────────────────────────


@dataclass
class CacheBoundary:
    """Marker for where the cacheable prefix ends. Adapter places provider-
    specific cache_control / cachedContent / no-op based on provider."""
    label: str = "main"


@dataclass
class CallRequest:
    """Provider-neutral request. The canonical builder produces this."""
    system: str
    messages: list[Message]
    tools: list[ToolDef] = field(default_factory=list)
    cache_boundary_after_system: bool = True
    cache_boundary_after_tools: bool = True
    # Sampling
    max_tokens: int = 4096
    temperature: float | None = None
    top_p: float | None = None
    # Optional extras (extended thinking, structured output, ...)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class CallResult:
    """Provider-neutral response."""
    text: str
    tool_uses: list[ToolUsePart] = field(default_factory=list)
    stop_reason: str = ""               # "end_turn" | "tool_use" | "max_tokens" | "stop_sequence"
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model: str = ""                     # actual model id returned (may differ from request on aliases)
    raw: dict[str, Any] = field(default_factory=dict)  # provider response for debugging


# ─── Streaming events (OpenAI-Agents 3-event taxonomy) ────────────────


class EventKind(str, Enum):
    RAW = "raw_response"        # token deltas, usage events
    ITEM = "run_item"           # message complete, tool_use complete, tool_result
    AGENT = "agent_updated"     # agent / brain swap (council layer change, handoff)


@dataclass
class StreamEvent:
    kind: EventKind
    payload: dict[str, Any]


# ─── Error envelope ───────────────────────────────────────────────────


class ProviderError(Exception):
    """Raised by adapters on provider-side failure. Routers may inspect
    `.kind` to decide retry / fallback policy."""

    KIND_RATE_LIMIT = "rate_limit"
    KIND_QUOTA_EXHAUSTED = "quota_exhausted"
    KIND_AUTH = "auth"
    KIND_BAD_REQUEST = "bad_request"
    KIND_TIMEOUT = "timeout"
    KIND_SERVER = "server"
    KIND_UNKNOWN = "unknown"

    def __init__(self, kind: str, message: str, *, retry_after_sec: float | None = None,
                 provider: str = "", model: str = ""):
        super().__init__(message)
        self.kind = kind
        self.retry_after_sec = retry_after_sec
        self.provider = provider
        self.model = model
