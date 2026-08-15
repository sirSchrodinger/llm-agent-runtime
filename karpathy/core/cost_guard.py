"""24h spend cap — soft-stops tick chain when budget exceeded.

Reads cap from KARPATHY_COST_CAP_USD env (default $1.00). Sums telemetry
cost over the trailing 24h; over the cap, the tick becomes a no-op and
emits a cost_throttle event so journalctl shows a loud alarm.

Subscription tokens are free at the margin but the price table still
imputes a USD value (for OpenAI/Anthropic-API equivalent comparison), so
this cap is conservative — real out-of-pocket is usually 30-50% of this.
"""
from __future__ import annotations

import os

from . import db, events, telemetry


def cap_usd() -> float:
    raw = os.environ.get("KARPATHY_COST_CAP_USD", "1.00")
    try:
        return float(raw)
    except ValueError:
        return 1.00


def check_24h_cap() -> tuple[bool, float, float]:
    """Returns (over_cap, current_24h_cost, cap)."""
    cap = cap_usd()
    cost = float(telemetry.usage_24h().get("cost", 0.0) or 0.0)
    return cost > cap, cost, cap


def emit_throttle_event(cost: float, cap: float) -> None:
    """One throttle event per breach window (avoid spam)."""
    with db.conn() as c:
        recent = c.execute(
            "SELECT 1 FROM events WHERE kind='cost_throttle' "
            "AND ts >= datetime('now', '-30 minutes') LIMIT 1"
        ).fetchone()
    if recent:
        return
    events.emit(
        "cost_throttle",
        payload={"cost_24h_usd": round(cost, 4), "cap_usd": cap},
    )
