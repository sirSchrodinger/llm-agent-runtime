-- Schema v2 — self-improve proposals
-- 22 May 2026: First consumer = agents/auditor.py + core/proposals.py
-- karpathy can analyze its own telemetry + code patterns, queue improvement
-- proposals; Alperen reviews + applies via `karpathy proposal apply <id>`.

CREATE TABLE IF NOT EXISTS proposals (
    id              TEXT PRIMARY KEY,
    audit_id        TEXT,                            -- groups proposals from one audit run
    title           TEXT NOT NULL,
    tier            TEXT NOT NULL CHECK (tier IN ('green','yellow','red')),
    target_path     TEXT NOT NULL,                   -- relative to karpathy repo root
    rationale       TEXT NOT NULL,                   -- why this improvement matters
    expected_impact TEXT,                            -- what changes for users / metrics
    diff_path       TEXT,                            -- relative path to .diff file once generated
    diff_lines      INTEGER,                         -- size of diff (for tier gating)
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','diff_ready','approved','applied',
                                      'rejected','failed','superseded')),
    notes           TEXT,                            -- free-form: error msgs, apply log
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    applied_at      TEXT,
    applied_commit  TEXT                             -- git sha if applied
);

CREATE INDEX IF NOT EXISTS proposals_status_idx ON proposals(status);
CREATE INDEX IF NOT EXISTS proposals_audit_idx ON proposals(audit_id);

INSERT INTO schema_version (version, applied_at)
VALUES (2, CURRENT_TIMESTAMP);
