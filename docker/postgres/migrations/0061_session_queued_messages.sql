-- ===========================================================================
-- Migration: 0061 -- messages that the owner sent while a turn ran (FRE-1997)
--
-- session_queued_messages   One row for each message that the owner sent while a turn of the
--                           session ran. The server is the source of truth, so a reload, a change
--                           of conversation and a second device show the same list.
--
--   state         waiting    sent while a turn runs. It starts the next turn by itself when this
--                            turn ends well.
--                 draft      held. It never starts by itself (after Stop, an error, an unanswered
--                            card, a pending confirmation, or a gateway restart). The owner sends
--                            it with a button.
--                 delivered  a turn took it. The row stays, so that a retry with the same
--                            client_msg_id finds it and does not queue the message a second time.
--   deliver_mode  after_turn    the message starts the next turn (stage 1 of FRE-1997).
--                 running_turn  the message goes to the running turn at a safe point (stage 2).
--                            Stage 1 writes after_turn only. The column is here so that stage 2
--                            needs no second migration. So is `meta`, for what stage 2 records
--                            about the place where the model read the message.
--   client_msg_id the key of idempotence, made by the client for each send. UNIQUE with the
--                 session: a double tap and a retry after a dropped connection give one row.
--   seq           the order of the queue, oldest first. `id` is what the API shows.
--
-- Access: every statement of the gateway filters by user_id, as for the other session tables.
-- There is no row-level security on these tables (there is none on `sessions` either). The grant
-- to seshat_app is explicit below.
--
-- A row lives as long as its session (ON DELETE CASCADE). The retention sweep does not touch the
-- table, so that a gateway without the table does not fail its sweep (see 0058).
--
-- The new table is empty, so the change takes only a short lock.
--
-- DEPLOY ORDER: apply this migration BEFORE the switch AGENT_QUEUED_MESSAGES_ENABLED goes on.
-- With the switch off (the default) no statement of the gateway names the table, so the image may
-- deploy before or after this migration.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0061_session_queued_messages.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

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

-- The list of one session: its waiting and draft rows, oldest first.
CREATE INDEX IF NOT EXISTS ix_session_queued_messages_open
    ON session_queued_messages (session_id, seq)
    WHERE state IN ('waiting', 'draft');

GRANT SELECT, INSERT, UPDATE, DELETE ON session_queued_messages TO seshat_app;

COMMIT;
