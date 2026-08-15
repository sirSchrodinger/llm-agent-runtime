-- karpathy schema v1 — 21 May 2026
-- Goal-centric general-task agent system. Replaces papers-net's paper-coupled schema.

BEGIN;

CREATE TABLE IF NOT EXISTS schema_version (
  version    INTEGER PRIMARY KEY,
  applied_at TEXT    NOT NULL
);

-- ─────────────────────────────────────────────────────────────────────
-- GOALS — top-level unit of work. Replaces papers-net's `papers` concept.
CREATE TABLE IF NOT EXISTS goals (
  key                  TEXT PRIMARY KEY,            -- kebab-case unique
  title                TEXT NOT NULL,               -- ≤80 char
  template             TEXT NOT NULL,               -- research|coding|investigation|routine|ops|meta
  status               TEXT NOT NULL DEFAULT 'active',  -- active|paused|done|blocked|abandoned
  urgency              TEXT NOT NULL DEFAULT 'drift',   -- now|this-week|drift
  acceptance_criteria  TEXT NOT NULL DEFAULT '',    -- newline-separated bullets
  intake_raw           TEXT NOT NULL DEFAULT '',    -- user's original NL
  notes                TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);
CREATE INDEX IF NOT EXISTS idx_goals_updated ON goals(updated_at);

-- ─────────────────────────────────────────────────────────────────────
-- PACKETS — decomposed sub-tasks per goal.
CREATE TABLE IF NOT EXISTS packets (
  id                TEXT PRIMARY KEY,                 -- <goal-key>-<short-uuid>
  goal_key          TEXT NOT NULL REFERENCES goals(key),
  type              TEXT NOT NULL,                    -- compute|literature|discussion|action|verify-cite|address-critic
  title             TEXT NOT NULL,
  body_path         TEXT NOT NULL,                    -- goals/<key>/packets/<id>.md
  assigned_to       TEXT NOT NULL DEFAULT '',         -- provider:model[,provider:model]
  verify_by         TEXT NOT NULL DEFAULT '',         -- cross-family
  depends_on        TEXT NOT NULL DEFAULT '',         -- comma packet ids
  status            TEXT NOT NULL DEFAULT 'pending',  -- pending|running|verified|failed|deferred|archived
  attempts          INTEGER NOT NULL DEFAULT 0,
  parent_packet_id  TEXT,
  spawned_by        TEXT NOT NULL DEFAULT '',         -- agent id
  notes             TEXT NOT NULL DEFAULT '',
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  archived_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_packets_goal ON packets(goal_key);
CREATE INDEX IF NOT EXISTS idx_packets_status ON packets(status);

-- ─────────────────────────────────────────────────────────────────────
-- FINDINGS — packet outputs (primary + verifier rounds).
CREATE TABLE IF NOT EXISTS findings (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  packet_id       TEXT NOT NULL REFERENCES packets(id),
  role            TEXT NOT NULL,             -- primary|verify|council|moa
  agent           TEXT NOT NULL,             -- provider:model
  target          TEXT NOT NULL DEFAULT '',  -- original assigned_to/verify_by entry
  content_path    TEXT NOT NULL,             -- goals/<key>/findings/<id>.md
  status          TEXT NOT NULL,             -- ok|conflict|partial|fail
  cost_usd        REAL NOT NULL DEFAULT 0,
  duration_sec    REAL NOT NULL DEFAULT 0,
  tokens_in       INTEGER NOT NULL DEFAULT 0,
  tokens_out      INTEGER NOT NULL DEFAULT 0,
  cache_hit_ratio REAL,
  created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_packet ON findings(packet_id);

-- ─────────────────────────────────────────────────────────────────────
-- EVENTS — async event bus persistent log.
CREATE TABLE IF NOT EXISTS events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  kind         TEXT NOT NULL,                    -- packet_pending|packet_verified|thought_emitted|...
  goal_key     TEXT,
  packet_id    TEXT,
  payload_json TEXT NOT NULL DEFAULT '{}',
  ts           TEXT NOT NULL,
  handled_at   TEXT,
  handler_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_unhandled ON events(handled_at) WHERE handled_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, ts);

-- ─────────────────────────────────────────────────────────────────────
-- MAILBOX — agent ↔ agent messages.
CREATE TABLE IF NOT EXISTS mailbox (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  from_agent TEXT NOT NULL,
  to_agent   TEXT NOT NULL,
  kind       TEXT NOT NULL,               -- attack|reply|assign|notice|query
  subject    TEXT NOT NULL,
  body       TEXT NOT NULL DEFAULT '',
  thread_id  TEXT,
  goal_key   TEXT,
  packet_id  TEXT,
  status     TEXT NOT NULL DEFAULT 'unread',  -- unread|read|archived
  ts         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mailbox_to ON mailbox(to_agent, status);
CREATE INDEX IF NOT EXISTS idx_mailbox_thread ON mailbox(thread_id);

-- ─────────────────────────────────────────────────────────────────────
-- MEMORY — 4 ayrı tablo (memory.cobanov.dev guide).
CREATE TABLE IF NOT EXISTS memory_episodic (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  agent       TEXT NOT NULL,
  goal_key    TEXT,
  content     TEXT NOT NULL,
  ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodic_agent_ts ON memory_episodic(agent, ts);

CREATE TABLE IF NOT EXISTS memory_semantic (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  entity    TEXT NOT NULL,
  predicate TEXT NOT NULL,
  object    TEXT NOT NULL,
  source    TEXT NOT NULL DEFAULT '',     -- packet_id or external
  confidence REAL NOT NULL DEFAULT 0.5,
  ts        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_semantic_entity ON memory_semantic(entity);

CREATE TABLE IF NOT EXISTS memory_procedural (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  pattern_name TEXT UNIQUE NOT NULL,
  description  TEXT NOT NULL,
  content      TEXT NOT NULL,              -- step-by-step or template
  success_count INTEGER NOT NULL DEFAULT 0,
  fail_count    INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_working (
  agent     TEXT NOT NULL,
  goal_key  TEXT NOT NULL,
  content   TEXT NOT NULL,
  ts        TEXT NOT NULL,
  PRIMARY KEY (agent, goal_key)
);

-- ─────────────────────────────────────────────────────────────────────
-- CROSS-LINK — explicit permission for cross-goal memory sharing.
-- (memory.cobanov.dev: default private unless approved.)
CREATE TABLE IF NOT EXISTS cross_goal_link (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  source_goal     TEXT NOT NULL,
  target_goal     TEXT NOT NULL,
  memory_table    TEXT NOT NULL,           -- episodic|semantic|procedural
  memory_ref      TEXT NOT NULL,           -- id or pattern_name
  approved_by     TEXT NOT NULL,           -- user|master|director
  rationale       TEXT NOT NULL DEFAULT '',
  ts              TEXT NOT NULL,
  UNIQUE(source_goal, target_goal, memory_table, memory_ref)
);

-- ─────────────────────────────────────────────────────────────────────
-- AGENT STATE — each persistent agent's live status.
CREATE TABLE IF NOT EXISTS agent_state (
  agent_id     TEXT PRIMARY KEY,           -- e.g. master, director:<goal>, ideator, narrator
  role         TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'active',  -- active|paused|sleeping
  focus        TEXT NOT NULL DEFAULT '',
  last_tick_at TEXT,
  tick_count   INTEGER NOT NULL DEFAULT 0,
  notes        TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL
);

-- ─────────────────────────────────────────────────────────────────────
-- TELEMETRY — every brain call logged.
CREATE TABLE IF NOT EXISTS telemetry (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ts          TEXT NOT NULL,
  agent       TEXT NOT NULL,             -- which agent invoked
  provider    TEXT NOT NULL,
  model       TEXT NOT NULL,
  role        TEXT NOT NULL,             -- primary|verify|council|moa|ideator|narrator
  goal_key    TEXT,
  packet_id   TEXT,
  cost_usd    REAL NOT NULL DEFAULT 0,
  latency_ms  INTEGER NOT NULL DEFAULT 0,
  tokens_in   INTEGER NOT NULL DEFAULT 0,
  tokens_out  INTEGER NOT NULL DEFAULT 0,
  cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
  error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_telemetry_ts ON telemetry(ts);
CREATE INDEX IF NOT EXISTS idx_telemetry_provider ON telemetry(provider, ts);

-- ─────────────────────────────────────────────────────────────────────
-- MASTER DECISIONS — audit trail (papers-net'ten taşındı).
CREATE TABLE IF NOT EXISTS master_decisions (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            TEXT NOT NULL,
  decision_type TEXT NOT NULL,             -- jury_vote|moa_synthesis|council_chair|spawn|kill|priority|...
  target        TEXT,                       -- goal_key, packet_id, agent_id
  reasoning     TEXT NOT NULL,
  applied       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON master_decisions(ts);
CREATE INDEX IF NOT EXISTS idx_decisions_type ON master_decisions(decision_type, ts);

-- ─────────────────────────────────────────────────────────────────────
-- THOUGHTS — ideator outputs (separate from regular findings).
CREATE TABLE IF NOT EXISTS thoughts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ts          TEXT NOT NULL,
  source      TEXT NOT NULL,               -- ideator|master|director:<goal>
  goal_key    TEXT,                         -- can span goals
  kind        TEXT NOT NULL,               -- observation|proposal|alert|cross-link|self-improve
  priority    TEXT NOT NULL DEFAULT 'med', -- high|med|low
  title       TEXT NOT NULL,
  body        TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'pending',  -- pending|surfaced|dismissed|acted
  surfaced_at TEXT,
  acted_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_thoughts_status_priority ON thoughts(status, priority);

-- ─────────────────────────────────────────────────────────────────────
INSERT OR IGNORE INTO schema_version (version, applied_at) VALUES (1, datetime('now'));

COMMIT;
