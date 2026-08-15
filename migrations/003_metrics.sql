-- Schema v3 — self-metrics time-series + SLO state.
-- 22 May 2026: First consumer = core/metrics.py + agents/master.py snapshot hook.
-- karpathy records 15-25 derived metrics every master tick (5min) so that
-- proposal impact attribution and SLO breach detection have a real time-series
-- to read instead of re-aggregating telemetry each time.

BEGIN;

CREATE TABLE IF NOT EXISTS karpathy_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT    NOT NULL,
    metric_name  TEXT    NOT NULL,
    dimension    TEXT    NOT NULL DEFAULT '{}',
    value        REAL    NOT NULL,
    unit         TEXT    NOT NULL DEFAULT 'count'
                 CHECK (unit IN ('usd','count','ratio','seconds','milliseconds',
                                 'tokens','bits','percent'))
);

CREATE INDEX IF NOT EXISTS idx_metrics_name_ts ON karpathy_metrics(metric_name, ts);
CREATE INDEX IF NOT EXISTS idx_metrics_ts ON karpathy_metrics(ts);

CREATE TABLE IF NOT EXISTS karpathy_slo_state (
    slo_name        TEXT PRIMARY KEY,
    last_eval_ts    TEXT NOT NULL,
    last_eval_value REAL,
    last_breach_ts  TEXT,
    last_thought_id INTEGER,
    breach_count_24h INTEGER NOT NULL DEFAULT 0,
    healthy_since_ts TEXT,
    notes           TEXT NOT NULL DEFAULT ''
);

INSERT INTO schema_version (version, applied_at)
VALUES (3, CURRENT_TIMESTAMP);

COMMIT;
