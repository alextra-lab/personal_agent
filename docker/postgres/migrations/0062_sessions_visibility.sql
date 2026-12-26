-- Migration 0062: sessions.visibility (FRE-674)
--
-- The value of one conversation: 'private' (the default) or 'group'. A new conversation is
-- private. Its user may choose 'group' before the first message; after that the value is
-- fixed (the server refuses a change). The memory that comes from a conversation (turns,
-- session label and digest, entities) carries the matching mark in the graph: 'private:<user>'
-- or 'group'.
-- The application writes the value explicitly on every session it creates. The default
-- backfills the rows that exist before this migration: every old conversation is private.
--
-- Run as the `agent` superuser through AGENT_DATABASE_ADMIN_URL (the restricted app role
-- cannot run DDL -- FRE-808). Run it BEFORE the seshat-gateway rebuild: SessionModel names the
-- column, so every ORM read of sessions fails until it exists.
-- Idempotent: ADD COLUMN IF NOT EXISTS, and the check is added only when absent.
-- No Alembic (project policy): schema lives in init.sql + ordered migrations.

ALTER TABLE sessions
    ADD COLUMN IF NOT EXISTS visibility VARCHAR(16) NOT NULL DEFAULT 'private';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_sessions_visibility'
          AND conrelid = 'sessions'::regclass
    ) THEN
        ALTER TABLE sessions
            ADD CONSTRAINT ck_sessions_visibility
            CHECK (visibility IN ('private', 'group'));
    END IF;
END $$;
