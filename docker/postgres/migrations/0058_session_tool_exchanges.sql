-- ===========================================================================
-- Migration: 0058 -- the tool results of earlier turns, kept for the next turns
--                    (FRE-1990)
--
-- session_tool_exchanges   One row for each turn that used a tool whose result a later turn may
--                          read ("session" retention, ToolDefinition.result_retention). `messages`
--                          holds whole pairs only: the assistant message with its tool calls, and
--                          the tool messages that answer them. `tokens` is the estimate of the
--                          pairs. `evicted_calls` holds the stored ids of the calls whose results
--                          the history limit replaced by a short stub, one result at a time. The
--                          mark stays, so the stub is the same in every later request.
--
--                          `sessions.messages` does not change. A row lives as long as its
--                          session: ON DELETE CASCADE removes it with the session, and the
--                          retention sweep (SessionRepository.prune_expired) deletes it in the
--                          same statement that clears the messages of an old session.
--
-- The new table is empty, so the change takes only a short lock.
--
-- DEPLOY ORDER: apply this migration BEFORE the image deploys, with the switch off too. The
-- retention sweep (`prune_expired`) names the table in its one statement, so a gateway without the
-- table fails its sweep. The gateway reads and writes the rows only when
-- AGENT_CONVERSATION_KEEP_TOOL_RESULTS is on, and that setting is off by default.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0058_session_tool_exchanges.sql
--
-- Grants: the explicit GRANT below names the rights that seshat_app needs. The default privileges
-- of 0015 give the same rights, and the GRANT does not rely on them.
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS session_tool_exchanges (
    session_id    UUID NOT NULL REFERENCES sessions (session_id) ON DELETE CASCADE,
    trace_id      TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    messages      JSONB NOT NULL,
    tokens        INTEGER NOT NULL CHECK (tokens >= 0),
    evicted_calls TEXT[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, trace_id)
);

GRANT SELECT, INSERT, UPDATE, DELETE ON session_tool_exchanges TO seshat_app;

COMMIT;
