"""Smoke tests for the brain layer (Faz 1).

These tests do NOT hit any network — they verify:
  - All adapters import and conform to the Provider Protocol.
  - canonical.build produces a well-formed CallRequest.
  - Router rank / token bucket / cooldown semantics.
  - Council helpers (anonymize, chairman rotation, JSON parse, Borda).
  - Coding loop self-edit guard + diff extractor.

Run: cd ~/karpathy && uv run pytest -v
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

# Set dummy keys so adapters instantiate without raising.
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-dummy")
os.environ.setdefault("OPENAI_API_KEY", "sk-dummy")
os.environ.setdefault("GOOGLE_API_KEY", "dummy")
os.environ.setdefault("DEEPSEEK_API_KEY", "dummy")
os.environ.setdefault("OPENROUTER_API_KEY", "sk-or-dummy")


# ── Provider Protocol conformance ─────────────────────────────────────


def test_all_adapters_conform_to_protocol():
    from karpathy.brains.provider import Provider
    from karpathy.brains.claude_api import ClaudeAPIProvider
    from karpathy.brains.openai_api import OpenAIAPIProvider
    from karpathy.brains.gemini_api import GeminiAPIProvider
    from karpathy.brains.deepseek import DeepSeekProvider
    from karpathy.brains.openrouter import OpenRouterProvider
    from karpathy.brains.claude_sub import ClaudeSubProvider
    from karpathy.brains.codex_cli import CodexCLIProvider
    from karpathy.brains.gemini_cli import GeminiCLIProvider

    adapters = [
        ClaudeAPIProvider(),
        OpenAIAPIProvider(),
        GeminiAPIProvider(),
        DeepSeekProvider(),
        OpenRouterProvider(),
        ClaudeSubProvider(),
        CodexCLIProvider(),
        GeminiCLIProvider(),
    ]
    for a in adapters:
        assert isinstance(a, Provider), f"{type(a).__name__} not Provider"
        assert a.provider_key
        assert a.model_id
        assert a.family


# ── Canonical builder ─────────────────────────────────────────────────


def test_canonical_build_layout():
    from karpathy.brains.canonical import build, estimate_tokens
    from karpathy.brains.types import ToolDef

    tool = ToolDef(
        name="read_file",
        description="Read a file from disk",
        parameters_schema={"type": "object", "properties": {}, "required": []},
    )
    req = build(
        system="You are karpathy.",
        user="hi",
        tools=[tool],
        memory="user is Alperen at Bilkent.",
    )
    assert "karpathy" in req.system
    assert "Alperen" in req.system           # memory merged into system
    assert len(req.messages) == 1
    assert req.messages[0].role == "user"
    assert req.tools[0].name == "read_file"
    assert req.cache_boundary_after_system is True
    assert req.cache_boundary_after_tools is True
    assert estimate_tokens(req) > 0


# ── Router ────────────────────────────────────────────────────────────


def test_router_token_bucket():
    from karpathy.brains.router import TokenBucket
    b = TokenBucket(capacity=5, rate_per_sec=1.0)
    assert b.take(3) is True
    assert b.take(3) is False        # only 2 left
    assert b.take(2) is True
    assert b.wait_time_for(3) == pytest.approx(3.0, abs=0.05)


def test_router_cooldown_exp_backoff():
    from karpathy.brains.router import ProviderState, TokenBucket
    s = ProviderState(
        rpm_bucket=TokenBucket(10, 0.1),
        tpm_bucket=TokenBucket(1000, 10),
    )
    assert s.in_cooldown() is False
    s.enter_cooldown(2.0)
    assert s.in_cooldown() is True
    assert s.consecutive_errors == 1
    s.enter_cooldown(2.0)            # 2nd hit → ~4s
    assert s.consecutive_errors == 2
    s.clear_cooldown()
    assert s.consecutive_errors == 0
    assert s.in_cooldown() is False


def test_router_candidate_ranking_opus_filter():
    from karpathy.brains.router import Router, RouteRequest, TIER_T3
    from karpathy.brains.canonical import build
    from karpathy.brains.claude_api import ClaudeAPIProvider
    from karpathy.brains.deepseek import DeepSeekProvider

    r = Router()
    r.register("claude-opus", ClaudeAPIProvider(model_id="claude-opus-4-7"))
    r.register("claude-haiku", ClaudeAPIProvider(model_id="claude-haiku-4-5"))
    r.register("deepseek", DeepSeekProvider())

    req = RouteRequest(
        req=build(system="x", user="y"),
        role="primary", agent="t",
        tier_preference=TIER_T3,
        requires_opus=True,
    )
    candidates = r._ranked_candidates(req)
    # Only claude-opus survives the requires_opus filter.
    assert candidates == ["claude-opus"]


# ── Council helpers ───────────────────────────────────────────────────


def test_council_anonymize_random():
    from karpathy.brains.council import _anonymize
    labelled = _anonymize(["a", "b", "c", "d"])
    assert len(labelled) == 4
    assert {l for _, l in labelled} == {"A", "B", "C", "D"}


def test_council_chairman_rotation_deterministic():
    from karpathy.brains.council import _chairman_rotation_pick
    pool = ["x", "y", "z"]
    assert _chairman_rotation_pick("aaa", pool) == _chairman_rotation_pick("aaa", pool)
    # different session → may differ (not asserted; just exercise)


def test_council_borda_aggregator():
    from karpathy.brains.council import Council, Proposal, Vote

    class FC:
        _aggregate_rank = Council._aggregate_rank

    proposals = [
        Proposal(proposer_label=l, persona="x", real_provider="x",
                 real_model="x", text="x")
        for l in ["A", "B", "C", "D"]
    ]
    votes = [
        Vote(voter_label="1", real_provider="", real_model="",
             rank=["B", "A", "C", "D"], top_pick="B", top_pick_reason=""),
        Vote(voter_label="2", real_provider="", real_model="",
             rank=["A", "B", "D", "C"], top_pick="A", top_pick_reason=""),
        Vote(voter_label="3", real_provider="", real_model="",
             rank=["B", "C", "A", "D"], top_pick="B", top_pick_reason=""),
    ]
    assert FC()._aggregate_rank(votes, proposals) == "B"


def test_council_json_parse_fenced_and_plain():
    from karpathy.brains.council import _parse_json_block
    assert _parse_json_block('```json\n{"x":1}\n```')["x"] == 1
    assert _parse_json_block('verdict: {"x":2}')["x"] == 2
    assert _parse_json_block("no json here") is None


# ── Coding loop guard ─────────────────────────────────────────────────


def test_self_edit_guard_provider_allowed():
    from karpathy.brains.coding_loop import self_edit_allowed
    assert self_edit_allowed("karpathy/brains/openai_api.py") is True
    assert self_edit_allowed("templates/research.md") is True
    assert self_edit_allowed("docs/ARCHITECTURE.md") is True


def test_self_edit_guard_core_denied():
    from karpathy.brains.coding_loop import self_edit_allowed
    assert self_edit_allowed("karpathy/brains/router.py") is False
    assert self_edit_allowed("karpathy/brains/council.py") is False
    assert self_edit_allowed("karpathy/brains/coding_loop.py") is False
    assert self_edit_allowed("karpathy/core/db.py") is False
    assert self_edit_allowed("karpathy/agents/master.py") is False
    assert self_edit_allowed("migrations/002.sql") is False


def test_extract_diff_plain_and_fenced():
    from karpathy.brains.coding_loop import _extract_diff
    plain = "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-x\n+y\n"
    assert _extract_diff(plain) is not None
    fenced = "```diff\n--- a/foo.py\n+++ b/foo.py\n@@\n```"
    assert _extract_diff(fenced) is not None
    assert _extract_diff("no diff content") is None


# ── Telemetry round-trip ──────────────────────────────────────────────


def test_telemetry_record_and_aggregate(tmp_path, monkeypatch):
    """Telemetry write + read works against a tmp DB."""
    from karpathy.core import db, telemetry
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tele.db")
    monkeypatch.setattr(db, "MIGRATIONS_DIR",
                        Path(__file__).resolve().parent.parent / "migrations")
    db.init()

    with telemetry.record(
        agent="test", provider="anthropic", model="claude-opus-4-7",
        role="primary",
    ) as t:
        t.tokens_in = 1000
        t.tokens_out = 200
        t.cache_read_tokens = 500

    usage = telemetry.usage_24h()
    assert usage["calls"] == 1
    assert usage["tokens_in"] == 1000
    assert usage["cost"] > 0
