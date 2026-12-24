-- ===========================================================================
-- Migration: 0057 -- the tool results of earlier turns, kept for the next turns
--                    (FRE-1990)
--
-- session_tool_exchanges   One row for each turn that used a tool whose result a later turn may
--                          read ("session" retention, ToolDefinition.result_retention). `messages`
--                          holds whole pairs only: the assistant message with its tool calls, and
--                          the tool messages that answer them. `tokens` is the estimate of the
--                          pairs. `evicted_at` is set when the history limit first replaced the
--                          results of the row by a short stub; the row stays, so the stub stays
--                          the same in every later request.
--
--                          `sessions.messages` does not change. A row lives as long as its
--                          session: ON DELETE CASCADE removes it with the session, and the
--                          retention sweep (SessionRepository.prune_expired) deletes it in the
--                          same statement that clears the messages of an old session.
--
-- The new table is empty, so the change takes only a short lock. The old gateway image never reads
-- or writes it, so it runs on with the table present. The gateway writes it only when
-- AGENT_CONVERSATION_KEEP_TOOL_RESULTS is on, and that setting is off by default.
--
-- DEPLOY ORDER: apply this migration BEFORE the setting goes on. The setting needs the table.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0057_session_tool_exchanges.sql
--
-- Grants: seshat_app gets its rights from ALTER DEFAULT PRIVILEGES FOR ROLE agent (init.sql, 0015),
-- because the `agent` role creates the table.
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS session_tool_exchanges (
    session_id UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    trace_id   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    messages   JSONB NOT NULL,
    tokens     INTEGER NOT NULL CHECK (tokens >= 0),
    evicted_at TIMESTAMPTZ,
    PRIMARY KEY (session_id, trace_id)
);

COMMIT;
