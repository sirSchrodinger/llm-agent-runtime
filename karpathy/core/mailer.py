"""Resend email wrapper — lifted from papers-net pattern.

Reads shared Resend API key from <home>/warmap/.resend-key.
Default recipient <operator-email>. Never raises — failures
return {'ok': False, 'error': ...}.

Used by mailer_agent to push high-signal findings + alerts to Alperen's
inbox so karpathy can reach him even when TUI is closed.
"""
from __future__ import annotations

import base64
import json
import os
import urllib.request
import urllib.error
from pathlib import Path

DEFAULT_TO = os.environ.get("KARPATHY_MAIL_TO", "")
DEFAULT_FROM = "onboarding@resend.dev"
RESEND_KEY_PATHS = [
    Path("<home>/karpathy/.resend-key"),
    Path("<home>/warmap/.resend-key"),
    Path("<home>/papers-net/.resend-key"),
]
RESEND_URL = "https://api.resend.com/emails"


def _load_key() -> str | None:
    for p in RESEND_KEY_PATHS:
        if p.exists():
            try:
                return p.read_text().strip()
            except Exception:
                continue
    return os.environ.get("RESEND_API_KEY")


def send_email(
    subject: str,
    body_text: str,
    *,
    to: str | list[str] | None = None,
    body_html: str | None = None,
    sender: str | None = None,
    attachments: list[Path | str] | None = None,
) -> dict:
    """Send email via Resend. `attachments` is a list of file paths;
    each file is read, base64-encoded, and attached. Skip silently if a
    file is missing — never fail the email because of an attachment.
    """
    key = _load_key()
    if not key:
        return {"ok": False, "error": "no Resend API key found"}
    recipients = to or [DEFAULT_TO]
    if isinstance(recipients, str):
        recipients = [recipients]

    payload = {
        "from": sender or DEFAULT_FROM,
        "to": recipients,
        "subject": subject[:200],
        "text": body_text,
    }
    if body_html:
        payload["html"] = body_html
    if attachments:
        att = []
        for path in attachments:
            p = Path(path)
            if not p.exists():
                continue
            try:
                content_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                att.append({"filename": p.name, "content": content_b64})
            except Exception:
                continue
        if att:
            payload["attachments"] = att

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        RESEND_URL, data=data,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "karpathy/0.5",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            txt = resp.read().decode("utf-8")
            try:
                d = json.loads(txt)
            except Exception:
                d = {"raw": txt}
            return {"ok": True, "id": d.get("id"), "raw": d}
    except urllib.error.HTTPError as e:
        try:
            err = e.read().decode("utf-8")
        except Exception:
            err = str(e)
        return {"ok": False, "error": f"HTTP {e.code}: {err[:300]}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
