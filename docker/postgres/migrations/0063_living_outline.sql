-- ===========================================================================
-- Migration: 0063 -- the living outline (FRE-2004, stage 1: the server)
--
-- One document that the owner and Seshat extend over many conversations. The model never writes
-- the whole document: it adds, corrects, moves or retires one entry at a time (study FRE-1986: a
-- model that rewrites a whole notebook loses most of it). The program renders the document.
--
-- outlines         One document. `visibility` is 'private' (the owner only, the default) or 'group'
--                  (every signed-in user may read it, only the owner changes it). `next_num` is the
--                  counter of the entry numbers.
-- outline_entries  One entry of one outline. `n` is its short number inside the outline (the model
--                  and the page use it, not the UUID). `version` goes up by one with each change.
--                  An operation on an entry needs the version that the caller read.
--                  kind     entry | question | contradiction
--                  state    active | retired | resolved   (an entry is never deleted)
--                  links    the numbers of other entries. A contradiction names the two entries
--                           that disagree. A question may name the entry that it is about.
--                  when_from and when_to hold a date as precise as it is known: a year is stored
--                  as 1 January to 31 December. when_text keeps the words ("about 1987").
-- outline_changes  APPEND ONLY. One row for each change of an entry, with the complete old and new
--                  value. It gives the versions, the undo and "where does this come from". seshat_app
--                  has no UPDATE and no DELETE on it.
--
-- Access: every statement of the gateway reaches an outline through its user_id (the owner), or
-- through visibility = 'group' for a read. There is no row-level security on these tables (there is
-- none on `sessions` either).
--
-- ON DELETE: an outline removes its entries and changes (nothing deletes an outline in this stage).
-- A deleted conversation must not delete entries: outline_changes.session_id is cleared (SET NULL),
-- and nothing else happens.
--
-- Nothing of this goes to R2, to the knowledge graph or to an embedding call.
--
-- The new tables are empty, so the change takes only a short lock.
--
-- DEPLOY ORDER: apply this migration BEFORE the switch AGENT_OUTLINE_ENABLED goes on. With the switch
-- off (the default) no statement of the gateway names a table, so the image may deploy before or
-- after this migration.
--
-- BACKUP: the nightly backup is `pg_dump -Fc` of the whole database, so these tables are in it.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0063_living_outline.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS outlines (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users (user_id),
    title       TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    visibility  TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'group')),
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

-- The explicit rights of the app role. The default privileges of 0015 give more, so the REVOKEs
-- below take the rest away: the change log is append only, and an entry is retired, never deleted.
GRANT SELECT, INSERT, UPDATE ON outlines TO seshat_app;
GRANT SELECT, INSERT, UPDATE ON outline_entries TO seshat_app;
GRANT SELECT, INSERT ON outline_changes TO seshat_app;
REVOKE DELETE ON outlines FROM seshat_app;
REVOKE DELETE ON outline_entries FROM seshat_app;
REVOKE UPDATE, DELETE ON outline_changes FROM seshat_app;

COMMIT;
