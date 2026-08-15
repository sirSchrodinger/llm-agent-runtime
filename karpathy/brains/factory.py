"""Brain layer factory — build a Router (+ Council / MoA / Jury) from env.

Used by CLI commands (`karpathy ask`, `karpathy code-plan`,
`karpathy router-status`) and by agents at daemon startup.

Reads API keys from environment. Skips providers whose key is missing;
this lets the CLI start with a partial provider set without crashing.

Default registry (all that have keys):
  - anthropic:claude-opus-4-7    (ANTHROPIC_API_KEY)
  - anthropic:claude-haiku-4-5   (ANTHROPIC_API_KEY)
  - openai:gpt-5.5               (OPENAI_API_KEY)
  - google:gemini-3.1-pro        (GOOGLE_API_KEY or GEMINI_API_KEY)
  - google:gemini-3.5-flash      (same)
  - deepseek:deepseek-v4-pro     (DEEPSEEK_API_KEY)
  - openrouter:qwen3-max         (OPENROUTER_API_KEY)
  - anthropic-sub:fresh_opus     (always — uses claude CLI, no env key)
  - openai-cli:gpt-5.5           (always — uses codex CLI)
  - google-cli:gemini-2.5-pro    (always — uses gemini CLI)
"""
from __future__ import annotations

import os
from pathlib import Path

from .router import Router


def build_default_router() -> tuple[Router, list[str]]:
    """Build a router with whichever providers have keys/CLIs available.

    Returns (router, list_of_skipped_keys). The CLI prints skipped to inform
    the user."""
    router = Router()
    skipped: list[str] = []

    # ── API providers ─────────────────────────────────────────────────

    if os.environ.get("ANTHROPIC_API_KEY"):
        from .claude_api import ClaudeAPIProvider
        router.register("anthropic:opus-4-8",
                        ClaudeAPIProvider(model_id="claude-opus-4-8"))
        router.register("anthropic:haiku-4-5",
                        ClaudeAPIProvider(model_id="claude-haiku-4-5"))
    else:
        skipped.append("anthropic (set ANTHROPIC_API_KEY)")

    if os.environ.get("OPENAI_API_KEY"):
        from .openai_api import OpenAIAPIProvider
        router.register("openai:gpt-5.5",
                        OpenAIAPIProvider(model_id="gpt-5.5"))
    else:
        skipped.append("openai (set OPENAI_API_KEY)")

    if os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
        from .gemini_api import GeminiAPIProvider
        router.register("google:gemini-3.1-pro",
                        GeminiAPIProvider(model_id="gemini-3.1-pro"))
        router.register("google:gemini-3.5-flash",
                        GeminiAPIProvider(model_id="gemini-3.5-flash"))
    else:
        skipped.append("google (set GOOGLE_API_KEY)")

    if os.environ.get("DEEPSEEK_API_KEY"):
        from .deepseek import DeepSeekProvider
        router.register("deepseek:v4-pro",
                        DeepSeekProvider(model_id="deepseek-v4-pro"))
        router.register("deepseek:v4-flash",
                        DeepSeekProvider(model_id="deepseek-v4-flash"))
    else:
        skipped.append("deepseek (set DEEPSEEK_API_KEY)")

    if os.environ.get("OPENROUTER_API_KEY"):
        from .openrouter import OpenRouterProvider
        router.register("openrouter:qwen3-max",
                        OpenRouterProvider(model_id="qwen/qwen3-max"))
    else:
        skipped.append("openrouter (set OPENROUTER_API_KEY)")

    # ── CLI subprocess providers (no env key needed — relies on
    #    `claude`, `codex`, `gemini` being authenticated externally) ──
    #
    # NOTE: these are PRIMARY for karpathy, not fallback. claude_sub +
    # codex_cli + gemini_cli together = full council, $0 marginal.

    # Pre-flight: skip CLI providers whose binaries aren't on PATH.
    # Pattern-1 fix: previously gemini/codex CLIs registered even when the
    # binary was missing (e.g. PATH not yet resolved at unit start). For
    # exactly 3 hours overnight, 132 calls failed with [Errno 2] No such
    # file. shutil.which short-circuits.
    import shutil as _shutil

    if _shutil.which("claude"):
        from .claude_sub import ClaudeSubProvider
        router.register("anthropic-sub:opus", ClaudeSubProvider(model_id="fresh_opus"))
        router.register("anthropic-sub:haiku", ClaudeSubProvider(model_id="haiku"))
    else:
        skipped.append(("anthropic-sub", "claude CLI not on PATH"))

    if _shutil.which("codex"):
        from .codex_cli import CodexCLIProvider
        router.register("openai-cli:gpt-5.5", CodexCLIProvider(model_id="gpt-5.5"))
    else:
        skipped.append(("openai-cli", "codex CLI not on PATH"))

    if _shutil.which("gemini"):
        from .gemini_cli import GeminiCLIProvider
        router.register("google-cli:gemini-2.5-pro",
                        GeminiCLIProvider(model_id="gemini-2.5-pro"))
        router.register("google-cli:gemini-2.5-flash",
                        GeminiCLIProvider(model_id="gemini-2.5-flash"))
    else:
        skipped.append(("google-cli", "gemini CLI not on PATH"))

    return router, skipped


def default_council(router: Router, *, transcripts_dir: Path | None = None):
    """Build a Council with sane defaults.

    Picks 4 proposers (4 personas), 3 voters (3 disjoint families), 1
    adversarial critic, chairman rotation across 3 candidates.
    Falls back gracefully if some providers missing.
    """
    from .council import Council, CouncilConfig

    keys = router.keys()

    def pick(want: list[str]) -> str | None:
        for w in want:
            for k in keys:
                if w in k:
                    return k
        return None

    p1 = pick(["anthropic:opus", "anthropic-sub"])
    p2 = pick(["openai:gpt-5.5", "openai-cli"])
    p3 = pick(["google:gemini-3.1-pro", "google-cli"])
    p4 = pick(["deepseek:v4-pro", "openrouter:qwen3-max"])

    proposers = [p for p in (p1, p2, p3, p4) if p]
    if len(proposers) < 2:
        raise RuntimeError(
            f"council needs ≥2 distinct providers; have only {proposers}. "
            f"Set more API keys (see karpathy router-status)."
        )

    personas_full = ["generalist", "domain_expert", "skeptic", "contrarian"]
    personas = personas_full[: len(proposers)]

    # Triage = cheap classifier. Prefer subscription haiku/flash over
    # frontier — they're plenty smart for SIMPLE|COMPLEX|HIGH_STAKE labels.
    triage = pick([
        "anthropic-sub:haiku",        # subscription haiku — $0
        "google-cli:gemini-2.5-flash", # subscription flash — $0
        "deepseek:v4-flash",
        "google:gemini-3.5-flash",
        "anthropic:haiku-4-5",
        "openai:gpt-5.5",
    ]) or proposers[0]

    transcripts_dir = transcripts_dir or Path("./goals/_session/transcripts")

    # Voters = ALL proposers (4 families), not just first 3. Pattern-2 fix:
    # previously deepseek (proposers[-1]) was structurally locked out of
    # council_vote because slice [:3] dropped it. Audit showed 0/80 votes
    # were deepseek over 24h. Including all 4 families restores true
    # cross-family adversarial check.
    voter_pool = proposers if len(proposers) <= 4 else proposers[:4]
    return Council(router, CouncilConfig(
        proposer_providers=proposers,
        proposer_personas=personas,
        voter_providers=voter_pool,
        critic_provider=proposers[-1],
        chairman_pool=proposers[:3],
        triage_provider=triage,
        transcripts_dir=transcripts_dir,
    ))
