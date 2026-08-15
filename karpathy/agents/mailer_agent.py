"""Mailer agent — push high-signal findings + alerts to Alperen's inbox.

Runs after every tick. Decides whether to send an email based on:
  - New verified packet with chairman synthesis ≥800 chars since last email
  - OR new HIGH-priority thought surfaced since last email

Rate limits:
  - Min interval: 60 min between emails (configurable via env)
  - Daily cap: 6 emails / 24h

State stored in agent_state row 'mailer' (last_tick_at + notes JSON with
last_email_at and 24h_send_count).
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from ..core import db, mailer
from .base import BaseAgent

MIN_INTERVAL_MIN = 60
DAILY_CAP = 6
CHAIRMAN_MIN_CHARS = 800
EMAIL_BODY_CAP_CHARS = 5000
TLDR_MAX_CHARS = 350


def _read_finding(path_str: str) -> str:
    try:
        return Path(path_str).read_text()
    except Exception:
        return ""


def _extract_tldr(finding_text: str, max_chars: int = TLDR_MAX_CHARS) -> str:
    """First substantive paragraph after the metadata block, trimmed.

    Skips the '# title' line + frontmatter + first '---' separator.
    Then takes the first paragraph (text up to blank line) and caps at
    max_chars, breaking on sentence end if possible.
    """
    body = finding_text
    sep = body.find("\n---\n")
    if sep > 0:
        body = body[sep + 5:]
    body = body.strip()
    # Drop leading "# Header" lines (some chairman outputs have multiple)
    lines = body.splitlines()
    while lines and (lines[0].startswith("#") or not lines[0].strip()):
        lines.pop(0)
    body = "\n".join(lines).strip()
    # First paragraph
    para_end = body.find("\n\n")
    para = body if para_end == -1 else body[:para_end]
    para = " ".join(para.split())   # collapse whitespace
    if len(para) <= max_chars:
        return para
    # Trim at last sentence end before cap
    trunc = para[:max_chars]
    for stop in [". ", "? ", "! "]:
        idx = trunc.rfind(stop)
        if idx > max_chars // 2:
            return trunc[: idx + 1].strip() + " […]"
    return trunc.rstrip() + "…"


def _extract_critic_note(finding_text: str) -> str:
    """Pull a sentence-ish snippet around 'critic' / 'corrected' / 'flagged'."""
    full = " ".join(finding_text.split()).lower()
    for marker in ("critic", "devil's advocate", "corrected", "rebutted",
                   "flagged", "challenged"):
        idx = full.find(marker)
        if idx > 0:
            raw = " ".join(finding_text.split())
            snippet = raw[max(0, idx - 30): idx + 180]
            return snippet.strip()
    return ""


def _ago(ts: str) -> str:
    try:
        d = dt.datetime.fromisoformat(ts)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.UTC)
        sec = int((dt.datetime.now(dt.UTC) - d).total_seconds())
        if sec < 60:
            return f"{sec}sn önce"
        if sec < 3600:
            return f"{sec // 60}dk önce"
        if sec < 86400:
            h = sec // 3600
            m = (sec % 3600) // 60
            return f"{h}sa {m}dk önce" if m else f"{h}sa önce"
        return f"{sec // 86400}g önce"
    except Exception:
        return ts[:16]


def _running_snapshot() -> dict:
    """Şu an ne çalışıyor + sırada ne var → email'in 'Şu an' bölümü."""
    from ..core import db
    with db.conn() as c:
        running = c.execute(
            "SELECT p.id, p.title, p.goal_key, p.updated_at "
            "FROM packets p JOIN goals g ON g.key=p.goal_key "
            "WHERE p.status='running' AND g.status='active' "
            "ORDER BY p.updated_at DESC LIMIT 4"
        ).fetchall()
        pending = c.execute(
            "SELECT COUNT(*) AS n FROM packets p JOIN goals g ON g.key=p.goal_key "
            "WHERE p.status='pending' AND g.status='active'"
        ).fetchone()
        focused = c.execute(
            "SELECT g.key, g.title FROM goals g "
            "JOIN agent_state a ON a.agent_id='master' "
            "WHERE g.key = a.focus AND g.status='active'"
        ).fetchone()
    return {
        "running": [dict(r) for r in running],
        "pending_count": pending["n"] if pending else 0,
        "focused": dict(focused) if focused else None,
    }


class MailerAgent(BaseAgent):
    agent_id = "mailer"
    role = "mailer"

    def __init__(self, min_interval_min: int = MIN_INTERVAL_MIN,
                 daily_cap: int = DAILY_CAP):
        super().__init__()
        self.min_interval_min = min_interval_min
        self.daily_cap = daily_cap

    def _state_notes(self) -> dict:
        with db.conn() as c:
            row = c.execute(
                "SELECT notes FROM agent_state WHERE agent_id='mailer'"
            ).fetchone()
        if not row or not row["notes"]:
            return {}
        try:
            return json.loads(row["notes"])
        except json.JSONDecodeError:
            return {}

    def _save_notes(self, notes: dict) -> None:
        ts = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        with db.conn() as c:
            c.execute(
                "INSERT INTO agent_state (agent_id, role, status, last_tick_at, "
                " tick_count, notes, updated_at) "
                "VALUES ('mailer', 'mailer', 'active', ?, 0, ?, ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET notes=excluded.notes, "
                " updated_at=excluded.updated_at",
                (ts, json.dumps(notes), ts),
            )

    async def _tick_impl(self) -> dict[str, Any]:
        notes = self._state_notes()
        last_email_at = notes.get("last_email_at")
        sends_24h = self._count_sends_24h(notes)

        now = dt.datetime.now(dt.UTC)

        # Min-interval check, but HIGH thoughts created since last email bypass it
        # (so stall/critical alerts surface promptly even if a digest just went out).
        if last_email_at:
            try:
                last = dt.datetime.fromisoformat(last_email_at)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=dt.UTC)
                seconds_since = (now - last).total_seconds()
                if seconds_since < self.min_interval_min * 60:
                    with db.conn() as c:
                        urgent = c.execute(
                            "SELECT 1 FROM thoughts WHERE priority='high' "
                            "AND status='surfaced' AND COALESCE(surfaced_at, ts) > ? "
                            "LIMIT 1",
                            (last_email_at,),
                        ).fetchone()
                    if not urgent:
                        return {"skipped": "rate_limit_min_interval",
                                "minutes_since_last": seconds_since / 60}
                    # else: fall through — HIGH alert overrides min-interval
            except ValueError:
                pass

        if sends_24h >= self.daily_cap:
            return {"skipped": "rate_limit_daily_cap", "sends_24h": sends_24h}

        since = last_email_at or (now - dt.timedelta(hours=12)).isoformat(timespec="seconds")

        # 1) Find new chairman-synthesized verified packets
        with db.conn() as c:
            verified_packets = c.execute(
                "SELECT p.id, p.goal_key, p.title, p.updated_at, "
                "       f.content_path AS finding_path, f.content_path "
                "FROM packets p "
                "JOIN findings f ON f.packet_id=p.id "
                "JOIN goals g ON g.key=p.goal_key "
                "WHERE p.status='verified' AND p.updated_at > ? "
                "  AND g.status='active' "
                "  AND f.role='primary' "
                "ORDER BY p.updated_at DESC LIMIT 8",
                (since,),
            ).fetchall()

            new_thoughts = c.execute(
                "SELECT id, ts, source, kind, priority, title, body "
                "FROM thoughts "
                "WHERE status='surfaced' AND priority='high' "
                "  AND COALESCE(surfaced_at, ts) > ? "
                "ORDER BY id DESC LIMIT 6",
                (since,),
            ).fetchall()

        # Filter packets by chairman synthesis length
        substantial_packets = []
        for p in verified_packets:
            text = _read_finding(p["finding_path"])
            if len(text) >= CHAIRMAN_MIN_CHARS:
                pd = dict(p)
                pd["_text"] = text
                substantial_packets.append(pd)

        thoughts = [dict(t) for t in new_thoughts]

        # 3) Find pending self-improve proposals (queued for Alperen review)
        with db.conn() as c:
            pending_proposals = c.execute(
                "SELECT id, tier, title, target_path, "
                "       CASE WHEN diff_path IS NOT NULL THEN 'diff_ready' "
                "            ELSE 'pending' END AS has_diff "
                "FROM proposals "
                "WHERE status IN ('pending','diff_ready') "
                "  AND created_at > ? "
                "ORDER BY created_at DESC LIMIT 6",
                (since,),
            ).fetchall()
        proposals_pending = [dict(p) for p in pending_proposals]

        if not substantial_packets and not thoughts and not proposals_pending:
            return {"skipped": "nothing_new",
                    "checked_packets": len(verified_packets),
                    "checked_thoughts": len(new_thoughts),
                    "checked_proposals": 0}

        # Compose email
        n_pkt = len(substantial_packets)
        n_th = len(thoughts)
        # Subject: human-readable, leads with the finding so scannable in inbox
        if substantial_packets:
            lead = substantial_packets[0]["title"][:65]
            tail = []
            if n_pkt > 1:
                tail.append(f"+ {n_pkt - 1} bulgu daha")
            if n_th:
                tail.append(f"{n_th} uyarı")
            tail_str = f" ({', '.join(tail)})" if tail else ""
            subject = f"🤖 karpathy · {lead}{tail_str}"
        else:
            subject = f"🤖 karpathy · {n_th} uyarı"

        # Narrative format — friend-update tone, not technical dump.
        ts_local = now.astimezone().strftime("%H:%M, %d %b %a")
        snap = _running_snapshot()
        body_parts: list[str] = [
            f"🌅  Selam Alperen — karpathy günlüğü · {ts_local}",
            "",
        ]

        # SECTION 1: Şu an ne çalışıyor (running snapshot)
        if snap["focused"]:
            body_parts.append(
                f"🎯 Şu an odaktayım: «{snap['focused']['title'][:80]}»"
            )
        if snap["running"]:
            body_parts.append(f"⚙️  Aktif {len(snap['running'])} packet üzerinde çalışıyorum:")
            for r in snap["running"]:
                body_parts.append(
                    f"   • {r['title'][:78]}  [dim]({_ago(r['updated_at'])} başladı)[/]"
                    .replace("[dim]", "").replace("[/]", "")  # strip rich markup for plain email
                )
        if snap["pending_count"]:
            body_parts.append(
                f"📋 Sırada {snap['pending_count']} packet daha — "
                "daemon her 5dk drain ediyor."
            )
        body_parts.append("")

        # SECTION 2: Son bitenler — narrative, not bullet dump
        if substantial_packets:
            body_parts.append(
                f"✅ Son {len(substantial_packets)} bulgu (yeniden eskiye):"
            )
            body_parts.append("")
            for i, p in enumerate(substantial_packets, 1):
                tldr = _extract_tldr(p["_text"])
                critic_note = _extract_critic_note(p["_text"])
                short_path = p["finding_path"].replace(
                    "<home>/karpathy/", "~/karpathy/"
                )
                body_parts.append(f"   {i}. {p['title']}")
                body_parts.append(f"      ⏱  {_ago(p['updated_at'])}")
                body_parts.append(f"      ▸  {tldr}")
                if critic_note:
                    body_parts.append(
                        f"      🔥 critic notu: {critic_note[:200]}"
                    )
                body_parts.append(f"      📄  {short_path}")
                body_parts.append("")

        # SECTION 3: Önemli uyarılar (sadece varsa)
        if thoughts:
            body_parts.append(f"⚠️  Dikkat etmen gereken {len(thoughts)} şey:")
            for t in thoughts:
                short = " ".join((t["body"] or "").split())[:160]
                body_parts.append(f"   • {t['title']}")
                if short:
                    body_parts.append(f"     {short}")
            body_parts.append("")

        # SECTION 3b: Self-improve proposals waiting for Alperen review
        if proposals_pending:
            tier_emoji = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
            body_parts.append(
                f"🛠   karpathy kendi koduna {len(proposals_pending)} iyileştirme önerdi "
                f"(senin onayını bekliyor):"
            )
            for pr in proposals_pending:
                em = tier_emoji.get(pr["tier"], "·")
                body_parts.append(
                    f"   {em} [{pr['id'][:8]}] {pr['title'][:65]}"
                )
                body_parts.append(f"      ▸ {pr['target_path']}  ({pr['has_diff']})")
            body_parts.append("")
            body_parts.append(
                "   Detay görmek için:  karpathy proposal show <id>"
            )
            body_parts.append(
                "   Uygulamak için:    karpathy proposal apply <id>  (test geçerse otomatik commit, fail = revert)"
            )
            body_parts.append("")

        # SECTION 4: Nasıl müdahale edersin
        body_parts.append("─" * 50)
        body_parts.append("💬 Konuşmak istersen:")
        body_parts.append("    cd ~/karpathy && uv run python -m karpathy.cli tui")
        body_parts.append("    → Tab 2 Goals → Enter ile aktif goal'a gir → Chat")
        body_parts.append("")
        body_parts.append("⏸  Durdurmak istersen:")
        body_parts.append("    systemctl --user stop karpathy-tick.timer")
        body_parts.append("")
        body_parts.append(
            "Bir dahaki güncelleme: substantif yeni bulgu olunca veya en geç 60dk sonra."
        )

        body_text = "\n".join(body_parts)
        # Hard cap email body size
        if len(body_text) > EMAIL_BODY_CAP_CHARS:
            keep = body_text[: EMAIL_BODY_CAP_CHARS - 200]
            body_text = keep.rstrip() + "\n\n[…digest truncated to keep email lean. " \
                "Open TUI for full state.]"

        # Attach status-snapshot PDF (best-effort — None if generation fails)
        attachments = []
        try:
            from ..core.report_pdf import generate_report_pdf
            pdf = generate_report_pdf()
            if pdf:
                attachments.append(pdf)
                self.log(f"PDF report attached: {pdf}")
        except Exception as e:
            self.log(f"PDF report skipped: {e}")

        result = mailer.send_email(subject, body_text, attachments=attachments or None)
        if result.get("ok"):
            notes["last_email_at"] = now.isoformat(timespec="seconds")
            sends_history = notes.get("sends_history", [])
            sends_history.append(now.isoformat(timespec="seconds"))
            # Keep last 24h
            cutoff = now - dt.timedelta(hours=24)
            notes["sends_history"] = [
                s for s in sends_history
                if dt.datetime.fromisoformat(s).replace(tzinfo=dt.UTC) > cutoff
            ]
            self._save_notes(notes)
            return {"sent": True, "subject": subject,
                    "packets": n_pkt, "thoughts": n_th,
                    "resend_id": result.get("id")}
        else:
            return {"sent": False, "error": result.get("error", "unknown")}

    def _count_sends_24h(self, notes: dict) -> int:
        history = notes.get("sends_history", [])
        if not history:
            return 0
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(hours=24)
        count = 0
        for s in history:
            try:
                d = dt.datetime.fromisoformat(s)
                if d.tzinfo is None:
                    d = d.replace(tzinfo=dt.UTC)
                if d > cutoff:
                    count += 1
            except ValueError:
                continue
        return count
