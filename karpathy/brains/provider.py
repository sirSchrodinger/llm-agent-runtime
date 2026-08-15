"""Provider Protocol — every adapter conforms to this.

Design notes (from Faz 1 research synthesis):
  - SDK-first; CLI subprocess only for `claude_sub` adapter (deprecated 2026-06-15).
  - No LiteLLM, no Anthropic Agent SDK runtime dep. Custom thin wrapper.
  - Tool definitions are Pydantic ToolDef; each adapter serializes natively.
  - Canonical message layout: system + tools + memory at HEAD, user at TAIL.
    Adapters insert provider-specific cache markers around the HEAD region.
  - Streaming uses 3-event taxonomy (RAW / ITEM / AGENT).
"""
from __future__ import annotations

from typing import AsyncIterator, Protocol, runtime_checkable

from .types import CallRequest, CallResult, StreamEvent


@runtime_checkable
class Provider(Protocol):
    """Protocol that every provider adapter implements.

    Adapter constructors take config (api_key, base_url, model_id, …) and
    are usually built by the registry. Adapters MUST NOT touch the DB —
    telemetry recording happens in the caller (router / brain pattern).
    """

    # Identity (used by router + telemetry)
    provider_key: str       # e.g. "anthropic" | "anthropic-sub" | "openai" | "google" | "deepseek" | "openrouter"
    model_id: str           # e.g. "claude-opus-4-7"
    family: str             # "anthropic" | "openai" | "google" | "deepseek" | "openrouter"

    # Capabilities
    supports_cache_control: bool
    supports_tool_use: bool
    supports_streaming: bool

    async def acomplete(self, req: CallRequest) -> CallResult:
        """Non-streaming completion. Raises ProviderError on failure."""
        ...

    async def astream(self, req: CallRequest) -> AsyncIterator[StreamEvent]:
        """Streaming completion. Yields StreamEvent objects.

        Adapters that don't natively stream MAY synthesize events by
        chunking the final response — but must still return a final
        ITEM event with the complete CallResult in payload['result'].
        """
        ...


def family_of(provider_key: str) -> str:
    """Resolve a provider key to its model family (used by jury / council
    cross-family checks)."""
    if provider_key.startswith("anthropic"):
        return "anthropic"
    if provider_key.startswith("openai"):
        return "openai"
    if provider_key in ("google", "google-cli"):
        return "google"
    if provider_key == "deepseek":
        return "deepseek"
    if provider_key == "openrouter":
        return "openrouter"
    return provider_key
