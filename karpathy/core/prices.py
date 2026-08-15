"""Per-model pricing table (USD / 1M tokens).

Hand-maintained. Refresh quarterly. Source URLs in comments.
Values are best-effort; if a provider's API returns explicit cost in headers,
prefer that. This table is the fallback for client-side cost estimation.

Format: provider:model -> {input, output, cache_read, cache_write}
All values are USD per 1M tokens. None means "same as input".
"""
from __future__ import annotations

PRICES: dict[str, dict[str, float | None]] = {
    # Anthropic — https://docs.anthropic.com/en/docs/about-claude/pricing
    "anthropic:claude-opus-4-8":     {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25},
    "anthropic:claude-opus-4-7":     {"input": 15.00, "output": 75.00, "cache_read": 1.50,  "cache_write": 18.75},
    "anthropic:claude-opus-4-6":     {"input": 15.00, "output": 75.00, "cache_read": 1.50,  "cache_write": 18.75},
    "anthropic:claude-sonnet-4-6":   {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75},
    "anthropic:claude-haiku-4-5":    {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25},

    # OpenAI — https://platform.openai.com/docs/pricing
    "openai:gpt-5.5":                {"input":  5.00, "output": 20.00, "cache_read": 1.25,  "cache_write": None},
    "openai:gpt-5.5-mini":           {"input":  0.50, "output":  2.00, "cache_read": 0.125, "cache_write": None},

    # Google Gemini — https://ai.google.dev/pricing
    "google:gemini-3.1-pro":         {"input":  2.00, "output": 12.00, "cache_read": 0.20,  "cache_write": None},
    "google:gemini-3.5-flash":       {"input":  1.50, "output":  9.00, "cache_read": 0.15,  "cache_write": None},
    "google:gemini-2.5-pro":         {"input":  1.25, "output": 10.00, "cache_read": 0.125, "cache_write": None},
    "google:gemini-2.5-flash":       {"input":  0.30, "output":  2.50, "cache_read": 0.03,  "cache_write": None},

    # DeepSeek — https://api-docs.deepseek.com/quick_start/pricing
    "deepseek:deepseek-v4-pro":      {"input":  0.27, "output":  1.10, "cache_read": 0.07,  "cache_write": None},
    "deepseek:deepseek-v4-flash":    {"input":  0.14, "output":  0.28, "cache_read": 0.014, "cache_write": None},

    # OpenRouter — varies by model
    "openrouter:qwen/qwen3-max":            {"input":  1.20, "output":  4.80, "cache_read": None, "cache_write": None},
    "openrouter:openai/gpt-5":              {"input":  5.00, "output": 20.00, "cache_read": None, "cache_write": None},
    "openrouter:mistralai/mistral-large":   {"input":  2.00, "output":  6.00, "cache_read": None, "cache_write": None},

    # claude_sub via Pro subscription — $0 marginal until 2026-06-15 split.
    "anthropic-sub:fresh_opus":      {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    "anthropic-sub:sonnet":          {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    "anthropic-sub:haiku":           {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},

    # CLI subscriptions (codex, gemini-cli) similarly $0 marginal.
    "openai-cli:gpt-5.5":            {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    "google-cli:gemini-2.5-pro":     {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
}


def cost_usd(
    provider_model: str,
    *,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Compute USD cost for a call.

    `provider_model` is `"<provider>:<model>"`, matching keys in PRICES.
    Returns 0.0 (with no warning) for unknown models — caller should still
    log the raw tokens for later reconciliation when a price is added.
    """
    p = PRICES.get(provider_model)
    if not p:
        return 0.0
    inp = p.get("input") or 0.0
    out = p.get("output") or inp
    cr = p.get("cache_read")
    cw = p.get("cache_write")
    cr = inp if cr is None else cr
    cw = inp if cw is None else cw

    fresh_in = max(0, tokens_in - cache_read_tokens - cache_write_tokens)
    total = (
        fresh_in * inp / 1_000_000
        + tokens_out * out / 1_000_000
        + cache_read_tokens * cr / 1_000_000
        + cache_write_tokens * cw / 1_000_000
    )
    return round(total, 6)
