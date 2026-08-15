"""Router — provider selection + rate limiting + fallback ladder.

Three-tier dispatch (T1 / T2 / T3) + dual token bucket per provider
(RPM + TPM) + weekly leaky bucket for subscription quota.

Tier policy:
    T1 free          : claude_sub | gemini_cli | codex_cli  (subscription, $0)
    T2 cheap api     : deepseek (v4-flash) | gemini-3.5-flash | claude-haiku
    T3 high quality  : claude-opus-4-8 | gpt-5.5 | gemini-3.1-pro | deepseek-v4-pro

Quota watchdog:
    Anthropic-sub weekly consumption ≥ 0.75 → drop Claude priority below Gemini.
    Anthropic-sub weekly consumption ≥ 0.90 → only `requires_opus=True` tasks.
    Per-provider rate limit hit       → temporary cooldown (exp backoff).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import random
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from ..core import telemetry
from .canonical import estimate_tokens
from .provider import Provider, family_of
from .types import CallRequest, CallResult, ProviderError


# ─── Tier constants ───────────────────────────────────────────────────


TIER_T1 = "T1"   # free subscription / CLI
TIER_T2 = "T2"   # cheap API
TIER_T3 = "T3"   # high-quality API


# ─── Token bucket ─────────────────────────────────────────────────────


@dataclass
class TokenBucket:
    """Standard token bucket — capacity tokens, refilled at `rate` tokens/sec."""
    capacity: float
    rate_per_sec: float
    tokens: float = 0.0
    last_refill: float = field(default_factory=time.monotonic)

    def __post_init__(self):
        self.tokens = self.capacity

    def take(self, n: float) -> bool:
        """Try to consume n tokens. Returns True if successful, False if not
        enough — caller decides whether to wait, fallback, or fail."""
        self._refill()
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False

    def _refill(self):
        now = time.monotonic()
        elapsed = now - self.last_refill
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
            self.last_refill = now

    def wait_time_for(self, n: float) -> float:
        """Seconds until n tokens become available. 0 if available now."""
        self._refill()
        if self.tokens >= n:
            return 0.0
        deficit = n - self.tokens
        return deficit / self.rate_per_sec if self.rate_per_sec > 0 else float("inf")


# ─── Provider state (per-provider rate limit + cooldown) ──────────────


@dataclass
class ProviderState:
    """Live state per provider: RPM bucket, TPM bucket, cooldown timestamp."""
    rpm_bucket: TokenBucket
    tpm_bucket: TokenBucket
    cooldown_until: float = 0.0   # monotonic timestamp
    consecutive_errors: int = 0

    def in_cooldown(self) -> bool:
        return time.monotonic() < self.cooldown_until

    def cooldown_seconds(self) -> float:
        return max(0.0, self.cooldown_until - time.monotonic())

    def enter_cooldown(self, base_seconds: float = 10.0):
        """Exp backoff with jitter."""
        self.consecutive_errors += 1
        delay = min(300.0, base_seconds * (2 ** (self.consecutive_errors - 1)))
        delay += random.uniform(0, delay * 0.1)
        self.cooldown_until = time.monotonic() + delay

    def clear_cooldown(self):
        self.consecutive_errors = 0
        self.cooldown_until = 0.0


# ─── Default per-provider limits ──────────────────────────────────────


# RPM, TPM — conservative defaults. Override per-provider as needed.
DEFAULT_LIMITS: dict[str, dict[str, int]] = {
    "anthropic":         {"rpm": 50,  "tpm": 200_000, "tier": TIER_T3},
    "anthropic-sub":     {"rpm": 5,   "tpm": 100_000, "tier": TIER_T1},
    "openai":            {"rpm": 500, "tpm": 500_000, "tier": TIER_T3},
    "openai-cli":        {"rpm": 5,   "tpm": 100_000, "tier": TIER_T1},
    "google":            {"rpm": 100, "tpm": 250_000, "tier": TIER_T3},
    "google-cli":        {"rpm": 60,  "tpm": 100_000, "tier": TIER_T1},
    "deepseek":          {"rpm": 500, "tpm": 500_000, "tier": TIER_T2},  # v4-pro=T3, but bucket shared
    "openrouter":        {"rpm": 200, "tpm": 200_000, "tier": TIER_T3},
}


# ─── Router ───────────────────────────────────────────────────────────


@dataclass
class RouteRequest:
    """A request to the router. Specifies what kind of brain call this is."""
    req: CallRequest
    role: str                                    # primary | verify | council | moa | jury | ideator | ...
    agent: str                                   # caller agent id (for telemetry)
    requires_opus: bool = False                 # locks to claude-opus or returns failure
    requires_quality: bool = False              # HIGH_STAKE: prefer Opus-class even among free providers
    preferred_family: str | None = None         # e.g. "anthropic" for explicit pick
    tier_preference: str = TIER_T3              # default: high quality
    goal_key: str | None = None
    packet_id: str | None = None
    max_retries: int = 2


@dataclass
class RouteResult:
    """What the router returns: the CallResult + which provider served it."""
    result: CallResult
    provider_key: str
    model_id: str
    fell_back_from: list[str] = field(default_factory=list)


class Router:
    """Provider router.

    Construct once, share across the brain layer. Register provider instances
    via `register()`. Call `route()` with a RouteRequest — it picks the best
    provider, manages rate limits, falls back on failure, and writes telemetry.
    """

    def __init__(self):
        self._providers: dict[str, Provider] = {}
        self._state: dict[str, ProviderState] = {}

    # ── Registration ──────────────────────────────────────────────────

    def register(self, key: str, provider: Provider,
                 *, rpm: int | None = None, tpm: int | None = None,
                 tier: str | None = None):
        """Register a provider under a unique key.

        Key convention: "<family>:<model>" e.g. "anthropic:opus-4-7", or just
        "<family>" if a single default model. The same Provider family may
        be registered multiple times with different models.

        Limits default from DEFAULT_LIMITS by family; explicit args override.
        """
        family = family_of(provider.provider_key)
        defaults = DEFAULT_LIMITS.get(provider.provider_key) or DEFAULT_LIMITS.get(family) or {}
        eff_rpm = rpm or defaults.get("rpm", 60)
        eff_tpm = tpm or defaults.get("tpm", 100_000)
        self._providers[key] = provider
        self._state[key] = ProviderState(
            rpm_bucket=TokenBucket(capacity=eff_rpm, rate_per_sec=eff_rpm / 60.0),
            tpm_bucket=TokenBucket(capacity=eff_tpm, rate_per_sec=eff_tpm / 60.0),
        )

    def keys(self) -> list[str]:
        return list(self._providers)

    # ── Selection ─────────────────────────────────────────────────────

    def _ranked_candidates(self, route: RouteRequest) -> list[str]:
        """Return provider keys ordered by preference for this route.

        Ordering rationale (subscription-primary per user directive):
          1. family_match — caller's explicit family request is honored first
          2. cost_penalty — free (subscription/CLI) beats paid API
          3. tier_pref_match — quality tier as soft tie-breaker
          4. quota_penalty — back off when weekly sub quota high
          5. cooldown_penalty — back off providers under recent failure
        """
        all_keys = list(self._providers.keys())

        def score(key: str) -> tuple[float, ...]:
            prov = self._providers[key]
            state = self._state[key]
            defaults = (DEFAULT_LIMITS.get(prov.provider_key)
                        or DEFAULT_LIMITS.get(prov.family) or {})
            tier = defaults.get("tier", TIER_T3)

            # Hard filters
            if route.requires_opus:
                if "opus" not in prov.model_id.lower():
                    return (1e9,)  # disqualified

            # Subscription quota gate. Quota pressure NEVER demotes claude_sub
            # below a weaker free model for quality work (requires_quality, i.e.
            # HIGH_STAKE); for SIMPLE/COMPLEX it still backs off to protect the
            # shared Max pool.
            quota_penalty = 0.0
            if prov.provider_key == "anthropic-sub":
                weekly = telemetry.weekly_subscription_consumption("anthropic-sub")
                if weekly >= 0.90 and not route.requires_opus:
                    return (1e9,)
                if weekly >= 0.75 and not route.requires_quality:
                    quota_penalty = 2.0

            family_match = 0 if (route.preferred_family is None
                                 or family_of(prov.provider_key) == route.preferred_family) else 1
            cost_penalty = 0.0 if prov.provider_key.endswith(("-sub", "-cli")) else 1.0
            tier_pref_match = 0 if tier == route.tier_preference else 1
            # Quality sub-rank, keyed on requires_quality (set only for HIGH_STAKE).
            #  - HIGH_STAKE  : prefer Opus-class among tied free providers (claude_sub
            #                  beats gemini_cli/gpt-cli/haiku).
            #  - SIMPLE/COMPLEX/routine: DEMOTE Opus below the other free providers so
            #                  routine work never burns the shared Max pool (user
            #                  directive: only HIGH_STAKE may touch claude_sub:opus).
            #    Callers that legitimately need Opus off the HIGH_STAKE path must set
            #    requires_quality=True explicitly.
            if route.requires_quality:
                quality_subrank = 0 if "opus" in prov.model_id.lower() else 1
            else:
                # routine: demote the ENTIRE claude_sub (Max) family — opus AND haiku —
                # so the $20 CLI subs (openai-cli/google-cli, separate quota) win and the
                # Max 400-900/5h pool is fully reserved for HIGH_STAKE + interactive use.
                quality_subrank = 1 if prov.provider_key.endswith("-sub") else 0
            cooldown_penalty = state.cooldown_seconds()

            # Final tiebreak: random jitter spreads load across providers that are
            # otherwise tied (routine/triage/simple routes with no preferred_family)
            # so a single free subscription (e.g. gpt-cli) is not exhausted by always
            # winning the registration-order tie. HIGH_STAKE still gets opus (sorts
            # earlier via quality_subrank); this only shuffles genuine ties.
            return (family_match, cost_penalty, quality_subrank, tier_pref_match,
                    quota_penalty, cooldown_penalty, random.random())

        ranked = sorted(all_keys, key=score)
        ranked = [k for k in ranked if score(k)[0] < 1e8]
        return ranked

    # ── Core route call ───────────────────────────────────────────────

    async def route(self, route: RouteRequest) -> RouteResult:
        """Pick a provider, run the call, telemetrize. Falls back on failure."""

        # Pre-call cost cap — block PAID provider calls in-flight when 24h
        # spend > cap. Subscription/CLI providers ($0 marginal) pass through;
        # only paid providers are gated. Fixes Pattern-4 leak where 24h cost
        # check only ran at master-tick boundary and in-flight workers kept
        # spending $0.22 after the throttle event.
        from ..core import cost_guard
        over, cost_24h, cap = cost_guard.check_24h_cap()
        if over:
            # Filter candidates: drop paid providers; subscription/CLI continue.
            FREE_PROVIDERS = {'anthropic-sub', 'openai-cli', 'google-cli'}
            candidates = [k for k in self._ranked_candidates(route)
                          if self._providers[k].provider_key in FREE_PROVIDERS]
            if not candidates:
                # Emit (cooldown-aware) throttle event so logs show why.
                cost_guard.emit_throttle_event(cost_24h, cap)
                raise ProviderError(
                    ProviderError.KIND_QUOTA_EXHAUSTED,
                    f"24h cost cap breach (${cost_24h:.3f}/${cap:.2f}); "
                    "all paid providers throttled, no free fallback available",
                )
        else:
            candidates = self._ranked_candidates(route)

        if not candidates:
            raise ProviderError(
                ProviderError.KIND_QUOTA_EXHAUSTED,
                "no eligible provider for this route "
                f"(requires_opus={route.requires_opus}, "
                f"tier={route.tier_preference})",
            )

        fell_back_from: list[str] = []
        last_error: Exception | None = None

        est_tokens = estimate_tokens(route.req)

        for key in candidates:
            prov = self._providers[key]
            state = self._state[key]

            # Cooldown check
            if state.in_cooldown():
                fell_back_from.append(f"{key}(cooldown:{state.cooldown_seconds():.1f}s)")
                continue

            # Bucket check — RPM
            if not state.rpm_bucket.take(1):
                fell_back_from.append(f"{key}(rpm_exhausted)")
                continue

            # Bucket check — TPM (estimated)
            if not state.tpm_bucket.take(est_tokens):
                # refund rpm we just took (we won't call)
                state.rpm_bucket.tokens = min(
                    state.rpm_bucket.capacity, state.rpm_bucket.tokens + 1
                )
                fell_back_from.append(f"{key}(tpm_exhausted)")
                continue

            route_reason = self._route_reason(key, route, fell_back_from)

            try:
                with telemetry.record(
                    agent=route.agent,
                    provider=prov.provider_key,
                    model=prov.model_id,
                    role=route.role,
                    goal_key=route.goal_key,
                    packet_id=route.packet_id,
                    route_reason=route_reason,
                ) as t:
                    result = await prov.acomplete(route.req)
                    t.tokens_in = result.tokens_in
                    t.tokens_out = result.tokens_out
                    t.cache_read_tokens = result.cache_read_tokens
                    t.cache_write_tokens = result.cache_write_tokens

                state.clear_cooldown()
                return RouteResult(
                    result=result,
                    provider_key=prov.provider_key,
                    model_id=prov.model_id,
                    fell_back_from=fell_back_from,
                )

            except ProviderError as e:
                last_error = e
                if e.kind in (ProviderError.KIND_RATE_LIMIT,
                              ProviderError.KIND_QUOTA_EXHAUSTED,
                              ProviderError.KIND_SERVER,
                              ProviderError.KIND_TIMEOUT):
                    base = e.retry_after_sec or 10.0
                    state.enter_cooldown(base)
                    fell_back_from.append(f"{key}({e.kind})")
                    continue
                # Auth / bad_request / unknown — non-retryable here
                fell_back_from.append(f"{key}({e.kind})")
                raise

            except Exception as e:
                last_error = e
                state.enter_cooldown(10.0)
                fell_back_from.append(f"{key}(unexpected:{type(e).__name__})")
                continue

        # Exhausted all candidates
        if last_error:
            raise last_error
        raise ProviderError(
            ProviderError.KIND_QUOTA_EXHAUSTED,
            f"all providers fell back: {fell_back_from}",
        )

    def _route_reason(self, picked: str, route: RouteRequest,
                      fell_back: list[str]) -> str:
        if fell_back:
            return f"fell_back_from={','.join(fell_back)}|tier={route.tier_preference}"
        return f"tier={route.tier_preference}|opus={route.requires_opus}"

    # ── Diagnostics ───────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """Live router state — for `karpathy router-status` CLI."""
        weekly_sub = telemetry.weekly_subscription_consumption("anthropic-sub")
        rows = []
        for key, prov in self._providers.items():
            state = self._state[key]
            rows.append({
                "key": key,
                "provider": prov.provider_key,
                "model": prov.model_id,
                "family": prov.family,
                "rpm_avail": int(state.rpm_bucket.tokens),
                "rpm_cap": int(state.rpm_bucket.capacity),
                "tpm_avail": int(state.tpm_bucket.tokens),
                "tpm_cap": int(state.tpm_bucket.capacity),
                "in_cooldown": state.in_cooldown(),
                "cooldown_sec": round(state.cooldown_seconds(), 1),
                "consecutive_errors": state.consecutive_errors,
            })
        return {
            "providers": rows,
            "weekly_sub_consumption": round(weekly_sub, 3),
            "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
