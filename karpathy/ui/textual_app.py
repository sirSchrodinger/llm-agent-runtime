"""karpathy Textual TUI app — Faz 6: live DB-backed.

Inbox  → thoughts table (priority-ordered)
Goals  → goals table + open-packet count
Chat   → karpathy.brains council (async @work)
Telemetry → 24h rollup from telemetry table

Launch:
    karpathy tui                           # direct
    bin/karpathy-tui                       # via wrapper (nice terminal)

Web (mobile view):
    karpathy serve                         # textual-serve on :8090
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
from pathlib import Path
from typing import Any

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.reactive import reactive
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from karpathy.core import db, events, telemetry
from karpathy.core import goal as goal_mod


# ─── Data layer (live queries) ─────────────────────────────────────────

PRIO_ORDER = {"high": 0, "med": 1, "low": 2}
PRIO_DOT = {"high": "●", "med": "▸", "low": "·"}
PRIO_COL = {"high": "red", "med": "yellow", "low": "dim"}


def _iso_to_dt(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        return None


def _ago_text(ts: str | None, now: dt.datetime | None = None) -> str:
    """Compact relative-time, e.g. '12s', '5m', '3h', '2d'. '—' when unknown."""
    d = _iso_to_dt(ts)
    if d is None:
        return "—"
    now = now or dt.datetime.now(dt.UTC)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.UTC)
    delta = now - d
    sec = int(delta.total_seconds())
    if sec < 0:
        return "now"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def fetch_thoughts(limit: int = 25) -> list[dict]:
    """Recent thoughts, priority-ordered then ts DESC."""
    with db.conn() as c:
        rows = c.execute(
            "SELECT id, ts, source, goal_key, kind, priority, title, body, status "
            "FROM thoughts "
            "WHERE status IN ('pending', 'surfaced') "
            "ORDER BY CASE priority "
            "  WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END, "
            "  ts DESC "
            "LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def fetch_inbox_feed(limit_findings: int = 8, limit_thoughts: int = 6) -> list[dict]:
    """Unified activity feed: recent verified packets + HIGH/MED thoughts.

    Each item: {kind: 'finding'|'thought', ts, title, body, goal_key,
                packet_id?, priority?, finding_path?}
    Sorted by ts DESC (newest first).
    """
    items: list[dict] = []
    with db.conn() as c:
        verified = c.execute(
            "SELECT p.id, p.goal_key, p.title, p.updated_at, f.content_path "
            "FROM packets p JOIN findings f ON f.packet_id=p.id "
            "JOIN goals g ON g.key=p.goal_key "
            "WHERE p.status='verified' AND g.status='active' "
            "  AND f.role='primary' "
            "ORDER BY p.updated_at DESC LIMIT ?",
            (limit_findings,),
        ).fetchall()
        for r in verified:
            items.append({
                "kind": "finding",
                "ts": r["updated_at"],
                "title": r["title"],
                "goal_key": r["goal_key"],
                "packet_id": r["id"],
                "finding_path": r["content_path"],
                "body": "",  # loaded lazily for tldr
            })

        thoughts = c.execute(
            "SELECT id, ts, source, goal_key, kind, priority, title, body, status "
            "FROM thoughts "
            "WHERE status IN ('pending', 'surfaced') AND priority IN ('high','med') "
            "ORDER BY ts DESC LIMIT ?",
            (limit_thoughts,),
        ).fetchall()
        for t in thoughts:
            items.append({
                "kind": "thought",
                "ts": t["ts"],
                "title": t["title"],
                "body": t["body"] or "",
                "goal_key": t["goal_key"],
                "priority": t["priority"],
                "thought_kind": t["kind"],
                "source": t["source"],
            })

    items.sort(key=lambda it: it["ts"], reverse=True)
    return items[: limit_findings + limit_thoughts]


def fetch_goals() -> list[dict]:
    """Active+paused goals with open-packet count + is_focused flag."""
    rows = goal_mod.list_all()
    with db.conn() as c:
        focus_row = c.execute(
            "SELECT focus FROM agent_state WHERE agent_id='master'"
        ).fetchone()
        focused_key = (focus_row["focus"] or "") if focus_row else ""
        for r in rows:
            cnt = c.execute(
                "SELECT COUNT(*) AS n FROM packets "
                "WHERE goal_key = ? AND status IN ('pending', 'running')",
                (r["key"],),
            ).fetchone()
            r["open_packets"] = cnt["n"] if cnt else 0
            r["is_focused"] = (r["key"] == focused_key)
    return rows


def _tier_for(provider: str) -> str:
    if "sub" in provider:
        return "sub"
    if "cli" in provider:
        return "cli"
    return "api"


def fetch_providers_24h() -> list[dict]:
    """Per-provider rollup over last 24h (already cost-ordered DESC)."""
    rows = telemetry.usage_window(24)
    for r in rows:
        r["tier"] = _tier_for(r["provider"])
    return rows


def _window_usage(provider: str, hours: float) -> dict:
    """Rolling-window aggregate: calls, tokens, cost, oldest-call-ts within window."""
    with db.conn() as c:
        cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
                  ).isoformat(timespec="seconds")
        row = c.execute(
            "SELECT COUNT(*) AS calls, "
            "       COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens, "
            "       COALESCE(SUM(cost_usd), 0.0) AS cost, "
            "       MIN(ts) AS oldest "
            "FROM telemetry WHERE provider=? AND ts > ?",
            (provider, cutoff),
        ).fetchone()
        return dict(row)


def _resets_in(oldest_ts: str | None, window_hours: float) -> str:
    """When does the oldest call age out → frees a slot."""
    if not oldest_ts:
        return "—"
    try:
        oldest = dt.datetime.fromisoformat(oldest_ts)
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=dt.UTC)
        reset = oldest + dt.timedelta(hours=window_hours)
        delta = reset - dt.datetime.now(dt.UTC)
        if delta.total_seconds() <= 0:
            return "now"
        total_min = int(delta.total_seconds() / 60)
        h, m = divmod(total_min, 60)
        return f"{h}h{m:02d}m" if h else f"{m}m"
    except Exception:
        return "—"


def fetch_quota_status() -> list[dict]:
    """Per-provider quota with REAL rolling reset windows + 'resets in' countdown.

    Window assumptions (informed best-guess; precise CLI quota endpoints DNE):
      - Claude Pro: 5h rolling for normal usage cap (~50 conv) + 7d weekly soft-cap.
      - ChatGPT Plus / Codex: 3h rolling, ~80 messages per OpenAI public docs.
      - Gemini CLI (OAuth): 24h rolling, ~1000 requests/day free tier.
      - DeepSeek / OpenRouter: paid $ — track 24h $ vs soft cap.
    """
    out: list[dict] = []

    # Claude Max — Alperen runs 20x Max plan. Per empirical memory note
    # (feedback_alperen_claude_plan): 400-900 messages/5h, marjinal $0.
    # NOTE: this only counts karpathy's own calls — your claude.ai chat,
    # Claude Code interactive sessions, and MCP server hits are NOT here.
    # That's why your Anthropic dashboard says 80% but we show much less.
    cl5 = _window_usage("anthropic-sub", 5)
    CLAUDE_5H_CAP = 700  # middle of 400-900 empirical Max range
    out.append({
        "provider": "anthropic-sub",
        "label": "Claude Max · 5h (karpathy share)",
        "used_str": f"{cl5['calls']} call",
        "cap_str": f"~{CLAUDE_5H_CAP} / 5h",
        "ratio": min(1.0, cl5["calls"] / CLAUDE_5H_CAP),
        "reset_in": _resets_in(cl5["oldest"], 5),
    })
    cl7d = _window_usage("anthropic-sub", 24 * 7)
    CLAUDE_WEEKLY_TOKENS = 40_000_000  # Max plan, conservative
    out.append({
        "provider": "anthropic-sub",
        "label": "Claude Max · 7d (karpathy share)",
        "used_str": f"{cl7d['tokens']/1000:.0f}k tok",
        "cap_str": f"~{CLAUDE_WEEKLY_TOKENS/1_000_000:.0f}M / 7d",
        "ratio": min(1.0, cl7d["tokens"] / CLAUDE_WEEKLY_TOKENS),
        "reset_in": _resets_in(cl7d["oldest"], 24 * 7),
    })

    # ChatGPT Plus — 3h rolling, ~80 GPT-5 msg / 3h (OpenAI public docs)
    ocp3 = _window_usage("openai-cli", 3)
    CHATGPT_3H_CAP = 80
    out.append({
        "provider": "openai-cli",
        "label": "ChatGPT Plus · 3h window (est)",
        "used_str": f"{ocp3['calls']} msg",
        "cap_str": f"~{CHATGPT_3H_CAP} / 3h",
        "ratio": min(1.0, ocp3["calls"] / CHATGPT_3H_CAP),
        "reset_in": _resets_in(ocp3["oldest"], 3),
    })

    # Gemini OAuth free — 24h rolling, ~1000 requests/day documented
    gc24 = _window_usage("google-cli", 24)
    GEMINI_24H_CAP = 1000
    out.append({
        "provider": "google-cli",
        "label": "Gemini CLI · 24h window (est)",
        "used_str": f"{gc24['calls']} req",
        "cap_str": f"~{GEMINI_24H_CAP} / 24h",
        "ratio": min(1.0, gc24["calls"] / GEMINI_24H_CAP),
        "reset_in": _resets_in(gc24["oldest"], 24),
    })

    # DeepSeek paid — 24h $ vs soft cap
    ds24 = _window_usage("deepseek", 24)
    out.append({
        "provider": "deepseek",
        "label": "DeepSeek API · 24h $",
        "used_str": f"${ds24['cost']:.4f}",
        "cap_str": "$1.00 (soft)",
        "ratio": min(1.0, ds24["cost"] / 1.00),
        "reset_in": _resets_in(ds24["oldest"], 24),
    })

    # OpenRouter paid — 24h $ vs soft cap
    or24 = _window_usage("openrouter", 24)
    out.append({
        "provider": "openrouter",
        "label": "OpenRouter · 24h $",
        "used_str": f"${or24['cost']:.4f}",
        "cap_str": "$1.00 (soft)",
        "ratio": min(1.0, or24["cost"] / 1.00),
        "reset_in": _resets_in(or24["oldest"], 24),
    })

    return out


def render_quota_bar(ratio: float, width: int = 20) -> str:
    """Markup-formatted progress bar string."""
    filled = int(ratio * width)
    if ratio > 0.85:
        col = "red"
    elif ratio > 0.6:
        col = "yellow"
    else:
        col = "green"
    bar = f"[{col}]" + "▮" * filled + "[/]" + "[dim]" + "▯" * (width - filled) + "[/]"
    pct = f"{int(ratio * 100):3d}%"
    return f"{bar} {pct}"


def fetch_cost_24h() -> dict:
    return telemetry.usage_24h()


def fetch_daemon_status() -> dict:
    """Most-recent master tick + whether timer enabled."""
    with db.conn() as c:
        row = c.execute(
            "SELECT last_tick_at, tick_count FROM agent_state WHERE agent_id = 'master'"
        ).fetchone()
    last = row["last_tick_at"] if row else None
    count = row["tick_count"] if row else 0

    # systemd timer state — best effort
    timer = "unknown"
    try:
        import subprocess
        out = subprocess.run(
            ["systemctl", "--user", "is-active", "karpathy-tick.timer"],
            capture_output=True, text=True, timeout=1,
        ).stdout.strip()
        timer = out or "unknown"
    except Exception:
        pass

    d = _iso_to_dt(last)
    if d is None:
        state = "never"
    else:
        now = dt.datetime.now(dt.UTC)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.UTC)
        mins = (now - d).total_seconds() / 60
        if mins < 7:
            state = "up"
        elif mins < 30:
            state = "stale"
        else:
            state = "down"

    return {
        "last_tick_at": last,
        "tick_count": count,
        "timer": timer,
        "state": state,
        "ago": _ago_text(last),
    }


def fetch_live_activity() -> str:
    """One-line description of the most recent system activity."""
    with db.conn() as c:
        ev = c.execute(
            "SELECT kind, goal_key, packet_id, ts FROM events "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if ev is None:
        return "idle — no events yet"
    label = ev["kind"]
    ago = _ago_text(ev["ts"])
    tail = ev["goal_key"] or ev["packet_id"] or ""
    if tail:
        return f"{label} · {tail[:32]} · {ago}"
    return f"{label} · {ago}"


# ─── Splash screen ─────────────────────────────────────────────────────
LOGO = r"""
    __                              __  __
   / /______ __________  ____ _____/ /_/ /_  __  __
  / //_/ __ `/ ___/ __ \/ __ `/ __  / __ \/ / / /
 / ,< / /_/ / /  / /_/ / /_/ / /_/ / / / / /_/ /
/_/|_|\__,_/_/  / .___/\__,_/\__,_/_/ /_/\__, /
               /_/                      /____/
"""


class SplashScreen(Screen):
    """Brief startup splash — version + tagline. Press any key to dismiss."""

    BINDINGS = [Binding("any", "dismiss_splash", "continue", show=False)]
    CSS = """
    SplashScreen { align: center middle; background: $background; }
    #splash-logo { color: $accent; text-align: center; }
    #splash-tag  { color: $text-muted; text-align: center; margin-top: 1; }
    #splash-hint { color: $text-muted 50%; text-align: center; margin-top: 3; }
    """

    def compose(self) -> ComposeResult:
        yield Vertical(
            Static(LOGO, id="splash-logo"),
            Static("personal living AI agent  ·  v0.0.1", id="splash-tag"),
            Static("press any key to continue …", id="splash-hint"),
        )

    def on_mount(self):
        self.set_timer(2.5, self.dismiss)

    def on_key(self, event):
        self.dismiss()

    def dismiss(self, *args):
        self.app.pop_screen()


# ─── Widgets ───────────────────────────────────────────────────────────
class CostMeter(Static):
    spent = reactive(0.0)
    calls = reactive(0)
    cap = reactive(1.00)

    def on_mount(self):
        self.refresh_data()
        self.set_interval(5.0, self.refresh_data)

    def refresh_data(self):
        from karpathy.core import cost_guard
        u = fetch_cost_24h()
        self.spent = float(u.get("cost", 0.0) or 0.0)
        self.calls = int(u.get("calls", 0) or 0)
        self.cap = cost_guard.cap_usd()

    def render(self):
        cap = self.cap or 1.0
        ratio = min(1.0, self.spent / cap)
        bars = int(ratio * 10)
        over = self.spent > cap
        bar_col = "red" if over else ("yellow" if ratio > 0.7 else "green")
        meter = f"[{bar_col}]" + "▮" * bars + "[/]" + "[dim]" + "▯" * (10 - bars) + "[/]"
        spent_col = "red" if over else "white"
        tail = "  [red bold]CAP HIT — tick is no-op[/]" if over else ""
        return (f"[dim]cost 24h[/]  {meter}  "
                f"[{spent_col} b]${self.spent:.3f}[/]/${cap:.2f}  "
                f"[dim]· {self.calls} calls[/]{tail}")


class LiveBadge(Static):
    dot_idx = reactive(0)
    activity = reactive("loading …")
    thinking = reactive(False)

    def on_mount(self):
        self.refresh_activity()
        self.set_interval(0.5, self._tick_dot)
        self.set_interval(5.0, self.refresh_activity)

    def _tick_dot(self):
        self.dot_idx = (self.dot_idx + 1) % 4

    def refresh_activity(self):
        try:
            self.activity = fetch_live_activity()
        except Exception as e:
            self.activity = f"err: {e}"

    def render(self):
        dots = "." * self.dot_idx + " " * (3 - self.dot_idx)
        if self.thinking:
            return (f"[yellow]●[/] [italic yellow]chat: council düşünüyor"
                    f"[/italic yellow]{dots}  [dim]· {self.activity}[/]")
        return f"[green]●[/] [italic]{self.activity}[/italic]{dots}"


class DaemonStatus(Static):
    state = reactive("loading")
    ago = reactive("—")
    timer = reactive("unknown")
    tick_count = reactive(0)

    def on_mount(self):
        self.refresh_data()
        self.set_interval(10.0, self.refresh_data)

    def refresh_data(self):
        s = fetch_daemon_status()
        self.state = s["state"]
        self.ago = s["ago"]
        self.timer = s["timer"]
        self.tick_count = s["tick_count"]

    def render(self):
        dot = {
            "up": "[green]●[/]",
            "stale": "[yellow]●[/]",
            "down": "[red]●[/]",
            "never": "[red]○[/]",
            "loading": "[dim]○[/]",
        }.get(self.state, "[dim]○[/]")
        timer_hint = ""
        if self.timer == "inactive":
            timer_hint = "  [yellow](timer disabled — run karpathy-tick-install)[/]"
        elif self.timer == "active":
            timer_hint = "  [dim](timer active)[/]"
        return (f"{dot} master [b]{self.state}[/]  "
                f"[dim]son tick {self.ago} önce · "
                f"{self.tick_count} tick[/]{timer_hint}")


class GoalDetailScreen(ModalScreen):
    """Modal — opens when user hits Enter on a Goals row. Shows packets +
    recent findings + scoped chat with the goal's director."""

    BINDINGS = [
        Binding("escape", "close_modal", "Close", priority=True, show=True),
        Binding("q", "close_modal", "Close", priority=True),
        Binding("ctrl+w", "close_modal", "Close", priority=True),
        Binding("ctrl+1", "show_modal_tab('chat')", "Chat", priority=True),
        Binding("ctrl+2", "show_modal_tab('findings')", "Findings", priority=True),
        Binding("ctrl+3", "show_modal_tab('packets')", "Packets", priority=True),
    ]

    def action_show_modal_tab(self, tab_id: str) -> None:
        # Move focus off chat input so subsequent plain keys (1/2/3/q/esc) work.
        self.app.set_focus(None)
        try:
            self.query_one("#goal-tabs", TabbedContent).active = tab_id
        except Exception:
            pass

    # Plain digit fallback — only fires when chat input is NOT focused.
    def key_1(self) -> None:
        if not isinstance(self.app.focused, Input):
            self.action_show_modal_tab("chat")

    def key_2(self) -> None:
        if not isinstance(self.app.focused, Input):
            self.action_show_modal_tab("findings")

    def key_3(self) -> None:
        if not isinstance(self.app.focused, Input):
            self.action_show_modal_tab("packets")

    def action_close_modal(self) -> None:
        self.app.pop_screen()

    def key_escape(self) -> None:
        self.app.pop_screen()

    def key_q(self) -> None:
        # If input has focus, q would type 'q' — skip in that case.
        if isinstance(self.app.focused, Input):
            return
        self.app.pop_screen()

    def on_key(self, event) -> None:
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            self.app.pop_screen()

    CSS = """
    GoalDetailScreen { align: center middle; }
    #goal-modal {
        width: 92%;
        height: 92%;
        background: $surface;
        border: thick $accent;
        padding: 1 2;
    }
    #goal-modal-title {
        height: 2;
        color: $accent;
        text-style: bold;
    }
    #goal-modal-stats {
        height: 1;
        color: $text-muted;
    }
    #goal-modal-hint {
        height: 1;
        color: $text-muted 60%;
        margin-bottom: 1;
    }
    #goal-tabs { height: 1fr; }
    #goal-tabs Tab.-active { color: $accent; border-bottom: thick $accent; }

    #goal-chat-log {
        height: 1fr;
        border: tall $surface-lighten-1;
        background: $boost-darken-1;
        padding: 1;
    }
    #goal-chat-input { margin: 1 0 0 0; }

    #goal-findings {
        height: 1fr;
        border: tall $surface-lighten-1;
        padding: 1;
    }
    #goal-packets { height: 1fr; }
    """

    def __init__(self, goal_key: str):
        super().__init__()
        self.goal_key = goal_key
        self.chat_log_path = (
            Path.home() / "karpathy" / "goals" / goal_key
            / "transcripts" / "modal-chat.jsonl"
        )

    def _append_chat_turn(self, role: str, content: str) -> None:
        """Persist one chat turn so modal reopen shows history."""
        import json as _json
        try:
            self.chat_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.chat_log_path, "a") as f:
                f.write(_json.dumps({
                    "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                    "role": role, "content": content,
                }) + "\n")
        except Exception:
            pass

    def _load_chat_history(self, limit: int = 20) -> list[dict]:
        """Return last N chat turns from disk."""
        import json as _json
        if not self.chat_log_path.exists():
            return []
        try:
            lines = self.chat_log_path.read_text().strip().splitlines()
        except Exception:
            return []
        turns = []
        for ln in lines[-limit:]:
            try:
                turns.append(_json.loads(ln))
            except _json.JSONDecodeError:
                continue
        return turns

    def compose(self) -> ComposeResult:
        from karpathy.core import db
        with db.conn() as c:
            g = c.execute(
                "SELECT key, title, template, urgency, status FROM goals WHERE key=?",
                (self.goal_key,)
            ).fetchone()
            counts = c.execute(
                "SELECT status, COUNT(*) AS n FROM packets WHERE goal_key=? GROUP BY status",
                (self.goal_key,)
            ).fetchall()
            packets = c.execute(
                "SELECT id, type, title, status, updated_at FROM packets "
                "WHERE goal_key=? ORDER BY updated_at DESC LIMIT 20",
                (self.goal_key,)
            ).fetchall()
            findings = c.execute(
                "SELECT p.id, p.title, p.updated_at, f.content_path "
                "FROM packets p JOIN findings f ON f.packet_id=p.id "
                "WHERE p.goal_key=? AND f.role='primary' "
                "ORDER BY p.updated_at DESC LIMIT 5",
                (self.goal_key,)
            ).fetchall()

        title = g["title"] if g else self.goal_key
        cnt_map = {r["status"]: r["n"] for r in counts}
        stats = (
            f"verified [green]{cnt_map.get('verified', 0)}[/]  "
            f"pending [yellow]{cnt_map.get('pending', 0)}[/]  "
            f"deferred [magenta]{cnt_map.get('deferred', 0)}[/]  "
            f"failed [red]{cnt_map.get('failed', 0)}[/]  "
            f"archived [dim]{cnt_map.get('archived', 0)}[/]"
        )

        with Vertical(id="goal-modal"):
            yield Static(f"📋 {title}", id="goal-modal-title")
            yield Static(stats, id="goal-modal-stats")
            yield Static(
                "[dim][b]Q[/b] or Esc to close · "
                "[b]Ctrl+1/2/3[/b] tabs · "
                "Chat: Enter to send[/]",
                id="goal-modal-hint",
            )

            with TabbedContent(initial="chat", id="goal-tabs"):
                with TabPane("💬 Chat  [Ctrl+1]", id="chat"):
                    yield RichLog(highlight=True, markup=True, wrap=True,
                                  id="goal-chat-log")
                    yield Input(
                        placeholder="bu goal hakkında soru / yorum / pivot…",
                        id="goal-chat-input",
                    )
                with TabPane("🔍 Findings  [Ctrl+2]", id="findings"):
                    yield RichLog(highlight=True, markup=True, wrap=True,
                                  id="goal-findings")
                with TabPane("📦 Packets  [Ctrl+3]", id="packets"):
                    yield DataTable(cursor_type="row", id="goal-packets")

        self._findings = findings
        self._packets = packets

    def on_mount(self):
        # Welcome message + load any prior chat history
        chat_log = self.query_one("#goal-chat-log", RichLog)
        verified_count = sum(1 for p in self._packets if p["status"] == "verified")
        history = self._load_chat_history()
        if history:
            chat_log.write(
                f"[dim italic]🎯 {len(history)} önceki mesaj yüklendi · "
                f"acceptance criteria + son {min(3, len(self._findings))} finding "
                f"({verified_count} verified) context'inde cevap veriyor[/]"
            )
            chat_log.write("")
            for turn in history:
                hm = turn.get("ts", "")[11:16]
                role = turn.get("role", "?")
                content = turn.get("content", "")
                color = "cyan" if role == "alperen" else "green"
                chat_log.write(f"[dim]{hm}[/]  [{color}]{role}[/]:")
                for line in content.splitlines() or [""]:
                    chat_log.write(line)
                chat_log.write("")
        else:
            chat_log.write(
                f"[dim italic]🎯 Bu goal'un director'ı ile konuşuyorsun. "
                f"Acceptance criteria + son {min(3, len(self._findings))} verified "
                f"finding ({verified_count} total) context'inde cevap veriyor. "
                f"Sohbet kaydedilir — modal'ı kapatıp geri gelirsen geçmiş burada.[/]"
            )
            chat_log.write(
                "[dim italic]Örnek sorular: 'nasıl gidiyor?' · "
                "'şu vektörü kıyasla' · 'kill criteria'ya yaklaştık mı?' · "
                "'pivot ediyim mi?'[/]"
            )
            chat_log.write("")

        # Findings tab
        log = self.query_one("#goal-findings", RichLog)
        if not self._findings:
            log.write("[dim italic]Henüz finding yok — daemon tick'lerini bekle.[/]")
        for f in self._findings:
            try:
                body = Path(f["content_path"]).read_text()
            except Exception:
                body = ""
            sep = body.find("\n---\n")
            if sep > 0:
                body = body[sep + 5:]
            lines = [ln for ln in body.splitlines() if ln.strip()]
            while lines and lines[0].lstrip().startswith("#"):
                lines.pop(0)
            tldr = " ".join(" ".join(lines).split())[:300]
            log.write(f"[b cyan]▸ {f['title']}[/]  [dim]{f['updated_at'][:16]}[/]")
            log.write(f"  {tldr}")
            log.write(f"  [dim]→ {f['content_path'].replace('<home>', '~')}[/]")
            log.write("")

        # Packets table
        t = self.query_one("#goal-packets", DataTable)
        t.add_columns("id", "type", "status", "title", "updated")
        for p in self._packets:
            status_col = {
                "verified": "[green]verified[/]", "pending": "[yellow]pending[/]",
                "running": "[cyan]running[/]", "deferred": "[magenta]deferred[/]",
                "failed": "[red]failed[/]", "archived": "[dim]archived[/]",
            }.get(p["status"], p["status"])
            t.add_row(
                p["id"][-12:], p["type"], status_col,
                p["title"][:60], _ago_text(p["updated_at"])
            )

        # Auto-focus the chat input — chat is the primary interaction. Esc
        # is handled at screen level via on_key, so input-swallowed Esc is OK.
        try:
            self.set_focus(self.query_one("#goal-chat-input", Input))
        except Exception:
            pass

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "goal-chat-input":
            return
        q = (event.value or "").strip()
        if not q:
            return
        event.input.value = ""
        log = self.query_one("#goal-chat-log", RichLog)
        now_hm = dt.datetime.now().strftime("%H:%M")
        log.write(f"[dim]{now_hm}[/]  [cyan]alperen[/]: {q}")
        log.write("[dim italic]düşünüyor…[/]")
        self._append_chat_turn("alperen", q)
        self._ask_director(q)

    @work(exclusive=False)
    async def _ask_director(self, question: str) -> None:
        try:
            from karpathy.brains.factory import build_default_router, default_council
            from karpathy.core.user_context import goal_context_block
            router, _ = build_default_router()
            council = default_council(
                router,
                transcripts_dir=Path.home() / "karpathy" / "goals" / self.goal_key / "transcripts",
            )
            scoped_question = (
                f"{goal_context_block(self.goal_key)}\n\n"
                f"You are this goal's director. Alperen is asking about the goal "
                f"above. Answer using the goal's findings + state — not generic "
                f"advice. If something is broken or off-track, say so directly. "
                f"If you'd recommend pivoting / killing / re-scoping the goal, "
                f"say that too.\n\nAlperen: {question}"
            )
            result = await council.ask(question=scoped_question, agent=f"tui-goal:{self.goal_key}")
            reply = result.final or "(no reply)"
            meta = f"[dim]${result.cost_usd_total:.4f} · {result.elapsed_sec:.1f}s · {result.chairman_real_provider}:{result.chairman_real_model}[/]"
        except Exception as e:
            reply = f"[red]error:[/] {e}"
            meta = ""

        # Persist director reply regardless of whether modal still open.
        self._append_chat_turn("director", reply)
        try:
            log = self.query_one("#goal-chat-log", RichLog)
        except Exception:
            return
        now_hm = dt.datetime.now().strftime("%H:%M")
        log.write(f"[dim]{now_hm}[/]  [green]director[/]:")
        for line in reply.splitlines() or [""]:
            log.write(line)
        if meta:
            log.write(meta)
        log.write("")


class ThoughtCard(Static):
    def __init__(self, thought: dict):
        super().__init__()
        self.thought = thought
        self.add_class(f"prio-{thought.get('priority', 'low')}")

    def render(self):
        t = self.thought
        prio = t.get("priority", "low")
        dot = PRIO_DOT.get(prio, "·")
        col = PRIO_COL.get(prio, "dim")
        head = (
            f"[{col}]{dot}[/]  "
            f"[b]{_ago_text(t.get('ts'))}[/]  "
            f"[cyan]{t.get('source', '?')}[/]  "
            f"[dim]{t.get('kind', '')}[/]  "
            f"[dim]({t.get('status', '?')})[/]"
        )
        title = t.get("title", "")
        body = (t.get("body") or "").strip()
        if len(body) > 280:
            body = body[:277] + "…"
        return f"{head}\n[b]{title}[/b]\n[dim]{body}[/dim]"


# ─── Main app ──────────────────────────────────────────────────────────
class KarpathyApp(App):
    """Personal living AI agent — Textual TUI."""

    TITLE = "karpathy"
    SUB_TITLE = "personal living AI agent · v0.0.1"

    CSS = """
    Screen { background: $background; }
    #topbar {
        height: 3;
        padding: 0 2;
        background: $boost;
        border-bottom: solid $primary 50%;
    }
    CostMeter { width: 55; content-align: left middle; height: 3; }
    LiveBadge { width: 1fr; content-align: right middle; height: 3; }

    #tabs { height: 1fr; }
    TabbedContent { background: $background; }
    Tabs > #tabs-list {
        background: $boost;
        border-bottom: solid $primary 30%;
    }
    Tab {
        padding: 1 3;
        color: $text-muted;
    }
    Tab.-active {
        color: $background;
        background: $accent;
        text-style: bold;
        border-bottom: thick $accent;
    }

    #inbox-feed { height: 1fr; padding: 1 2; }
    #inbox-empty  { padding: 2 4; color: $text-muted; }

    ThoughtCard {
        height: auto;
        padding: 1 2;
        margin: 1 2 0 2;
        border: tall $surface;
        background: $boost-darken-1;
    }
    ThoughtCard.prio-high { border-left: outer $error; }
    ThoughtCard.prio-med  { border-left: outer $warning; }
    ThoughtCard.prio-low  { border-left: outer $surface-lighten-2; }

    DataTable { margin: 1 2; }
    DataTable > .datatable--header { background: $boost; color: $text-muted; }

    #telemetry-quota {
        height: auto;
        padding: 1 2;
        background: $boost-darken-1;
        border-bottom: solid $primary 30%;
    }

    #chat-history { height: 1fr; margin: 1 2; padding: 1 2;
                    border: tall $surface; background: $boost-darken-1; }
    #chat-input { margin: 0 2 1 2; }

    #footer-bar {
        dock: bottom;
        height: 1;
        background: $boost;
        padding: 0 2;
    }
    DaemonStatus { content-align: left middle; width: 1fr; }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+1", "show_tab('inbox')", "Inbox", priority=True),
        Binding("ctrl+2", "show_tab('goals')", "Goals", priority=True),
        Binding("ctrl+3", "show_tab('chat')", "Chat", priority=True),
        Binding("ctrl+4", "show_tab('telemetry')", "Telemetry", priority=True),
        # Also bind plain 1/2/3/4/r/q — work when input not focused (Footer hints)
        Binding("1", "show_tab('inbox')", "Inbox", show=True),
        Binding("2", "show_tab('goals')", "Goals", show=True),
        Binding("3", "show_tab('chat')", "Chat", show=True),
        Binding("4", "show_tab('telemetry')", "Telemetry", show=True),
        Binding("r", "refresh_now", "Refresh", show=True),
        Binding("f", "focus_selected_goal", "Focus goal", show=True),
        Binding("escape", "blur_input", "Unfocus", priority=True),
        Binding("q", "quit", "Quit"),
        Binding("f11", "toggle_fullscreen", "Fullscreen", show=False),
    ]

    def on_mount(self):
        if not self.is_test_mode:
            self.push_screen(SplashScreen())
        self.refresh_all()
        self.set_interval(3.0, self.refresh_all)

    @property
    def is_test_mode(self) -> bool:
        return os.environ.get("KARPATHY_NO_SPLASH") == "1"

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="topbar"):
            yield CostMeter()
            yield LiveBadge()
        with TabbedContent(initial="inbox", id="tabs"):
            with TabPane("Inbox  [1]", id="inbox"):
                yield RichLog(highlight=True, markup=True, wrap=True,
                              id="inbox-feed")
            with TabPane("Goals  [2]", id="goals"):
                yield self._build_goals_table()
            with TabPane("Chat  [3]", id="chat"):
                yield self._build_chat()
            with TabPane("Telemetry  [4]", id="telemetry"):
                yield self._build_telemetry()
        yield Horizontal(DaemonStatus(), id="footer-bar")
        yield Footer()

    # ─── builders ──────────────────────────────────────────────────────
    def _build_goals_table(self) -> Widget:
        table = DataTable(cursor_type="row", id="goals-table")
        table.add_columns("key", "template", "status", "urgency", "open", "updated")
        # row_keys → goal_key, used by on_data_table_row_selected
        self._goals_row_keys: dict = {}
        return table

    def _build_chat(self) -> Widget:
        history = RichLog(highlight=True, markup=True, wrap=True, id="chat-history")
        inp = Input(placeholder="karpathy'e bir şey sor veya goal tarif et…",
                    id="chat-input")
        return Vertical(history, inp)

    def _build_telemetry(self) -> Widget:
        quota_panel = Static("", id="telemetry-quota", markup=True)
        table = DataTable(cursor_type="row", id="telemetry-table")
        table.add_columns("provider", "model", "calls", "cost", "avg ms", "tier")
        empty = Static("", id="telemetry-empty")
        return Vertical(quota_panel, table, empty)

    # ─── refresh ───────────────────────────────────────────────────────
    def refresh_all(self):
        try:
            self._refresh_inbox()
        except Exception as e:
            self.log(f"inbox refresh failed: {e}")
        try:
            self._refresh_goals()
        except Exception as e:
            self.log(f"goals refresh failed: {e}")
        try:
            self._refresh_telemetry()
        except Exception as e:
            self.log(f"telemetry refresh failed: {e}")

    def _refresh_inbox(self):
        try:
            log = self.query_one("#inbox-feed", RichLog)
        except Exception:
            return
        items = fetch_inbox_feed()
        # Cheap diff: if newest item ts unchanged, skip re-render
        cur_tag = items[0]["ts"] if items else ""
        if getattr(self, "_inbox_last_tag", None) == cur_tag and items:
            return
        self._inbox_last_tag = cur_tag

        log.clear()
        if not items:
            log.write("[dim italic]Henüz aktivite yok — daemon tick'lerini bekle.[/]")
            return

        log.write(f"[bold]🕐 Son {len(items)} aktivite[/]  [dim](yeniden en eskiye)[/]")
        log.write("")
        for it in items:
            ts_short = (it["ts"] or "")[5:16].replace("T", " ")
            goal_short = (it.get("goal_key") or "")[:36]
            if it["kind"] == "finding":
                # Extract TL;DR + critic notes from finding file
                tldr = ""
                critic_note = ""
                try:
                    body = Path(it["finding_path"]).read_text()
                    sep = body.find("\n---\n")
                    if sep > 0:
                        body = body[sep + 5:]
                    lines = [ln for ln in body.splitlines() if ln.strip()]
                    while lines and lines[0].lstrip().startswith("#"):
                        lines.pop(0)
                    tldr = " ".join(" ".join(lines).split())[:280]
                    # Extract any phrase mentioning critic / Devil's Advocate / corrected
                    full = " ".join(lines).lower()
                    for marker in ("critic", "devil's advocate", "corrected", "rebutted",
                                   "flagged", "challenged"):
                        idx = full.find(marker)
                        if idx > 0:
                            snippet = " ".join(" ".join(lines).split())[max(0, idx-40):idx+220]
                            critic_note = snippet
                            break
                except Exception:
                    tldr = "(reading failed)"
                log.write(
                    f"[dim]{ts_short}[/]  [green]✓ FINDING[/]  "
                    f"[b]{it['title']}[/]  [dim]· {goal_short}[/]"
                )
                log.write(f"  {tldr}")
                if critic_note:
                    log.write(f"  [yellow]🔥 critic:[/] [dim]{critic_note[:220]}[/]")
                log.write("")
            else:
                prio = it.get("priority", "med")
                col = {"high": "red", "med": "yellow", "low": "dim"}.get(prio, "dim")
                src = it.get("source", "?")
                kind = it.get("thought_kind", "")
                body = " ".join((it.get("body") or "").split())[:240]
                log.write(
                    f"[dim]{ts_short}[/]  [{col}]● {prio.upper()}[/]  "
                    f"[b]{it['title']}[/]  [dim]· {src} · {kind}[/]"
                )
                if body:
                    log.write(f"  [dim]{body}[/]")
                log.write("")

    def _refresh_goals(self):
        try:
            table = self.query_one("#goals-table", DataTable)
        except Exception:
            return
        rows = fetch_goals()
        table.clear()
        self._goals_row_keys = {}
        for r in rows:
            status_disp = r["status"]
            if status_disp == "active":
                status_disp = "[green]active[/]"
            elif status_disp == "paused":
                status_disp = "[yellow]paused[/]"
            elif status_disp == "done":
                status_disp = "[dim]done[/]"
            focus_prefix = "[yellow]★[/] " if r.get("is_focused") else "  "
            row_key = table.add_row(
                f"{focus_prefix}{r['key'][:38]}",
                r["template"],
                status_disp,
                r["urgency"],
                str(r["open_packets"]),
                _ago_text(r["updated_at"]),
            )
            self._goals_row_keys[row_key] = r["key"]

    def _refresh_telemetry(self):
        try:
            table = self.query_one("#telemetry-table", DataTable)
            empty = self.query_one("#telemetry-empty", Static)
            quota = self.query_one("#telemetry-quota", Static)
        except Exception:
            return

        # Quota panel: per-provider bars + 24h cost cap + critic activity
        try:
            from karpathy.core import cost_guard
            q_rows = fetch_quota_status()
            u24 = telemetry.usage_24h()
            cost_24h = float(u24.get("cost", 0.0) or 0.0)
            cap = cost_guard.cap_usd()
            ratio = min(1.0, cost_24h / cap)
            lines = [
                "[bold]💰 Cost & quota[/]  "
                f"[dim](updated {dt.datetime.now().strftime('%H:%M:%S')}  ·  "
                "sub windows = karpathy share only)[/]",
                "",
                f"  [bold]24h budget[/]     "
                f"{render_quota_bar(ratio, 24)}  "
                f"${cost_24h:.4f} / ${cap:.2f}",
                "",
            ]
            for q in q_rows:
                bar = render_quota_bar(q["ratio"], 24)
                lines.append(
                    f"  {q['label']:26}  {bar}  "
                    f"{q['used_str']:>11} / {q['cap_str']:<14}  "
                    f"[dim]resets {q['reset_in']}[/]"
                )
            lines.append("")
            # Critic / Devil's Advocate counter (24h)
            with db.conn() as c:
                cnt = c.execute(
                    "SELECT role, COUNT(*) AS n FROM telemetry "
                    "WHERE ts > datetime('now', '-24 hours') "
                    "  AND role IN ('council_critic','council_vote','council_chairman','council_triage') "
                    "GROUP BY role"
                ).fetchall()
            role_map = {r["role"]: r["n"] for r in cnt}
            lines.append(
                "[bold]🧠 Devil's Advocate (son 24h)[/]  "
                f"critic [b]{role_map.get('council_critic', 0)}[/]  ·  "
                f"vote [b]{role_map.get('council_vote', 0)}[/]  ·  "
                f"chairman [b]{role_map.get('council_chairman', 0)}[/]  ·  "
                f"triage [b]{role_map.get('council_triage', 0)}[/]"
            )
            quota.update("\n".join(lines))
        except Exception as e:
            quota.update(f"[red]quota render failed: {e}[/]")

        rows = fetch_providers_24h()
        table.clear()
        if not rows:
            empty.update(
                "[dim italic]\nson 24h içinde provider çağrısı yok. "
                "ideator/director tick'leriyle dolar.[/]"
            )
            return
        empty.update("")
        for r in rows:
            cost = r.get("cost") or 0.0
            calls = r.get("calls") or 0
            avg = r.get("avg_latency_ms") or 0
            table.add_row(
                r["provider"],
                (r.get("model") or "")[:32],
                str(calls),
                f"${float(cost):.4f}",
                f"{int(avg)}",
                r.get("tier", "?"),
            )

    # ─── actions ───────────────────────────────────────────────────────
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "goals-table":
            return
        goal_key = self._goals_row_keys.get(event.row_key)
        if goal_key:
            self.push_screen(GoalDetailScreen(goal_key))

    def action_show_tab(self, tab_id: str):
        # Move focus off any text input first so subsequent plain keys (1-4, r, q) work.
        self.set_focus(None)
        self.query_one(TabbedContent).active = tab_id

    def action_refresh_now(self):
        self.refresh_all()
        self.notify("refreshed", timeout=1.5)

    def action_focus_selected_goal(self):
        """On Goals tab: take the highlighted row's goal and focus it
        (pauses every other active goal so daemon hits only this one)."""
        try:
            tabs = self.query_one(TabbedContent)
            if tabs.active != "goals":
                self.notify("Goals tab'a geç (2) ve bir satır seç", timeout=2)
                return
            table = self.query_one("#goals-table", DataTable)
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            goal_key = self._goals_row_keys.get(row_key)
            if not goal_key:
                self.notify("önce bir satır seç", timeout=2)
                return
        except Exception as e:
            self.notify(f"focus error: {e}", timeout=3)
            return
        from karpathy.core import db
        ts = db.now()
        with db.conn() as c:
            c.execute("UPDATE goals SET status='paused', updated_at=? "
                      "WHERE status='active' AND key != ?", (ts, goal_key))
            c.execute("UPDATE goals SET status='active', updated_at=? WHERE key=?",
                      (ts, goal_key))
            c.execute("UPDATE agent_state SET focus=?, updated_at=? "
                      "WHERE agent_id='master'", (goal_key, ts))
        self.notify(f"✓ focused: {goal_key[:50]}\ndiğer aktif goal'lar paused",
                    timeout=3, title="karpathy focus")
        self._refresh_goals()

    def action_blur_input(self):
        self.set_focus(None)

    def action_toggle_fullscreen(self):
        self.notify("F11 fullscreen is handled by the terminal emulator")

    # ─── chat handlers ────────────────────────────────────────────────
    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "chat-input":
            return
        q = (event.value or "").strip()
        if not q:
            return
        event.input.value = ""
        # Blur input so user can use 1/2/3/4/r to navigate while council thinks.
        self.set_focus(None)
        try:
            log = self.query_one("#chat-history", RichLog)
        except Exception:
            return
        now_hm = dt.datetime.now().strftime("%H:%M")
        log.write(f"[dim]{now_hm}[/]  [cyan]alperen[/]: {q}")
        log.write("[dim italic]karpathy düşünüyor… (başka tab'a geçebilirsin, "
                  "cevap geldiğinde topbar yeşilleşir)[/]")
        try:
            badge = self.query_one(LiveBadge)
            badge.thinking = True
        except Exception:
            pass
        self._ask_council(q)

    @work(exclusive=False)
    async def _ask_council(self, question: str) -> None:
        try:
            from karpathy.brains.factory import build_default_router, default_council
            router, _skipped = build_default_router()
            council = default_council(
                router,
                transcripts_dir=Path.home() / "karpathy" / "goals" / "_tui" / "transcripts",
            )
            result = await council.ask(question=question, agent="tui")
            reply = result.final or "(no reply)"
            meta = (f"[dim]triage={result.triage_tier} · "
                    f"${result.cost_usd_total:.4f} · "
                    f"{result.elapsed_sec:.1f}s · "
                    f"chairman={result.chairman_real_provider}:"
                    f"{result.chairman_real_model}[/]")
        except Exception as e:
            reply = f"[red]error:[/] {e}"
            meta = ""

        try:
            log = self.query_one("#chat-history", RichLog)
        except Exception:
            return
        now_hm = dt.datetime.now().strftime("%H:%M")
        log.write(f"[dim]{now_hm}[/]  [green]karpathy[/]:")
        for line in reply.splitlines() or [""]:
            log.write(line)
        if meta:
            log.write(meta)
        log.write("")
        try:
            badge = self.query_one(LiveBadge)
            badge.thinking = False
        except Exception:
            pass
        # Bell the user if they navigated away — Chat tab gets a notification
        try:
            tabs = self.query_one(TabbedContent)
            if tabs.active != "chat":
                self.notify("chat: cevap geldi", title="karpathy", timeout=4)
        except Exception:
            pass


def main():
    KarpathyApp().run()


if __name__ == "__main__":
    main()
