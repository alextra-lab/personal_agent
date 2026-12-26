-- Migration 0067: sessions.outline (FRE-2015)
--
-- The outline of one conversation: a numbered list of topics that the person builds with Seshat, by
-- words. One small JSON value: a list of {text, done, sub: [{text, done}]}, at most two levels and 60
-- items. NULL means that the conversation has no outline (every old conversation).
--
-- It goes away with its conversation: the row is deleted, or the retention sweep (prune_expired)
-- sets the value to NULL.
--
-- Only the statements of personal_agent.service.session_outline name the column. SessionModel does
-- not, so a gateway that runs before this migration breaks only the outline, not the other reads of
-- sessions. The sweep names it, so apply the migration BEFORE the gateway is rebuilt.
--
-- Run as the `agent` superuser through AGENT_DATABASE_ADMIN_URL (the restricted app role cannot run
-- DDL -- FRE-808). Idempotent. No Alembic (project policy): the schema also lives in init.sql.
--
-- The migration 0063 (tables outlines, outline_entries, outline_changes of FRE-2004) stays. The
-- tables are empty and nothing reads them any more.

ALTER TABLE sessions
    ADD COLUMN IF NOT EXISTS outline JSONB;
