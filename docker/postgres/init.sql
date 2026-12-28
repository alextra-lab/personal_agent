-- Enable pgvector extension for embedding storage
CREATE EXTENSION IF NOT EXISTS vector;

-- Sessions table
-- primary_model_at_creation + model_config_path: row-level model attribution
-- per ADR-0074 (FRE-376). NULL-able for historical rows; populated on every
-- new session by the service layer.
CREATE TABLE IF NOT EXISTS sessions (
    session_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mode VARCHAR(20) NOT NULL DEFAULT 'NORMAL',
    channel VARCHAR(50),
    metadata JSONB DEFAULT '{}',
    messages JSONB DEFAULT '[]',
    -- Session owner (FRE-591). Declared NOT NULL + FK in SessionModel and
    -- inserted by SessionRepository.create; the FK is added after the users
    -- table below (sessions is created first). Mirrors
    -- docker/postgres/migrations/0011_sessions_user_id.sql.
    user_id UUID NOT NULL,
    primary_model_at_creation VARCHAR(120),
    model_config_path VARCHAR(255),
    -- Server-authoritative execution profile (ADR-0079 / FRE-416). Explicit
    -- stored value; never a silent request-time fallback.
    execution_profile VARCHAR(50) NOT NULL DEFAULT 'local',
    -- Retention soft-prune tombstone (FRE-860 / ADR-0098 D4/D6). NULL = not
    -- yet purged. Set (and messages cleared to '[]') by the scheduled
    -- retention sweep once a session is inactive past the retention window;
    -- cleared back to NULL if the session is resumed (SessionRepository
    -- append_message / update). Mirrors
    -- docker/postgres/migrations/0019_sessions_purged_at.sql.
    purged_at TIMESTAMPTZ NULL,
    -- Per-session AG-UI transport event counter (FRE-1040 / ADR-0075). The
    -- allocator for session_events.seq: the client dispatches only a contiguous
    -- run per session, so the numbers must be per-session, not global. Stored
    -- rather than derived from MAX(seq) because session_events is swept on a
    -- TTL (ws_event_ttl_hours) and a derived counter would reset and re-issue seqs the client has
    -- already acknowledged. Mirrors
    -- docker/postgres/migrations/0023_session_events_per_session_seq.sql.
    last_event_seq INTEGER NOT NULL DEFAULT 0,
    -- Skill-provided tools that read_skill revealed in this session (ADR-0156 A5.4,
    -- FRE-1595). Only the server writes it (SessionRepository.add_revealed_tools); the
    -- PATCH endpoint cannot set or clear it. Pruning clears it with the messages. Mirrors
    -- docker/postgres/migrations/0033_sessions_revealed_tools.sql.
    revealed_tools TEXT[] NOT NULL DEFAULT '{}',
    -- The session's Seshat effort level (ADR-0157 D2, FRE-1622). The application writes it
    -- explicitly on every session it creates; the default matches default_level in
    -- config/seshat_effort.yaml. Mirrors docker/postgres/migrations/0034_sessions_seshat_effort.sql.
    seshat_effort VARCHAR(16) NOT NULL DEFAULT 'standard',
    -- The value of the conversation (FRE-674): 'private' (default) or 'group'. Chosen before the
    -- first message, fixed after. Mirrors docker/postgres/migrations/0062_sessions_visibility.sql.
    visibility VARCHAR(16) NOT NULL DEFAULT 'private',
    -- The outline of the conversation (FRE-2015): a JSON list of {text, done, sub}, NULL when there
    -- is none. Only personal_agent.service.session_outline names it. Mirrors
    -- docker/postgres/migrations/0067_sessions_outline.sql.
    outline JSONB,
    CONSTRAINT ck_sessions_seshat_effort CHECK (seshat_effort IN ('fast', 'standard', 'deep')),
    CONSTRAINT ck_sessions_visibility CHECK (visibility IN ('private', 'group'))
);

CREATE INDEX idx_sessions_last_active ON sessions(last_active_at DESC);
-- ix_ name matches the prod/SQLAlchemy index so migration 0011 is a no-op there.
CREATE INDEX IF NOT EXISTS ix_sessions_user_id ON sessions(user_id);
-- Retention sweep scan index (FRE-860): only not-yet-purged rows.
CREATE INDEX IF NOT EXISTS idx_sessions_retention_scan
    ON sessions(last_active_at) WHERE purged_at IS NULL;

-- Metrics table (time-series style)
CREATE TABLE IF NOT EXISTS metrics (
    id BIGSERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    trace_id UUID,
    metric_name VARCHAR(100) NOT NULL,
    metric_value DOUBLE PRECISION NOT NULL,
    unit VARCHAR(20),
    tags JSONB DEFAULT '{}'
);

CREATE INDEX idx_metrics_timestamp ON metrics(timestamp DESC);
CREATE INDEX idx_metrics_trace_id ON metrics(trace_id);
CREATE INDEX idx_metrics_name ON metrics(metric_name);

-- API cost tracking
-- trace_id / session_id: identity tuple required by ADR-0074 (FRE-376). The
-- application-layer raise in CostTracker.record_api_call enforces presence on
-- every new write. session_id is NULL-able in Phase 1 and flips to NOT NULL
-- in a later phase once the local-LLM path also threads identity.
CREATE TABLE IF NOT EXISTS api_costs (
    id BIGSERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    provider VARCHAR(50) NOT NULL,  -- 'anthropic', 'openai', etc.
    model VARCHAR(100) NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd DECIMAL(18, 12) NOT NULL DEFAULT 0,  -- widened FRE-974: sub-$0.000001 vendor costs (OVH/Voyage) need more headroom than the original DECIMAL(10,6)
    cache_read_input_tokens INTEGER,         -- FRE-437: Anthropic cache-read tier (NULL = n/a)
    cache_creation_input_tokens INTEGER,     -- FRE-437: Anthropic cache-creation tier (NULL = n/a)
    trace_id UUID NOT NULL,
    session_id UUID,
    purpose VARCHAR(50),  -- 'user_request', 'second_brain', 'entity_extraction'
    latency_ms INTEGER,
    -- FRE-899 (ADR-0120 T0): a vendor that bills outside USD (OVH and Scaleway embeddings: EUR)
    -- keeps the billed amount and its currency here; cost_usd is that amount converted at write
    -- time with the rate of config/fx/eur_usd.yaml. NULL in both = billed in USD (cost_usd is the bill).
    cost_native DECIMAL(18, 12),
    cost_currency VARCHAR(3)
);

CREATE INDEX idx_api_costs_timestamp ON api_costs(timestamp DESC);
CREATE INDEX idx_api_costs_provider ON api_costs(provider);
CREATE INDEX idx_api_costs_trace_id ON api_costs(trace_id);
CREATE INDEX idx_api_costs_session_id ON api_costs(session_id);

-- Route-trace ledger (FRE-452 / ADR-0088 D6 sink 1): one row per turn capturing what the
-- gateway decided (deterministic-shell label) vs what the harness actually did
-- (orchestration event). Bus-independent durable write (ADR-0088 D8); joins to api_costs on
-- trace_id for authoritative cost (ADR-0088 D3). UNIQUE NULLS NOT DISTINCT (trace_id,
-- task_id) is the ADR-0088 seam key backing ON CONFLICT DO NOTHING: the turn-level write
-- (task_id NULL) de-duplicates per turn, future per-topology rows per (trace_id, task_id).
CREATE TABLE IF NOT EXISTS route_traces (
    id BIGSERIAL PRIMARY KEY,
    trace_id UUID NOT NULL,
    session_id UUID,
    task_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    schema_version SMALLINT NOT NULL DEFAULT 4,

    -- Stimulus (PII-gated)
    user_message_chars INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    user_message_sha256 VARCHAR(16),
    user_message_preview TEXT,

    -- Gateway classification (deterministic shell)
    task_type VARCHAR(40),
    complexity VARCHAR(20),
    intent_confidence REAL,
    decomposition_strategy VARCHAR(20),
    decomposition_reason TEXT,
    degraded_stages TEXT[],
    mode VARCHAR(40),
    channel VARCHAR(40),
    gateway_label VARCHAR(120) NOT NULL DEFAULT 'unknown/unknown',

    -- Model path
    model_role VARCHAR(40),
    routing_history JSONB,

    -- Tools / skills
    tool_iteration_count INTEGER NOT NULL DEFAULT 0,
    tools_used TEXT[],
    skills_loaded TEXT[],

    -- Delegation
    sub_agent_count INTEGER NOT NULL DEFAULT 0,
    sub_agents JSONB,
    expansion_strategy VARCHAR(40),
    delegate_result_passed_to_synthesis BOOLEAN NOT NULL DEFAULT FALSE,

    -- Result type
    orchestration_event VARCHAR(40) NOT NULL,
    pedagogical_outcomes JSONB,

    -- Synthesis
    final_reply_chars INTEGER NOT NULL DEFAULT 0,

    -- Latency
    latency_total_ms REAL,
    latency_breakdown JSONB,

    -- Cost (ADR-0088 D3)
    cost_live_usd DECIMAL(10, 6) NOT NULL DEFAULT 0,
    cost_authoritative_usd DECIMAL(10, 6) NOT NULL DEFAULT 0,
    cost_reconciled BOOLEAN NOT NULL DEFAULT FALSE,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,

    -- Fallback / error path
    fallback_triggered BOOLEAN NOT NULL DEFAULT FALSE,
    error_type VARCHAR(80),
    error_class VARCHAR(40),

    -- ADR-0142 instrumentation (FRE-1391): the post-grant tool-iteration ceiling the
    -- loop actually used, and one entry per constraint pause this turn raised.
    effective_tool_iteration_ceiling INTEGER,
    constraint_resolutions JSONB,

    -- ADR-0154 D6 (FRE-1512): the planner's decision, inputs and delay, and the turn's time
    -- to first token. planner_* stay NULL when the planner did not run.
    planner_decision VARCHAR(20),
    planner_failure_reason VARCHAR(40),
    planner_deployment VARCHAR(120),
    planner_mode VARCHAR(40),
    planner_reasoning_chars INTEGER,
    planner_duration_ms REAL,
    planner_prompt_tokens INTEGER,
    planner_completion_tokens INTEGER,
    planner_input_chars JSONB,
    planner_gate_reason VARCHAR(40),
    conversation_history_chars INTEGER,
    expansion_budget INTEGER,
    synthesis_appended BOOLEAN,
    first_token_ms REAL,

    -- ADR-0157 D8 (FRE-1622): the turn's Seshat effort level and the catalog mode the
    -- answering deployment requested. NULL outside a chat entry path. Mirrors
    -- docker/postgres/migrations/0035_route_trace_seshat_effort.sql.
    seshat_effort VARCHAR(16),
    primary_mode VARCHAR(40),

    -- ADR-0088 seam key (FRE-513): per-topology idempotency. NULLS NOT DISTINCT so the
    -- turn-level write (task_id NULL) still collapses to one row per trace_id.
    CONSTRAINT uq_route_traces_trace_task UNIQUE NULLS NOT DISTINCT (trace_id, task_id)
);

CREATE INDEX idx_route_traces_session_id ON route_traces(session_id);
CREATE INDEX idx_route_traces_created_at ON route_traces(created_at DESC);
CREATE INDEX idx_route_traces_task_type ON route_traces(task_type);
CREATE INDEX idx_route_traces_orchestration_event ON route_traces(orchestration_event);

-- (No `embeddings` table here — it was a speculative pgvector table, never
-- read or written by any code; dropped for existing DBs by migration 0024,
-- FRE-597. Semantic search lives in Neo4j instead. The `vector` extension
-- stays enabled above for `artifacts.embedding`, below.)

-- ===========================================================================
-- Cost Check Gate (ADR-0065 / FRE-303)
--
-- Atomic Postgres-backed reservation primitive in front of every paid LLM
-- call. v1 policies keyed by (time_window, role); user_id and provider
-- columns present from day 1 (nullable in v1) so v2 per-user / per-provider
-- caps drop in without migration.
-- ===========================================================================

-- Layered policies (D2). All matching caps must approve a reservation; the
-- most restrictive cap wins.
CREATE TABLE IF NOT EXISTS budget_policies (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID,                       -- v1: NULL; v2: per-user policy
    time_window VARCHAR(16) NOT NULL,   -- 'daily' | 'weekly'
    provider VARCHAR(32),               -- v1: NULL; v2: per-provider policy
    role VARCHAR(64) NOT NULL,          -- 'main_inference' | 'entity_extraction' | ... | '_total'
    cap_usd DECIMAL(10, 6) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- NULLS NOT DISTINCT (PG 15+) — v1 always has user_id=NULL and
    -- provider=NULL; without this, concurrent INSERTs would produce
    -- duplicate "unique" rows because Postgres treats NULL != NULL in
    -- unique constraints by default.
    UNIQUE NULLS NOT DISTINCT (user_id, time_window, provider, role)
);
CREATE INDEX IF NOT EXISTS idx_budget_policies_lookup
    ON budget_policies(time_window, role)
    WHERE user_id IS NULL AND provider IS NULL;

-- Running totals — the row that SELECT … FOR UPDATE locks during reservation.
-- window_start normalised to UTC midnight (daily) or UTC Monday midnight
-- (weekly) so windows roll automatically without a cron job: a reservation
-- against a "new" window writes a new row with zero running total.
CREATE TABLE IF NOT EXISTS budget_counters (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID,
    time_window VARCHAR(16) NOT NULL,
    provider VARCHAR(32),
    role VARCHAR(64) NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    running_total DECIMAL(10, 6) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE NULLS NOT DISTINCT (user_id, time_window, provider, role, window_start)
);
CREATE INDEX IF NOT EXISTS idx_budget_counters_lookup
    ON budget_counters(time_window, role, window_start);

-- Active and settled reservations (D1). 90-second TTL; a reaper sweeps stale
-- rows on a 30s cadence and refunds them to the counter (catches caller crash
-- between reserve and commit).
CREATE TABLE IF NOT EXISTS budget_reservations (
    reservation_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    counter_id BIGINT NOT NULL REFERENCES budget_counters(id),
    role VARCHAR(64) NOT NULL,
    amount_usd DECIMAL(10, 6) NOT NULL,
    actual_cost_usd DECIMAL(10, 6),     -- populated on commit
    status VARCHAR(16) NOT NULL,        -- 'active' | 'committed' | 'refunded' | 'expired'
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,    -- created_at + 90s
    settled_at TIMESTAMPTZ,
    trace_id UUID,
    session_id UUID,                    -- ADR-0074 §I3/FRE-693: turn joinability
    task_id UUID,                       -- sub-agent id (NULL at turn level, per route_traces)
    counter_ids BIGINT[]                -- FRE-1690: every counter reserve() incremented; NULL = pre-0036 row
);
-- Reaper hot-path: only scan active reservations past their TTL.
CREATE INDEX IF NOT EXISTS idx_budget_reservations_reaper
    ON budget_reservations(expires_at) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_budget_reservations_trace
    ON budget_reservations(trace_id);
CREATE INDEX IF NOT EXISTS idx_budget_reservations_session
    ON budget_reservations(session_id);

-- Per-attempt telemetry (D6). Covers entity-extraction / promotion retries;
-- event-driven Redis Streams redelivery is observable separately via
-- XPENDING. Joined to chat traces via trace_id.
CREATE TABLE IF NOT EXISTS consolidation_attempts (
    id BIGSERIAL PRIMARY KEY,
    trace_id UUID NOT NULL,
    attempt_number INTEGER NOT NULL,
    role VARCHAR(64) NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    outcome VARCHAR(32) NOT NULL,       -- 'success' | 'budget_denied' | 'model_error' | 'extraction_returned_fallback' | 'transient_failure' | 'dead_letter'
    denial_reason VARCHAR(64),          -- 'cap_exceeded' | 'policy_violation' | 'reservation_failed' | 'provider_error' | NULL
    UNIQUE (trace_id, attempt_number, role)
);
CREATE INDEX IF NOT EXISTS idx_consolidation_attempts_trace
    ON consolidation_attempts(trace_id);
CREATE INDEX IF NOT EXISTS idx_consolidation_attempts_outcome
    ON consolidation_attempts(outcome, started_at DESC);

-- Daily Neo4j -> Postgres projection of KG freshness/health metrics (FRE-1210
-- T6.1 / ADR-0042 / FRE-161). See migrations/0026_kg_stats.sql for the full
-- rationale (dimension width, NULLS NOT DISTINCT, grant scope).
CREATE TABLE IF NOT EXISTS kg_stats (
    id              BIGSERIAL PRIMARY KEY,
    observed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metric_name     VARCHAR(64) NOT NULL,
    dimension       VARCHAR(255),
    metric_value    DOUBLE PRECISION NOT NULL,
    UNIQUE NULLS NOT DISTINCT (observed_at, metric_name, dimension)
);
CREATE INDEX IF NOT EXISTS idx_kg_stats_metric_time ON kg_stats(metric_name, observed_at DESC);

-- ADR-0138 D5's per-model citation-compliance metric (FRE-1284). One row per
-- UNCONFOUNDED turn -- verification ran, at least one non-exempt span, retrieval
-- not pre-forced. See migrations/0029_grounding_compliance_observations.sql for
-- why pre-forced turns are absent rather than filtered, why this is a table
-- rather than the structured log, and why trace_id is unique.
CREATE TABLE IF NOT EXISTS grounding_compliance_observations (
    id           BIGSERIAL PRIMARY KEY,
    observed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    model_key    VARCHAR(255) NOT NULL,
    compliant    BOOLEAN NOT NULL,
    trace_id     VARCHAR(64) NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_grounding_compliance_model_time
    ON grounding_compliance_observations(model_key, observed_at DESC);

-- ADR-0138 D5's enforcement selection (FRE-1285). One row per model key. The
-- level is recomputed from the rate every turn; what is stored is what the rate
-- cannot say -- which level held when a reading lands inside the hysteresis
-- band, and WHEN the model was demoted, the one fact no later turn can
-- reconstruct. NULL demoted_at means never demoted (and so no cooldown owed),
-- which is not the same as demoted long ago. See
-- migrations/0030_grounding_enforcement_state.sql for the concurrency guard and
-- why the write is awaited rather than backgrounded.
CREATE TABLE IF NOT EXISTS grounding_enforcement_state (
    model_key    VARCHAR(255) PRIMARY KEY,
    level        VARCHAR(16) NOT NULL,
    demoted_at   TIMESTAMPTZ,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Backfill — populate the unscoped (_total) counter rows for the current
-- daily and weekly windows from existing api_costs aggregates so the gate
-- sees existing spend on first start. Per-role backfill isn't possible
-- because api_costs.purpose is freeform and doesn't map cleanly to ADR roles
-- — the gate starts tracking per-role spend going forward.
INSERT INTO budget_counters (user_id, time_window, provider, role, window_start, running_total)
SELECT
    NULL,
    'weekly',
    NULL,
    '_total',
    date_trunc('week', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
    COALESCE(SUM(cost_usd), 0)
FROM api_costs
WHERE timestamp >= date_trunc('week', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
ON CONFLICT (user_id, time_window, provider, role, window_start) DO NOTHING;

INSERT INTO budget_counters (user_id, time_window, provider, role, window_start, running_total)
SELECT
    NULL,
    'daily',
    NULL,
    '_total',
    date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
    COALESCE(SUM(cost_usd), 0)
FROM api_costs
WHERE timestamp >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
ON CONFLICT (user_id, time_window, provider, role, window_start) DO NOTHING;

-- ===========================================================================
-- User identity (ADR-0064 / FRE-213)
--
-- Populated on first authenticated request via CF Access.  user_id is the
-- durable FK used for artifact/session ownership.  Mirrored by the
-- SQLAlchemy UserModel; create_all and this file must stay in sync.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS users (
    user_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email       TEXT NOT NULL UNIQUE,
    display_name TEXT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- sessions.user_id FK (FRE-591) — declared here, not inline in the sessions
-- block above, because sessions is created before users. Mirrors prod and
-- docker/postgres/migrations/0011_sessions_user_id.sql.
ALTER TABLE sessions
    ADD CONSTRAINT sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(user_id);

-- ===========================================================================
-- Artifact substrate (ADR-0069 / FRE-227)
--
-- Metadata canon for every byte-string parked in R2: notes, artifacts,
-- uploads, captures. Bytes live in R2 keyed by r2_key; this table is the
-- source of truth for ownership, type, and (for notes) the pgvector
-- embedding used by notes_search. Mirrored in
-- docker/postgres/migrations/0003_artifacts_schema.sql for existing DBs.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS artifacts (
    id              UUID PRIMARY KEY,
    user_id         UUID NOT NULL REFERENCES users(user_id),
    session_id      UUID NULL REFERENCES sessions(session_id),
    type            TEXT NOT NULL
                        CHECK (type IN ('note', 'artifact', 'upload', 'capture')),
    slug            TEXT NULL,
    title           TEXT NULL,
    summary         TEXT NULL,
    content_type    TEXT NOT NULL,
    size_bytes      BIGINT NOT NULL CHECK (size_bytes >= 0),
    r2_key          TEXT NOT NULL UNIQUE,
    tags            TEXT[] NOT NULL DEFAULT '{}',
    embedding       vector(1024) NULL,
    created_by      TEXT NOT NULL CHECK (created_by IN ('agent', 'user')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    upload_pending  BOOLEAN NOT NULL DEFAULT FALSE,
    -- FRE-1999: the ordered catalog keys of the models that built and changed the page. Empty
    -- for a row from before 0060. Mirrored in migrations/0060_artifacts_built_by.sql.
    built_by        TEXT[] NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_artifacts_owner_type_created
    ON artifacts (user_id, type, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_artifacts_embedding
    ON artifacts USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS idx_artifacts_tags
    ON artifacts USING gin (tags);

CREATE INDEX IF NOT EXISTS idx_artifacts_session
    ON artifacts (session_id)
    WHERE session_id IS NOT NULL;


-- ===========================================================================
-- WebSocket session event buffer (ADR-0075 / FRE-388)
--
-- Durable buffer for AG-UI transport events.
-- On reconnect the client sends last_seq; server replays seq > last_seq.
-- A background cleanup task deletes rows older than 24 hours.
--
-- seq is allocated PER SESSION from sessions.last_event_seq (FRE-1040), because
-- the client dispatches only a contiguous run for the session it is attached to.
-- The legacy global sequence below is retained only so that rolling the gateway
-- back to a build which does not supply seq explicitly still writes; the running
-- application never relies on the DEFAULT.
-- ===========================================================================

CREATE SEQUENCE IF NOT EXISTS session_events_seq;

CREATE TABLE IF NOT EXISTS session_events (
    id           BIGSERIAL PRIMARY KEY,
    session_id   UUID NOT NULL REFERENCES sessions(session_id),
    seq          INTEGER NOT NULL DEFAULT nextval('session_events_seq'),
    event_type   TEXT NOT NULL,
    payload      JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (session_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_session_events_replay
    ON session_events (session_id, seq);

-- User constraint governance preferences (ADR-0076 / FRE-389).
CREATE TABLE IF NOT EXISTS user_constraint_preferences (
    user_id           UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    constraint_name   TEXT NOT NULL,
    preferred_action  TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source_session_id UUID,
    PRIMARY KEY (user_id, constraint_name)
);

-- The settings override store and its audit record (FRE-1722). Mirrors
-- docker/postgres/migrations/0037_settings_overrides.sql.
CREATE TABLE IF NOT EXISTS settings_overrides (
    parameter  TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_by UUID NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS settings_edit_audit (
    audit_id   BIGSERIAL PRIMARY KEY,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    changed_by UUID NOT NULL,
    parameter  TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('set', 'clear')),
    old_value  JSONB,
    new_value  JSONB
);

CREATE INDEX IF NOT EXISTS idx_settings_edit_audit_parameter
    ON settings_edit_audit (parameter, changed_at DESC);

-- Session-scoped model selections (ADR-0121 §4 / FRE-917).
-- Server-authoritative store for which model a role runs in a session — the
-- replacement for execution-profile "Path" as the source of truth (ADR-0079's
-- invariants inherited). One row per (session_id, role) naming a catalog
-- deployment key; a missing row means "resolve through the role's binding
-- default" (the guardrail's fail-closed fallback, ADR-0121 §6). In T2 only
-- role='primary' is populated. Ownership flows through the session, not a
-- column here. Mirrored in migration 0020_session_model_selections.sql.
CREATE TABLE IF NOT EXISTS session_model_selections (
    session_id     UUID NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    role           TEXT NOT NULL,
    deployment_key TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (session_id, role)
);

-- The tool results of earlier turns, kept for the next turns (FRE-1990). One row for each turn
-- that used a tool whose result a later turn may read. `messages` holds whole pairs (the assistant
-- message with its tool calls and the tool messages that answer them). `evicted_calls` holds the
-- stored ids of the calls whose results the history limit replaced by a stub, one result at a time.
-- The row goes with its session (ON DELETE CASCADE) and with the retention sweep of old sessions.
-- Mirrors docker/postgres/migrations/0058_session_tool_exchanges.sql and 0059. The grant to seshat_app is
-- in the app-role grants at the end of this file (ON ALL TABLES).
CREATE TABLE IF NOT EXISTS session_tool_exchanges (
    session_id    UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    trace_id      TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    messages      JSONB NOT NULL,
    tokens        INTEGER NOT NULL CHECK (tokens >= 0),
    evicted_calls TEXT[] NOT NULL DEFAULT '{}',
    -- FRE-1993 (migration 0059): stored call id -> the short version of that result.
    short_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (session_id, trace_id)
);

-- The messages that the owner sent while a turn ran (FRE-1997). A `waiting` row starts the next turn
-- by itself, a `draft` row never does, a `delivered` row stays so that a retry finds it. Every
-- statement filters by user_id. The row goes with its session (ON DELETE CASCADE).
-- Mirrors docker/postgres/migrations/0061_session_queued_messages.sql. The grant to seshat_app is
-- in the app-role grants at the end of this file (ON ALL TABLES).
CREATE TABLE IF NOT EXISTS session_queued_messages (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    seq                BIGINT GENERATED ALWAYS AS IDENTITY,
    session_id         UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    user_id            UUID NOT NULL REFERENCES users (user_id),
    client_msg_id      TEXT NOT NULL,
    content            TEXT NOT NULL,
    attachments        JSONB NOT NULL DEFAULT '[]'::jsonb,
    state              TEXT NOT NULL DEFAULT 'waiting'
                       CHECK (state IN ('waiting', 'draft', 'delivered')),
    deliver_mode       TEXT NOT NULL DEFAULT 'after_turn'
                       CHECK (deliver_mode IN ('after_turn', 'running_turn')),
    delivered_trace_id TEXT,
    delivered_at       TIMESTAMPTZ,
    meta               JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (session_id, client_msg_id)
);
CREATE INDEX IF NOT EXISTS ix_session_queued_messages_open
    ON session_queued_messages (session_id, seq)
    WHERE state IN ('waiting', 'draft');

-- The living outline (FRE-2004): one document that the owner and Seshat extend over many conversations,
-- in single entries, with versions. outline_changes is append only. Mirrors
-- docker/postgres/migrations/0063_living_outline.sql. The grants to seshat_app are in the app-role
-- grants at the end of this file; the REVOKEs for the append-only rule are after them.

CREATE TABLE IF NOT EXISTS outlines (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users (user_id),
    title       TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    visibility  TEXT NOT NULL DEFAULT 'private' CHECK (visibility = 'private'),
    next_num    INTEGER NOT NULL DEFAULT 1,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One title for each owner, so that the tools can name an outline by its title.
CREATE UNIQUE INDEX IF NOT EXISTS ux_outlines_user_title ON outlines (user_id, lower(title));

CREATE TABLE IF NOT EXISTS outline_entries (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    outline_id  UUID NOT NULL REFERENCES outlines (id) ON DELETE CASCADE,
    n           INTEGER NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'entry' CHECK (kind IN ('entry', 'question', 'contradiction')),
    section     TEXT NOT NULL DEFAULT '',
    position    DOUBLE PRECISION NOT NULL DEFAULT 0,
    title       TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    when_text   TEXT NOT NULL DEFAULT '',
    when_from   DATE,
    when_to     DATE,
    people      TEXT[] NOT NULL DEFAULT '{}',
    places      TEXT[] NOT NULL DEFAULT '{}',
    certainty   TEXT NOT NULL DEFAULT 'sure' CHECK (certainty IN ('sure', 'to_check')),
    state       TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'retired', 'resolved')),
    links       INTEGER[] NOT NULL DEFAULT '{}',
    version     INTEGER NOT NULL DEFAULT 1,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (outline_id, n),
    CHECK (when_from IS NULL OR when_to IS NULL OR when_from <= when_to)
);

CREATE INDEX IF NOT EXISTS ix_outline_entries_section
    ON outline_entries (outline_id, section, position);
CREATE INDEX IF NOT EXISTS ix_outline_entries_kind_state
    ON outline_entries (outline_id, kind, state);

CREATE TABLE IF NOT EXISTS outline_changes (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    seq         BIGINT GENERATED ALWAYS AS IDENTITY,
    outline_id  UUID NOT NULL REFERENCES outlines (id) ON DELETE CASCADE,
    entry_id    UUID NOT NULL REFERENCES outline_entries (id) ON DELETE CASCADE,
    entry_n     INTEGER NOT NULL,
    op          TEXT NOT NULL
                CHECK (op IN ('add', 'correct', 'move', 'retire', 'ask', 'contradict', 'resolve', 'undo')),
    old_value   JSONB,
    new_value   JSONB NOT NULL,
    old_version INTEGER,
    new_version INTEGER NOT NULL,
    changed_by  TEXT NOT NULL CHECK (changed_by IN ('owner', 'assistant')),
    session_id  UUID REFERENCES sessions (session_id) ON DELETE SET NULL,
    trace_id    TEXT,
    reason      TEXT NOT NULL DEFAULT '',
    undoes      UUID REFERENCES outline_changes (id),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_outline_changes_entry ON outline_changes (entry_id, seq);
CREATE INDEX IF NOT EXISTS ix_outline_changes_outline ON outline_changes (outline_id, seq);
CREATE INDEX IF NOT EXISTS ix_outline_changes_session ON outline_changes (session_id)
    WHERE session_id IS NOT NULL;

-- The facts check (FRE-2011): the checked statements of each answer (rounds of three, FRE-2031), with sources and the decision of
-- the person. Mirrors docker/postgres/migrations/0064_fact_checks.sql. The grants to seshat_app are in the
-- app-role grants at the end of this file; the REVOKEs of DELETE are after them.

CREATE TABLE IF NOT EXISTS fact_settings (
    user_id     UUID PRIMARY KEY REFERENCES users (user_id),
    lookup      TEXT NOT NULL CHECK (lookup IN ('on', 'on_demand', 'off')),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS fact_checks (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id   UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    message_id   TEXT NOT NULL CHECK (length(message_id) BETWEEN 1 AND 128),
    user_id      UUID NOT NULL REFERENCES users (user_id),
    state        TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'done', 'failed')),
    reason       TEXT NOT NULL DEFAULT '',
    searches     INTEGER NOT NULL DEFAULT 0 CHECK (searches >= 0),
    cost_usd     NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    seconds      DOUBLE PRECISION NOT NULL DEFAULT 0,
    judge        TEXT NOT NULL DEFAULT '',
    against_limit DOUBLE PRECISION,
    for_limit    DOUBLE PRECISION,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at  TIMESTAMPTZ,
    -- 0068 (FRE-2031): the rounds of three. The list still to check, how many statements were listed, how many
    -- rounds ran, and the statements that were listed and not checked (counts by reason and relevance).
    plan         JSONB,
    listed       INTEGER NOT NULL DEFAULT 0 CHECK (listed >= 0),
    rounds       INTEGER NOT NULL DEFAULT 0 CHECK (rounds >= 0),
    not_checked  JSONB,
    UNIQUE (session_id, message_id)
);

CREATE INDEX IF NOT EXISTS ix_fact_checks_user ON fact_checks (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_fact_checks_running ON fact_checks (state) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS fact_items (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    check_id      UUID NOT NULL REFERENCES fact_checks (id) ON DELETE CASCADE,
    user_id       UUID NOT NULL REFERENCES users (user_id),
    n             INTEGER NOT NULL,
    main          BOOLEAN NOT NULL DEFAULT FALSE,
    origin        TEXT NOT NULL DEFAULT 'auto' CHECK (origin IN ('auto', 'ask')),
    statement     TEXT NOT NULL CHECK (length(statement) BETWEEN 1 AND 1000),
    quote         TEXT NOT NULL DEFAULT '' CHECK (length(quote) <= 2000),
    quote_start   INTEGER CHECK (quote_start IS NULL OR quote_start >= 0),
    quote_end     INTEGER CHECK (quote_end IS NULL OR quote_end >= quote_start),
    verdict       TEXT NOT NULL
                  CHECK (verdict IN ('confirmed', 'wrong', 'unclear', 'values_differ', 'no_source')),
    found         TEXT CHECK (found IS NULL OR length(found) <= 1000),
    sources       JSONB NOT NULL DEFAULT '[]'::jsonb,
    decision      TEXT NOT NULL DEFAULT 'open'
                  CHECK (decision IN ('open', 'corrected', 'kept', 'unimportant')),
    correction    TEXT CHECK (correction IS NULL OR length(correction) <= 1000),
    decided_at    TIMESTAMPTZ,
    memory_facts_corrected INTEGER NOT NULL DEFAULT 0,
    judges        JSONB,
    -- 0068 (FRE-2031): what the later decision needs about each checked statement.
    relevance     TEXT CHECK (relevance IS NULL OR relevance IN ('core', 'act', 'detail')),
    round         INTEGER CHECK (round IS NULL OR round >= 1),
    cost_usd      NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    seconds       DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (check_id, n)
);

CREATE INDEX IF NOT EXISTS ix_fact_items_user_open
    ON fact_items (user_id, check_id) WHERE decision = 'open';

CREATE TABLE IF NOT EXISTS fact_ask_count (
    session_id UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    day        DATE NOT NULL,
    searches   INTEGER NOT NULL DEFAULT 0 CHECK (searches >= 0),
    PRIMARY KEY (session_id, day)
);

CREATE TABLE IF NOT EXISTS fact_check_spend (
    user_id   UUID NOT NULL REFERENCES users (user_id),
    day       DATE NOT NULL,
    usd       NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (usd >= 0),
    searches  INTEGER NOT NULL DEFAULT 0 CHECK (searches >= 0),
    PRIMARY KEY (user_id, day)
);

-- The dev-agent broker's ledger (ADR-0159 D5 / FRE-1683). Mirrors
-- docker/postgres/migrations/0038_dev_broker.sql. The role seshat_dev_broker and its grants are at
-- the end of this file, after every table they name.
CREATE TABLE IF NOT EXISTS dev_job_tokens (
    token_hash  TEXT PRIMARY KEY,
    job_id      UUID NOT NULL UNIQUE,
    model_key   TEXT NOT NULL,
    trace_id    UUID NOT NULL,
    session_id  UUID NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('active', 'paused', 'stopped', 'revoked')),
    stop_reason TEXT CHECK (stop_reason IN ('cap_reached', 'cost_unknown', 'cost_gate_denied', 'owner_stop')),
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- A1.9 (FRE-1826, migration 0046): the caps. start_cap_usd never changes. job_cap_usd is the
    -- start cap plus the approved steps; only the gateway's Extend transaction raises it, and the
    -- broker role has no UPDATE grant on it.
    start_cap_usd NUMERIC(12, 6) NOT NULL DEFAULT 5,
    job_cap_usd   NUMERIC(12, 6) NOT NULL DEFAULT 5,
    -- A1.2: the broker writes these when a call does not fit a cap (status 'paused').
    pause_reason             TEXT CHECK (pause_reason IN ('budget_step')),
    pause_job_overflow_usd   NUMERIC(12, 6),
    pause_month_overflow_usd NUMERIC(12, 6),
    pause_month              DATE,
    paused_at                TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS dev_job_spend (
    job_id        UUID PRIMARY KEY,
    committed_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
    reserved_usd  NUMERIC(12, 6) NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dev_month_spend (
    month_start   DATE PRIMARY KEY,
    committed_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
    reserved_usd  NUMERIC(12, 6) NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dev_job_calls (
    call_id               UUID PRIMARY KEY,
    job_id                UUID NOT NULL,
    model_key             TEXT NOT NULL,
    month_start           DATE NOT NULL,
    prompt_token_bound    INTEGER NOT NULL,
    max_output_tokens     INTEGER NOT NULL,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    -- FRE-1831 (migration 0048): the cache-read input tokens that the provider reported. NULL means
    -- it reported none. 0 means it reported zero.
    cached_tokens         INTEGER CHECK (cached_tokens IS NULL OR cached_tokens >= 0),
    reserved_usd          NUMERIC(12, 6) NOT NULL,
    settled_usd           NUMERIC(12, 6),
    status                TEXT NOT NULL CHECK (status IN (
        'reserved', 'settled', 'cost_unknown', 'timed_out', 'cancelled', 'provider_error',
        'failed', 'gate_denied'
    )),
    created_at            TIMESTAMPTZ NOT NULL,
    settled_at            TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_dev_job_calls_job ON dev_job_calls (job_id, created_at);

-- ADR-0159 Amendment 1, A1 (FRE-1826). Mirrors docker/postgres/migrations/0046_dev_job_budget_steps.sql.
-- dev_month_caps: a UTC month's ceiling after an approved month step. Only the gateway writes it.
-- dev_job_pauses: one row per pause of a job. dev_job_extensions: one answer per pause (unique per
-- job and step). seshat_dev_broker may read dev_month_caps and nothing else of the three.
CREATE TABLE IF NOT EXISTS dev_month_caps (
    month_start DATE PRIMARY KEY,
    cap_usd     NUMERIC(12, 6) NOT NULL CHECK (cap_usd > 0),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dev_job_pauses (
    job_id           UUID NOT NULL,
    step             INTEGER NOT NULL CHECK (step >= 1),
    binding_cap      TEXT NOT NULL CHECK (binding_cap IN ('job', 'month')),
    needed_usd       NUMERIC(12, 6) NOT NULL CHECK (needed_usd > 0),
    job_amount_usd   NUMERIC(12, 6) NOT NULL CHECK (job_amount_usd >= 0),
    month_amount_usd NUMERIC(12, 6) NOT NULL CHECK (month_amount_usd >= 0),
    month_start      DATE NOT NULL,
    started_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, step)
);

CREATE TABLE IF NOT EXISTS dev_job_extensions (
    job_id           UUID NOT NULL,
    step             INTEGER NOT NULL CHECK (step >= 1),
    decision         TEXT NOT NULL CHECK (decision IN ('extend', 'stop')),
    job_amount_usd   NUMERIC(12, 6) NOT NULL CHECK (job_amount_usd >= 0),
    month_amount_usd NUMERIC(12, 6) NOT NULL CHECK (month_amount_usd >= 0),
    -- NULL for a stop that the system wrote: no answer in 15 minutes, a token stop, recovery.
    user_id          UUID,
    created_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, step),
    CHECK (decision = 'extend' OR (job_amount_usd = 0 AND month_amount_usd = 0)),
    CHECK (decision <> 'extend' OR user_id IS NOT NULL)
);

-- The dev-agent job record and its fenced-action log (ADR-0159 D9 / FRE-1684). Mirrors
-- docker/postgres/migrations/0039_dev_jobs.sql. seshat_dev_broker gets no grant on either table.
CREATE TABLE IF NOT EXISTS dev_jobs (
    id                  UUID PRIMARY KEY,
    user_id             UUID NOT NULL,
    session_id          UUID NOT NULL,
    trace_id            UUID NOT NULL,
    approval_request_id TEXT NOT NULL UNIQUE,
    mode                TEXT NOT NULL CHECK (mode IN ('build', 'fix')),
    task_text           TEXT NOT NULL,
    source_artifact_id  UUID,
    repo                TEXT,
    base_commit         TEXT,
    result_commit       TEXT,
    result_artifact_id  UUID,
    model_id            TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN (
        'queued', 'running', 'awaiting_budget', 'checking', 'delivering', 'succeeded', 'failed',
        'failed_check', 'cap_reached', 'cost_unknown', 'timed_out', 'cancelled', 'stopped_by_owner'
    )),
    spend_usd           NUMERIC(12, 6),
    check_result        JSONB,
    lease_owner         TEXT,
    lease_epoch         BIGINT NOT NULL DEFAULT 0,
    lease_expires_at    TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL,
    started_at          TIMESTAMPTZ,
    ended_at            TIMESTAMPTZ,
    failure_reason      TEXT,
    -- D8.9 (FRE-1685, migration 0040): true when main moved to the result commit, false when main
    -- was not an ancestor of the result, NULL when unknown or not tried.
    main_moved          BOOLEAN,
    -- A2.2.4 (FRE-1822, migration 0044): why the save step of the handoff gave no save commit,
    -- 'save_too_large' or 'save_failed'. NULL when the save worked or had nothing to save.
    save_problem        TEXT,
    -- A1.7 (FRE-1826, migration 0046): the time that the job waited for a budget answer, in
    -- seconds. It does not count against the job's time limit.
    paused_seconds      DOUBLE PRECISION NOT NULL DEFAULT 0,
    -- A3.1 (FRE-1827, migration 0045): what the job builds. Only a page takes mode 'fix'.
    kind                TEXT NOT NULL DEFAULT 'page',
    -- D8.3 (FRE-1828, migration 0047): the repo name that the approval card showed,
    -- '<type>-<name>-<8 hex of the job id>'. `repo` is stored by `prepare` from it.
    planned_repo        TEXT,
    -- FRE-1831 (migration 0048): seconds per phase of the job, and the agent's test runs.
    phase_seconds       JSONB,
    agent_test_runs     INTEGER,
    agent_test_failures INTEGER,
    agent_test_unknown  INTEGER,
    -- FRE-1976 (migration 0053): when the owner deleted the job's repo on GitHub. The row stays.
    repo_deleted_at     TIMESTAMPTZ,
    -- FRE-1963 (migration 0052): rust and go join page and python. Only a page may take mode 'fix'.
    -- The constraint keeps the name that migration 0045 gave it.
    CONSTRAINT dev_jobs_kind_check CHECK (kind IN ('page', 'python', 'rust', 'go')),
    CONSTRAINT dev_jobs_python_is_build CHECK (kind = 'page' OR mode = 'build'),
    CHECK (mode <> 'fix' OR source_artifact_id IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS dev_jobs_one_active ON dev_jobs ((true))
    WHERE state IN ('queued', 'running', 'awaiting_budget', 'checking', 'delivering');

-- FRE-1975 (migration 0054): the program that a finished Rust job offers for download. One row for
-- each job and system. The bytes are in the object store under dev-programs/<user>/<job>/<system>,
-- and the key is rebuilt from ids, so no key is stored. The row holds what the card shows and what
-- the download checks: the file name, the size and the SHA-256 of the bytes that the gateway took
-- from the check. No grant for seshat_dev_broker. The default privileges below give seshat_app its
-- rights.
CREATE TABLE IF NOT EXISTS dev_job_programs (
    job_id      UUID NOT NULL REFERENCES dev_jobs (id) ON DELETE CASCADE,
    system      TEXT NOT NULL CHECK (system ~ '^[a-z0-9]+-[a-z0-9_]+$'),
    file_name   TEXT NOT NULL CHECK (file_name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'),
    size_bytes  BIGINT NOT NULL CHECK (size_bytes > 0),
    sha256      TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    libc_floor  TEXT CHECK (libc_floor IS NULL OR libc_floor ~ '^[0-9]+(\.[0-9]+){1,2}$'),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, system)
);

CREATE TABLE IF NOT EXISTS dev_job_actions (
    id          BIGSERIAL PRIMARY KEY,
    job_id      UUID NOT NULL REFERENCES dev_jobs (id),
    lease_epoch BIGINT NOT NULL,
    lease_owner TEXT NOT NULL,
    action      TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    -- Set when the action returns, in the same transaction: 'done', or 'error' if it raised.
    outcome     TEXT CHECK (outcome IN ('done', 'error')),
    completed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_dev_job_actions_job ON dev_job_actions (job_id, id);

-- The durable record of each approval card's decision (ADR-0159 D10.3 / FRE-1687). Mirrors
-- docker/postgres/migrations/0041_tool_approval_decisions.sql. A dev_jobs row joins to it on
-- approval_request_id = request_id. No TTL. seshat_dev_broker gets no grant.
CREATE TABLE IF NOT EXISTS tool_approval_decisions (
    request_id   TEXT PRIMARY KEY,
    session_id   UUID NOT NULL,
    tool_call_id TEXT,
    tool         TEXT NOT NULL,
    args_hash    TEXT NOT NULL,
    decision     TEXT NOT NULL CHECK (decision IN (
        'approve', 'approve_session', 'deny', 'timeout', 'connection_lost'
    )),
    trace_id     TEXT NOT NULL,
    decided_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- The owner's model on a card that offered a choice (ADR-0159 Amendment 1, Q2 / FRE-1824).
    -- Mirrors docker/postgres/migrations/0043_tool_approval_decisions_model.sql.
    model_id     TEXT
);

-- Share links for anyone (ADR-0153 Amendment 1 L4 / FRE-1782). Mirrors
-- docker/postgres/migrations/0042_artifact_share_links.sql. Only the SHA-256 of the token is stored.
-- No IP, user-agent, referrer or location column (L11). No path deletes a row; DELETE is revoked
-- from seshat_app below the app-role grants. grafana_ro and seshat_dev_broker get no grant.
CREATE TABLE IF NOT EXISTS artifact_share_links (
    id              UUID PRIMARY KEY,
    artifact_id     UUID NOT NULL REFERENCES artifacts(id) ON DELETE RESTRICT,
    created_by      UUID NOT NULL REFERENCES users(user_id),
    token_hash      BYTEA NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    snapshot_r2_key TEXT NULL UNIQUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    revoked_at      TIMESTAMPTZ NULL,
    view_count      BIGINT NOT NULL DEFAULT 0 CHECK (view_count >= 0),
    last_viewed_at  TIMESTAMPTZ NULL,
    CONSTRAINT ck_artifact_share_links_expiry
        CHECK (expires_at > created_at AND expires_at <= created_at + INTERVAL '30 days')
);

CREATE INDEX IF NOT EXISTS idx_artifact_share_links_creator_created
    ON artifact_share_links (created_by, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_artifact_share_links_artifact
    ON artifact_share_links (artifact_id);

-- ===========================================================================
-- sysgraph schema (ADR-0105 D2/D3 / FRE-714)
--
-- Isolated System-graph store for the self-improvement pipeline (proposals,
-- stats, tickets, outcomes), physically separate from the Neo4j user-memory
-- KG. Isolation proven at the DB permission layer (AC-2): a dedicated
-- sysgraph_role owns this schema exclusively; recall_role stands in for the
-- recall/user-facing connection and is granted nothing here. No pgvector
-- column yet — gated on the FRE-720 separation-probe measurement (D10).
-- Mirrored in docker/postgres/migrations/0014_sysgraph_schema.sql for
-- existing DBs.
-- ===========================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sysgraph_role') THEN
        CREATE ROLE sysgraph_role LOGIN PASSWORD 'sysgraph_dev_password';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'recall_role') THEN
        CREATE ROLE recall_role LOGIN PASSWORD 'recall_dev_password';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE personal_agent TO sysgraph_role, recall_role;

CREATE SCHEMA IF NOT EXISTS sysgraph AUTHORIZATION sysgraph_role;

REVOKE ALL ON SCHEMA sysgraph FROM PUBLIC;
REVOKE ALL ON SCHEMA sysgraph FROM recall_role;
REVOKE ALL ON SCHEMA public FROM sysgraph_role;

SET ROLE sysgraph_role;

CREATE TABLE IF NOT EXISTS sysgraph.proposal (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source      TEXT NOT NULL CHECK (source IN ('statistical_detector', 'reflection')),
    category    TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    what        TEXT NOT NULL,
    why         TEXT,
    how         TEXT,
    seen_count  INTEGER NOT NULL DEFAULT 1,
    scope       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sysgraph_proposal_source_category ON sysgraph.proposal(source, category);
CREATE INDEX IF NOT EXISTS idx_sysgraph_proposal_source_category_scope
    ON sysgraph.proposal(source, category, scope);

CREATE TABLE IF NOT EXISTS sysgraph.stat (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    value       DOUBLE PRECISION,
    metadata    JSONB NOT NULL DEFAULT '{}',
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sysgraph_stat_name ON sysgraph.stat(name, observed_at DESC);

CREATE TABLE IF NOT EXISTS sysgraph.ticket (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    linear_issue_id TEXT NOT NULL UNIQUE,
    title           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sysgraph.outcome (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    result      TEXT NOT NULL CHECK (result IN ('shipped', 'owner-rejected', 'canceled-as-noise', 'deferred')),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Supports get_signal()'s windowed (observed_at) filter (ADR-0105 D7 / FRE-717).
CREATE INDEX IF NOT EXISTS idx_sysgraph_outcome_observed_at ON sysgraph.outcome(observed_at);

CREATE TABLE IF NOT EXISTS sysgraph.derives_from (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    proposal_id UUID NOT NULL REFERENCES sysgraph.proposal(id) ON DELETE CASCADE,
    stat_id     UUID NOT NULL REFERENCES sysgraph.stat(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (proposal_id, stat_id)
);

CREATE TABLE IF NOT EXISTS sysgraph.promoted_to (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    proposal_id UUID NOT NULL REFERENCES sysgraph.proposal(id) ON DELETE CASCADE,
    ticket_id   UUID NOT NULL REFERENCES sysgraph.ticket(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (proposal_id, ticket_id)
);
CREATE INDEX IF NOT EXISTS idx_sysgraph_promoted_to_ticket ON sysgraph.promoted_to(ticket_id);

-- ticket_id UNIQUE: a ticket has exactly one terminal outcome (ADR-0105 D7 /
-- FRE-717) — subsumes the narrower (ticket_id, outcome_id) pairing FRE-714
-- originally declared.
CREATE TABLE IF NOT EXISTS sysgraph.produced (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id  UUID NOT NULL UNIQUE REFERENCES sysgraph.ticket(id) ON DELETE CASCADE,
    outcome_id UUID NOT NULL REFERENCES sysgraph.outcome(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Realized-value suppression cooldown (ADR-0105 D7 / FRE-717). The value itself
-- (v) is computed on read from sysgraph.outcome rows, never persisted here —
-- see docker/postgres/migrations/0017_sysgraph_signal.sql.
CREATE TABLE IF NOT EXISTS sysgraph.signal (
    source           TEXT NOT NULL CHECK (source IN ('statistical_detector', 'reflection')),
    category         TEXT NOT NULL,
    suppressed_until TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (source, category)
);

-- CORRELATES_WITH / INFLUENCE: polymorphic Proposal<->Proposal or Proposal<->Stat
-- edges. No DB-level FK across the two possible node tables (heterogeneous
-- target type) — validated at the sysgraph repository layer, not the schema.
CREATE TABLE IF NOT EXISTS sysgraph.correlates_with (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    from_node_type TEXT NOT NULL CHECK (from_node_type IN ('proposal', 'stat')),
    from_node_id   UUID NOT NULL,
    to_node_type   TEXT NOT NULL CHECK (to_node_type IN ('proposal', 'stat')),
    to_node_id     UUID NOT NULL,
    weight         DOUBLE PRECISION,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sysgraph_correlates_from ON sysgraph.correlates_with(from_node_type, from_node_id);

CREATE TABLE IF NOT EXISTS sysgraph.influence (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    from_node_type TEXT NOT NULL CHECK (from_node_type IN ('proposal', 'stat')),
    from_node_id   UUID NOT NULL,
    to_node_type   TEXT NOT NULL CHECK (to_node_type IN ('proposal', 'stat')),
    to_node_id     UUID NOT NULL,
    weight         DOUBLE PRECISION,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sysgraph_influence_from ON sysgraph.influence(from_node_type, from_node_id);

RESET ROLE;

-- ===========================================================================
-- App role — the live AGENT_DATABASE_URL connection (ADR-0105 T1 / FRE-808)
--
-- Today the app connects as the `agent` bootstrap SUPERUSER, which bypasses
-- every grant — so the sysgraph isolation above would not stop a stray
-- sysgraph query from the app's connection. `seshat_app` is a non-superuser
-- login role scoped to exactly the public-schema DML the app needs; it is
-- granted NOTHING on schema sysgraph, so `SELECT … FROM sysgraph.*` from the
-- app connection raises `permission denied` (the real AC-2 proof, not the
-- recall_role stand-in). Migrations / admin DDL continue to run as the `agent`
-- superuser via AGENT_DATABASE_ADMIN_URL.
--
-- Dev password shipped here; production sets a real SESHAT_APP_PASSWORD secret
-- via `ALTER ROLE seshat_app PASSWORD …` at deploy (see 0015 migration header).
-- ===========================================================================
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'seshat_app') THEN
        CREATE ROLE seshat_app LOGIN PASSWORD 'seshat_app_dev_password';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE personal_agent TO seshat_app;
GRANT USAGE ON SCHEMA public TO seshat_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seshat_app;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO seshat_app;

-- Future public objects created by the bootstrap superuser (fresh-install
-- init.sql tables below this line, and every later migration run as `agent`)
-- auto-grant to the app role, so new tables never need a manual GRANT.
ALTER DEFAULT PRIVILEGES FOR ROLE agent IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO seshat_app;
ALTER DEFAULT PRIVILEGES FOR ROLE agent IN SCHEMA public
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO seshat_app;

-- No path deletes a share link (ADR-0153 Amendment 1 L4); mirrors migration 0042.
REVOKE DELETE ON artifact_share_links FROM seshat_app;

-- The living outline (FRE-2004; migration 0063): the change log is append only, and an entry is
-- retired, never deleted.
REVOKE DELETE ON outlines FROM seshat_app;
REVOKE DELETE ON outline_entries FROM seshat_app;
REVOKE UPDATE, DELETE ON outline_changes FROM seshat_app;
REVOKE DELETE ON fact_settings, fact_checks, fact_items, fact_check_spend, fact_ask_count FROM seshat_app;

-- Intentionally NO grant on schema sysgraph: seshat_app is not a superuser and
-- has no USAGE there, so the app connection is denied — physical isolation now
-- holds against the actual deployed connection, not just the recall_role proxy.

-- ===========================================================================
-- grafana_ro — read-only role for the Grafana Postgres datasource (FRE-1203
-- part 2). Mirrored in docker/postgres/migrations/0025_grafana_readonly_role.sql
-- for existing DBs; see that file's header for the full rationale (Grafana OSS
-- Viewer can issue arbitrary queries against every datasource, so containment
-- is SELECT-only, not per-datasource — and the sysgraph grant's owner ruling).
-- Table-grain grant on `public` (owner ruling 2026-08-09) — no
-- ALTER DEFAULT PRIVILEGES there, so a future public table is never
-- silently readable by an anonymous Grafana Viewer.
-- ===========================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
        CREATE ROLE grafana_ro LOGIN PASSWORD 'grafana_ro_dev_password';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE personal_agent TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT ON
    public.api_costs,
    public.route_traces,
    public.budget_policies,
    public.budget_counters,
    public.budget_reservations,
    public.kg_stats,
    public.consolidation_attempts,
    public.artifacts,
    public.grounding_compliance_observations,
    public.grounding_enforcement_state
TO grafana_ro;

-- FRE-1831 (migration 0048): three views of the coding-agent job data for Grafana. grafana_ro reads
-- the views, never dev_jobs (task text, check output) or dev_job_calls.
CREATE OR REPLACE VIEW dev_job_overview AS
SELECT id AS job_id, kind, mode, state, model_id, spend_usd, created_at, started_at, ended_at,
       paused_seconds, phase_seconds, agent_test_runs, agent_test_failures, agent_test_unknown
  FROM dev_jobs;

CREATE OR REPLACE VIEW dev_job_call_overview AS
SELECT call_id, job_id, model_key, status, input_tokens, output_tokens, cached_tokens,
       settled_usd, created_at, settled_at
  FROM dev_job_calls;

CREATE OR REPLACE VIEW dev_job_check_steps AS
SELECT j.id AS job_id, j.ended_at, s.step_no::int AS step_no, s.step ->> 'name' AS step,
       (s.step ->> 'passed')::boolean AS passed
  FROM dev_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.check_result -> 'steps') WITH ORDINALITY AS s (step, step_no)
 WHERE jsonb_typeof(j.check_result -> 'steps') = 'array';

GRANT SELECT ON dev_job_overview, dev_job_call_overview, dev_job_check_steps TO grafana_ro;

GRANT USAGE ON SCHEMA sysgraph TO grafana_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA sysgraph TO grafana_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE sysgraph_role IN SCHEMA sysgraph
    GRANT SELECT ON TABLES TO grafana_ro;

-- ===========================================================================
-- seshat_dev_broker — the dev-agent broker's restricted role (ADR-0159 D4.4 / FRE-1683)
--
-- Mirrors docker/postgres/migrations/0038_dev_broker.sql: the broker's four ledger tables, the
-- cost-gate counters and reservations, and an insert into api_costs. Nothing else, and no
-- ALTER DEFAULT PRIVILEGES. Dev password; set the real one at deploy (see the 0038 header).
-- ===========================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'seshat_dev_broker') THEN
        CREATE ROLE seshat_dev_broker LOGIN PASSWORD 'seshat_dev_broker_dev_password';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE personal_agent TO seshat_dev_broker;
GRANT USAGE ON SCHEMA public TO seshat_dev_broker;
GRANT SELECT ON dev_job_tokens TO seshat_dev_broker;
GRANT UPDATE (status, stop_reason, updated_at) ON dev_job_tokens TO seshat_dev_broker;
-- A1.2, A1.9 (FRE-1826): the pause record, but no cap column. dev_month_caps is read-only.
GRANT UPDATE (pause_reason, pause_job_overflow_usd, pause_month_overflow_usd, pause_month, paused_at) ON dev_job_tokens TO seshat_dev_broker;
GRANT SELECT ON dev_month_caps TO seshat_dev_broker;
GRANT SELECT, INSERT, UPDATE ON dev_job_spend, dev_month_spend, dev_job_calls TO seshat_dev_broker;
GRANT SELECT, INSERT, UPDATE ON budget_counters, budget_reservations TO seshat_dev_broker;
GRANT USAGE ON SEQUENCE budget_counters_id_seq TO seshat_dev_broker;
GRANT INSERT, SELECT (id) ON api_costs TO seshat_dev_broker;
GRANT USAGE ON SEQUENCE api_costs_id_seq TO seshat_dev_broker;

-- The broker reads the owner's price and cap overrides through a view, and has no grant on
-- settings_overrides itself (FRE-1988; docker/postgres/migrations/0057_broker_override_view.sql).
CREATE OR REPLACE VIEW broker_overrides AS
    SELECT parameter, value
    FROM settings_overrides
    WHERE parameter LIKE 'deployment.%' OR parameter LIKE 'cap.%';
GRANT SELECT ON broker_overrides TO seshat_dev_broker;

-- ===========================================================================
-- seshat_diag_ro — full-read, zero-write diagnostic role (FRE-1490)
--
-- Mirrors docker/postgres/migrations/0050_diag_readonly_role.sql; the header there says why each
-- line is here (the large-object REVOKE, no password, the read-only default, FOR ROLE
-- sysgraph_role). Used only through scripts/diag/seshat-diag.
-- ===========================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seshat_diag_ro') THEN
        CREATE ROLE seshat_diag_ro LOGIN;
    END IF;
END
$$;

ALTER ROLE seshat_diag_ro NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE seshat_diag_ro PASSWORD NULL;
ALTER ROLE seshat_diag_ro SET default_transaction_read_only = on;

GRANT CONNECT ON DATABASE personal_agent TO seshat_diag_ro;

-- USAGE only. No CREATE on either schema.
GRANT USAGE ON SCHEMA public   TO seshat_diag_ro;
GRANT USAGE ON SCHEMA sysgraph TO seshat_diag_ro;

GRANT SELECT ON ALL TABLES    IN SCHEMA public   TO seshat_diag_ro;
GRANT SELECT ON ALL TABLES    IN SCHEMA sysgraph TO seshat_diag_ro;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public   TO seshat_diag_ro;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA sysgraph TO seshat_diag_ro;

-- Future objects. FOR ROLE names the role that CREATES the object, so each creator needs its
-- own line. sysgraph_role owns the sysgraph schema (defect 3).
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA public   GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA public   GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA sysgraph GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA sysgraph GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE seshat_app    IN SCHEMA public   GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE seshat_app    IN SCHEMA public   GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE sysgraph_role IN SCHEMA sysgraph GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE sysgraph_role IN SCHEMA sysgraph GRANT SELECT ON SEQUENCES TO seshat_diag_ro;

-- Defect 1: the three functions that create a large object. lo_import and lo_export are already
-- restricted to superusers.
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid)             FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_creat(integer)          FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_from_bytea(oid, bytea)  FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_create(oid)             TO seshat_app;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_creat(integer)          TO seshat_app;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_from_bytea(oid, bytea)  TO seshat_app;

-- ===========================================================================
-- Pictures in the chat (FRE-2006). Mirrors docker/postgres/migrations/0066_chat_pictures.sql. Own rows
-- only: every read names the user_id of the row. The default privileges above grant the app role.
-- ===========================================================================

CREATE TABLE IF NOT EXISTS chat_pictures (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users (user_id),
    session_id  UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    trace_id    TEXT NOT NULL CHECK (length(trace_id) BETWEEN 1 AND 128),
    position    INTEGER NOT NULL CHECK (position >= 1),
    subject     TEXT NOT NULL CHECK (length(subject) <= 300),
    title       TEXT NOT NULL CHECK (length(title) <= 300),
    site        TEXT NOT NULL DEFAULT '' CHECK (length(site) <= 120),
    page_url    TEXT NOT NULL CHECK (length(page_url) <= 2000),
    status      TEXT NOT NULL CHECK (status IN ('ok', 'failed', 'expired')),
    content     BYTEA,
    width       INTEGER CHECK (width IS NULL OR width BETWEEN 1 AND 1280),
    height      INTEGER CHECK (height IS NULL OR height BETWEEN 1 AND 1280),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    UNIQUE (session_id, trace_id, position),
    CHECK ((status = 'ok') = (content IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS ix_chat_pictures_user ON chat_pictures (user_id, session_id);
CREATE INDEX IF NOT EXISTS ix_chat_pictures_expires ON chat_pictures (expires_at);
