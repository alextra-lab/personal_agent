-- ===========================================================================
-- Migration: 0066 -- pictures in the chat (FRE-2006)
--
-- When the person asks to see something, the tool show_pictures searches Brave Image Search, fetches
-- each picture on the server, writes it new as WebP (no metadata, at most 1280 px) and stores it here.
-- The app loads a picture from the gateway only, and only the owner of the conversation reads it.
--
-- chat_pictures    One row for each picture place of an answer: (session_id, trace_id, position).
--                  status `ok` holds the WebP bytes. status `failed` holds no bytes: the place shows the
--                  title and the link only (the picture could not be fetched or was refused).
--                  status `expired` is what the sweep leaves after `expires_at` (default 7 days: the terms of
--                  Brave allow transient storage of search results only): no bytes, no title, no site, no link,
--                  no subject. The app shows "Pictures expired. Ask again to see them." and nothing else.
--                  `subject` is what the person asked for (the order of the subjects is the order of the
--                  positions). `expires_at` is the end of the retention (default 7 days).
--
-- Access: every read names the user_id of the ROW (own rows only), not the visibility of the
-- conversation. A conversation that is visible to a group does not share its pictures.
-- Nothing of this goes to R2, to a log, to a capture, to an artifact or to a share link.
--
-- ON DELETE: a deleted conversation removes its pictures (CASCADE). The retention sweep of the sessions
-- is a soft prune, which does not delete the row of the session, so the sweep of the pictures acts too: a
-- row past expires_at is cleared to status `expired` (it keeps nothing of the search result), and a row of
-- a purged session (sessions.purged_at) is deleted.
--
-- The new table is empty, so the change takes only a short lock.
--
-- DEPLOY ORDER: apply this migration BEFORE the switch AGENT_PICTURES_ENABLED goes on. With the switch
-- off (the default) no statement of the gateway names the table, except the sweep of the retention,
-- which is guarded by the same switch.
--
-- ADMIN CREDENTIAL: run as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL (seshat_app cannot
-- run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0066_chat_pictures.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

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

COMMIT;
