-- ===========================================================================
-- Migration: 0059 -- the short version of a large tool result (FRE-1993)
--
-- session_tool_exchanges.short_versions
--     One JSONB object for each exchange: stored call id -> the text of the short version that
--     the local model wrote for that result. The default is an empty object. A version is
--     written once, after the turn, and only for a result that is not marked as evicted and has
--     no version (SessionRepository.add_short_version). When the history limit evicts the result,
--     the version takes the place of the one line. The mark of an eviction removes a version
--     that arrived after the load that made the mark, so a line that was sent never changes.
--     The row, with its versions, goes with its session (ON DELETE CASCADE and the retention
--     sweep of 0058).
--
-- The column has a constant default, so the change takes only a short lock and rewrites no row.
--
-- DEPLOY ORDER: apply this migration BEFORE the switch AGENT_CONVERSATION_SHORT_VERSIONS goes on.
-- With the switch off (the default), no statement of the gateway names the column, so the image
-- may deploy before or after this migration.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0059_session_tool_exchanges_short_versions.sql
--
-- The grants of 0058 cover the new column (they are table grants).
--
-- Idempotent. Fresh installs receive the column via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE session_tool_exchanges
    ADD COLUMN IF NOT EXISTS short_versions JSONB NOT NULL DEFAULT '{}'::jsonb;

COMMIT;
