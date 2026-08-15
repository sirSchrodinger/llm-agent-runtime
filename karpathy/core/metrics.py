"""karpathy self-metrics — time-series capture + SLO breach detection.

Snapshot every master tick (5 min). 22 derived metrics across 6 categories;
fan-out ~40-60 rows per snapshot via dimensions.

Public API:
    record(name, value, *, dimension, unit)        — single insert
    record_many(rows)                              — bulk
    snapshot()                                     — compute + insert all metrics
    series(name, hours, dimension)                 — [(ts, value), ...]
    last(name, dimension)                          — most recent value
    delta(name, hours, dimension)                  — now − past
    avg(name, hours, dimension)                    — mean
    evaluate_slos()                                — check SLOs, emit HIGH thoughts on breach

Failure semantics: every record/snapshot wrapped in try/except — metrics
must never break the agent. Snapshot return value is informational.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
from typing import Any, Iterable

from . import db


# ─── Write API ─────────────────────────────────────────────────────────────


def record(name: str, value: float, *,
           dimension: dict[str, Any] | None = None,
           unit: str = "count",
           ts: str | None = None) -> None:
    """Insert one metric row. Never raises (stderr on DB error)."""
    if value is None: return
    if isinstance(value, float) and math.isnan(value): return
    dim_json = json.dumps(dimension or {}, sort_keys=True, separators=(",", ":"))
    try:
        with db.conn() as c:
            c.execute(
                "INSERT INTO karpathy_metrics (ts, metric_name, dimension, value, unit) "
                "VALUES (?, ?, ?, ?, ?)",
                (ts or db.now(), name, dim_json, float(value), unit),
            )
    except Exception as e:
        print(f"[metrics] record({name}) failed: {e}", file=sys.stderr)


def record_many(rows: Iterable[tuple[str, float, dict | None, str]]) -> int:
    ts = db.now()
    payload = []
    for name, value, dim, unit in rows:
        if value is None: continue
        if isinstance(value, float) and math.isnan(value): continue
        payload.append((ts, name,
                        json.dumps(dim or {}, sort_keys=True, separators=(",", ":")),
                        float(value), unit))
    if not payload: return 0
    try:
        with db.conn() as c:
            c.executemany(
                "INSERT INTO karpathy_metrics (ts, metric_name, dimension, value, unit) "
                "VALUES (?, ?, ?, ?, ?)",
                payload,
            )
        return len(payload)
    except Exception as e:
        print(f"[metrics] record_many failed: {e}", file=sys.stderr)
        return 0


# ─── Snapshot — called every master tick ───────────────────────────────────


def snapshot() -> int:
    """Compute all derived metrics. Returns rows inserted."""
    rows: list[tuple[str, float, dict | None, str]] = []
    try:
        with db.conn() as c:
            rows.extend(_cost_metrics(c))
            rows.extend(_throughput_metrics(c))
            rows.extend(_latency_metrics(c))
            rows.extend(_reliability_metrics(c))
            rows.extend(_council_quality_metrics(c))
            rows.extend(_system_health_metrics(c))
        return record_many(rows)
    except Exception as e:
        print(f"[metrics] snapshot failed: {e}", file=sys.stderr)
        return 0


# ─── Metric computation helpers ────────────────────────────────────────────


def _cost_metrics(c) -> list[tuple]:
    out: list[tuple] = []
    # cost_burn_24h_usd — overall
    r = c.execute(
        "SELECT COALESCE(SUM(cost_usd),0) AS v FROM telemetry "
        "WHERE datetime(ts) > datetime('now','-24 hours')"
    ).fetchone()
    out.append(("cost_burn_24h_usd", r["v"], None, "usd"))
    # per-provider
    for r in c.execute(
        "SELECT provider, COALESCE(SUM(cost_usd),0) AS v FROM telemetry "
        "WHERE datetime(ts) > datetime('now','-24 hours') GROUP BY provider"
    ):
        out.append(("cost_burn_24h_usd", r["v"], {"provider": r["provider"]}, "usd"))

    # cost_burn_1h_usd
    r = c.execute(
        "SELECT COALESCE(SUM(cost_usd),0) AS v FROM telemetry "
        "WHERE datetime(ts) > datetime('now','-1 hour')"
    ).fetchone()
    out.append(("cost_burn_1h_usd", r["v"], None, "usd"))

    # cost_per_finding_24h_usd
    r = c.execute(
        "SELECT (SELECT COALESCE(SUM(cost_usd),0) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours')) AS s, "
        "       (SELECT COUNT(*) FROM findings "
        "        WHERE datetime(created_at) > datetime('now','-24 hours') "
        "          AND status='ok') AS n"
    ).fetchone()
    cpf = (r["s"] / r["n"]) if r["n"] else 0.0
    out.append(("cost_per_finding_24h_usd", cpf, None, "usd"))

    # cost_per_verified_packet_24h_usd
    r = c.execute(
        "SELECT (SELECT COALESCE(SUM(cost_usd),0) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours')) AS s, "
        "       (SELECT COUNT(*) FROM packets "
        "        WHERE status='verified' "
        "          AND datetime(updated_at) > datetime('now','-24 hours')) AS n"
    ).fetchone()
    cpv = (r["s"] / r["n"]) if r["n"] else 0.0
    out.append(("cost_per_verified_packet_24h_usd", cpv, None, "usd"))

    # subscription_share_24h
    r = c.execute(
        "SELECT (SELECT COUNT(*) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours')) AS t, "
        "       (SELECT COUNT(*) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours') "
        "          AND provider IN ('anthropic-sub','openai-cli','google-cli')) AS s"
    ).fetchone()
    share = (r["s"] / r["t"]) if r["t"] else 0.0
    out.append(("subscription_share_24h", share, None, "ratio"))
    return out


def _throughput_metrics(c) -> list[tuple]:
    out = []
    r = c.execute(
        "SELECT COUNT(*) AS n FROM packets WHERE status='verified' "
        "AND datetime(updated_at) > datetime('now','-24 hours')"
    ).fetchone()
    out.append(("packets_verified_per_hour", r["n"] / 24.0, None, "count"))

    r = c.execute(
        "SELECT COUNT(*) AS n FROM telemetry "
        "WHERE datetime(ts) > datetime('now','-24 hours') AND role LIKE 'council%'"
    ).fetchone()
    out.append(("council_calls_per_hour", r["n"] / 24.0, None, "count"))

    r = c.execute(
        "SELECT COUNT(*) AS n FROM events WHERE datetime(ts) > datetime('now','-1 hour')"
    ).fetchone()
    out.append(("events_emitted_per_hour", float(r["n"]), None, "count"))
    return out


def _latency_metrics(c) -> list[tuple]:
    out = []
    # per-role p50/p95 (council, primary, verify, moa)
    for role_prefix in ("council", "primary", "verify", "moa"):
        rows = [r["latency_ms"] for r in c.execute(
            "SELECT latency_ms FROM telemetry "
            "WHERE datetime(ts) > datetime('now','-24 hours') "
            "  AND role LIKE ? AND error IS NULL AND latency_ms > 0",
            (f"{role_prefix}%",)
        )]
        if not rows: continue
        rows.sort()
        p50 = rows[len(rows)//2] / 1000.0
        p95 = rows[int(len(rows)*0.95)] / 1000.0 if len(rows) > 1 else p50
        out.append(("council_latency_p50_seconds", p50, {"role": role_prefix}, "seconds"))
        out.append(("council_latency_p95_seconds", p95, {"role": role_prefix}, "seconds"))

    # latency by provider (p95)
    by_prov: dict[str, list[int]] = {}
    for r in c.execute(
        "SELECT provider, latency_ms FROM telemetry "
        "WHERE datetime(ts) > datetime('now','-24 hours') "
        "  AND error IS NULL AND latency_ms > 0"
    ):
        by_prov.setdefault(r["provider"], []).append(r["latency_ms"])
    for prov, vals in by_prov.items():
        vals.sort()
        p95 = vals[int(len(vals)*0.95)] / 1000.0 if len(vals) > 1 else vals[0]/1000.0
        out.append(("latency_p95_by_provider_seconds", p95, {"provider": prov}, "seconds"))

    # worker packet duration p50
    rows = [r["s"] for r in c.execute(
        "SELECT (julianday(updated_at)-julianday(created_at))*86400 AS s "
        "FROM packets WHERE status='verified' "
        "AND datetime(updated_at) > datetime('now','-24 hours') "
        "AND (julianday(updated_at)-julianday(created_at)) > 0"
    )]
    if rows:
        rows.sort()
        out.append(("worker_packet_duration_p50_seconds",
                    rows[len(rows)//2], None, "seconds"))
    return out


def _reliability_metrics(c) -> list[tuple]:
    out = []
    r = c.execute(
        "SELECT (SELECT COUNT(*) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours')) AS t, "
        "       (SELECT COUNT(*) FROM telemetry "
        "        WHERE datetime(ts) > datetime('now','-24 hours') "
        "          AND error IS NOT NULL) AS e"
    ).fetchone()
    fr = (r["e"] / r["t"]) if r["t"] else 0.0
    out.append(("failure_rate_24h", fr, None, "ratio"))

    r = c.execute(
        "SELECT SUM(CASE WHEN attempts>1 AND status='verified' THEN 1 ELSE 0 END) AS rec, "
        "       SUM(CASE WHEN attempts>1 THEN 1 ELSE 0 END) AS tot "
        "FROM packets WHERE datetime(updated_at) > datetime('now','-24 hours')"
    ).fetchone()
    rsr = ((r["rec"] or 0) / r["tot"]) if r["tot"] else 1.0
    out.append(("retry_success_rate_24h", rsr, None, "ratio"))

    r = c.execute(
        "SELECT COUNT(*) AS v FROM thoughts "
        "WHERE kind='stall' AND datetime(ts) > datetime('now','-24 hours')"
    ).fetchone()
    out.append(("stall_thoughts_24h", float(r["v"]), None, "count"))

    r = c.execute(
        "SELECT COUNT(*) AS v FROM packets WHERE status='failed' AND attempts >= 3"
    ).fetchone()
    out.append(("failed_packets_open", float(r["v"]), None, "count"))
    return out


def _council_quality_metrics(c) -> list[tuple]:
    out = []
    # family diversity (Shannon entropy)
    rows = list(c.execute(
        "SELECT CASE "
        "  WHEN provider IN ('anthropic-sub','anthropic') THEN 'anthropic' "
        "  WHEN provider IN ('openai-cli','openai') THEN 'openai' "
        "  WHEN provider IN ('google-cli','google') THEN 'google' "
        "  WHEN provider='deepseek' THEN 'deepseek' "
        "  WHEN provider='openrouter' THEN 'openrouter' "
        "  ELSE 'other' END AS family, COUNT(*) AS n "
        "FROM telemetry WHERE datetime(ts) > datetime('now','-24 hours') "
        "  AND role LIKE 'council%' AND error IS NULL GROUP BY family"
    ))
    total = sum(r["n"] for r in rows)
    if total > 0:
        entropy = -sum((r["n"]/total) * math.log2(r["n"]/total)
                       for r in rows if r["n"] > 0)
        out.append(("family_diversity_score", entropy, None, "bits"))

    # critic override count
    r = c.execute(
        "SELECT COUNT(*) AS v FROM master_decisions "
        "WHERE decision_type='council_chair' "
        "  AND reasoning LIKE '%chairman_override%yes%' "
        "  AND datetime(ts) > datetime('now','-24 hours')"
    ).fetchone()
    out.append(("critic_override_count_24h", float(r["v"]), None, "count"))

    # cross-model agreement proxy (avg %ok across multi-agent verify rounds)
    rows = list(c.execute(
        "WITH per_packet AS ("
        "  SELECT packet_id, COUNT(DISTINCT CASE WHEN status='ok' THEN agent END) AS oks, "
        "         COUNT(DISTINCT agent) AS total "
        "  FROM findings WHERE role IN ('verify','council') "
        "    AND datetime(created_at) > datetime('now','-24 hours') "
        "  GROUP BY packet_id HAVING total >= 2"
        ") SELECT AVG(CAST(oks AS REAL)/total) AS v FROM per_packet"
    ))
    if rows and rows[0]["v"] is not None:
        out.append(("cross_model_agreement_proxy_24h", rows[0]["v"], None, "ratio"))
    return out


def _system_health_metrics(c) -> list[tuple]:
    out = []
    for r in c.execute(
        "SELECT status, COUNT(*) AS v FROM packets "
        "WHERE status IN ('pending','running','deferred') GROUP BY status"
    ):
        out.append(("open_packet_count", float(r["v"]),
                    {"status": r["status"]}, "count"))

    r = c.execute(
        "SELECT COUNT(*) AS v FROM packets "
        "WHERE status='running' "
        "  AND datetime(updated_at) < datetime('now','-20 minutes')"
    ).fetchone()
    out.append(("running_over_20m_count", float(r["v"]), None, "count"))

    r = c.execute(
        "SELECT COUNT(*) AS v FROM events WHERE handled_at IS NULL"
    ).fetchone()
    out.append(("unhandled_events_count", float(r["v"]), None, "count"))
    return out


# ─── Query helpers ─────────────────────────────────────────────────────────


def series(name: str, hours: int = 24,
           dimension: dict | None = None) -> list[tuple[str, float]]:
    dim_json = json.dumps(dimension, sort_keys=True, separators=(",",":")) if dimension else None
    sql = ("SELECT ts, value FROM karpathy_metrics WHERE metric_name=? "
           "AND datetime(ts) > datetime('now',?) ")
    params: list = [name, f"-{hours} hours"]
    if dim_json is not None:
        sql += "AND dimension=? "
        params.append(dim_json)
    sql += "ORDER BY ts"
    with db.conn() as c:
        return [(r["ts"], r["value"]) for r in c.execute(sql, params)]


def last(name: str, dimension: dict | None = None) -> float | None:
    dim_json = json.dumps(dimension, sort_keys=True, separators=(",",":")) if dimension else None
    sql = "SELECT value FROM karpathy_metrics WHERE metric_name=? "
    params: list = [name]
    if dim_json is not None:
        sql += "AND dimension=? "
        params.append(dim_json)
    sql += "ORDER BY ts DESC LIMIT 1"
    with db.conn() as c:
        r = c.execute(sql, params).fetchone()
        return r["value"] if r else None


def delta(name: str, hours: int = 24,
          dimension: dict | None = None) -> float | None:
    s = series(name, hours=hours*2, dimension=dimension)
    if len(s) < 2: return None
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    past = next((v for ts, v in s if ts <= cutoff), None)
    if past is None: return None
    return s[-1][1] - past


def avg(name: str, hours: int = 24,
        dimension: dict | None = None) -> float | None:
    s = series(name, hours=hours, dimension=dimension)
    return (sum(v for _, v in s) / len(s)) if s else None


# ─── SLO definitions ───────────────────────────────────────────────────────


SLOS = [
    {"name": "cost_burn_24h",
     "metric": "cost_burn_24h_usd",
     "predicate": lambda v: v > 0.80,
     "severity": "high", "cooldown_h": 6,
     "title": "Cost breach: 24h burn ${v:.3f} > $0.80",
     "body": ("24h LLM cost has reached ${v:.3f} against $1.00 daily cap "
              "(80% threshold). Subscription-primary policy may be slipping. "
              "Paid providers auto-throttled at $1.00 via router pre-call gate.")},
    {"name": "family_diversity",
     "metric": "family_diversity_score",
     "predicate": lambda v: v < 0.40,
     "severity": "high", "cooldown_h": 12,
     "title": "Monoculture risk: family diversity {v:.2f} bits (<0.40)",
     "body": ("Council family entropy is {v:.2f} bits over last 24h. When one "
              "family dominates >85%, cross-model critique collapses. Check "
              "provider health + voter_providers config in factory.py.")},
    {"name": "retry_success_rate",
     "metric": "retry_success_rate_24h",
     "predicate": lambda v: v < 0.50,
     "severity": "med", "cooldown_h": 12,
     "title": "Retry tuning needed: success {v:.0%} < 50%",
     "body": ("Only {v:.0%} of retried packets eventually verified. "
              "_retry_transient_failures may be promoting genuinely-broken "
              "packets. Tighten markers or lower attempts cap.")},
    {"name": "failure_rate",
     "metric": "failure_rate_24h",
     "predicate": lambda v: v > 0.20,
     "severity": "high", "cooldown_h": 4,
     "title": "Failure-rate spike: {v:.0%} of LLM calls errored",
     "body": ("{v:.0%} of LLM calls in last 24h errored. Check failure_rate "
              "by provider dimension to isolate.")},
    {"name": "workers_wedged",
     "metric": "running_over_20m_count",
     "predicate": lambda v: v >= 2,
     "severity": "high", "cooldown_h": 2,
     "title": "Workers wedged: {v:.0f} packets running >20m",
     "body": ("{v:.0f} packets in 'running' state for >20min. Master auto-recovers "
              "on next tick; cluster of these = systemic issue.")},
    {"name": "throughput_collapse",
     "metric": "packets_verified_per_hour",
     "predicate": lambda v: v < 0.5,
     "severity": "med", "cooldown_h": 12,
     "title": "Throughput collapse: {v:.2f} verified/hour (<0.5)",
     "body": ("Verification rate dropped to {v:.2f}/hour. Director may be "
              "spawn-starved, or all goals are blocked/paused.")},
    {"name": "unhandled_events",
     "metric": "unhandled_events_count",
     "predicate": lambda v: v > 200,
     "severity": "med", "cooldown_h": 24,
     "title": "Event backlog: {v:.0f} unhandled events",
     "body": ("Events with handled_at=NULL count is {v:.0f}. Event reaper or "
              "handlers may be broken. Inspect by-kind breakdown.")},
]


def evaluate_slos() -> int:
    """Check all SLOs against latest values. Emit HIGH/MED thoughts on breach
    with per-SLO cooldown. Returns count of thoughts emitted."""
    n_emitted = 0
    ts = db.now()
    now_dt = dt.datetime.now(dt.UTC)
    for slo in SLOS:
        v = last(slo["metric"])
        if v is None: continue
        try:
            breached = slo["predicate"](v)
        except Exception:
            continue

        with db.conn() as c:
            state = c.execute(
                "SELECT * FROM karpathy_slo_state WHERE slo_name=?",
                (slo["name"],)
            ).fetchone()

            if breached:
                # Cooldown check
                emit = True
                if state and state["last_breach_ts"]:
                    last_breach_dt = dt.datetime.fromisoformat(state["last_breach_ts"])
                    if last_breach_dt.tzinfo is None:
                        last_breach_dt = last_breach_dt.replace(tzinfo=dt.UTC)
                    if (now_dt - last_breach_dt).total_seconds() < slo["cooldown_h"] * 3600:
                        emit = False

                if emit:
                    title = slo["title"].format(v=v)
                    body = slo["body"].format(v=v)
                    cur = c.execute(
                        "INSERT INTO thoughts (ts, source, kind, priority, title, body, "
                        "status, surfaced_at) VALUES (?,?,'alert',?,?,?,'surfaced',?)",
                        (ts, f"metrics:slo:{slo['name']}", slo["severity"],
                         title, body, ts),
                    )
                    tid = cur.lastrowid
                    n_emitted += 1
                else:
                    tid = state["last_thought_id"] if state else None

                c.execute(
                    "INSERT INTO karpathy_slo_state "
                    "(slo_name, last_eval_ts, last_eval_value, last_breach_ts, "
                    " last_thought_id, breach_count_24h, healthy_since_ts) "
                    "VALUES (?,?,?,?,?,1,NULL) "
                    "ON CONFLICT(slo_name) DO UPDATE SET "
                    "  last_eval_ts=excluded.last_eval_ts, "
                    "  last_eval_value=excluded.last_eval_value, "
                    "  last_breach_ts=excluded.last_breach_ts, "
                    "  last_thought_id=COALESCE(excluded.last_thought_id, last_thought_id), "
                    "  breach_count_24h=breach_count_24h+1, "
                    "  healthy_since_ts=NULL",
                    (slo["name"], ts, v, ts, tid)
                )
            else:
                c.execute(
                    "INSERT INTO karpathy_slo_state "
                    "(slo_name, last_eval_ts, last_eval_value, healthy_since_ts) "
                    "VALUES (?,?,?,?) "
                    "ON CONFLICT(slo_name) DO UPDATE SET "
                    "  last_eval_ts=excluded.last_eval_ts, "
                    "  last_eval_value=excluded.last_eval_value, "
                    "  healthy_since_ts=COALESCE(karpathy_slo_state.healthy_since_ts,?)",
                    (slo["name"], ts, v, ts, ts)
                )
    return n_emitted
