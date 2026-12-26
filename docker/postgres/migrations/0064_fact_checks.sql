-- ===========================================================================
-- Migration: 0064 -- the facts check (FRE-2011, the server)
--
-- After an answer is complete, a background job picks up to 3 checkable statements of the answer,
-- looks for sources on the web and marks each statement confirmed, wrong, unclear, "sources give
-- different values" or "no source". It is an aid for the person, not a verdict.
--
-- fact_settings     One row for each user who chose a setting: lookup `on` (check each answer by
--                   itself), `on_demand` (only when the person asks) or `off`. No row reads as
--                   `on_demand`.
-- fact_checks       One row for each answer (with the judge: its deployment key and the two thresholds of the
--                   last run): (session_id, message_id). message_id is the trace id of
--                   the assistant row of the session. `state` is running | done | failed. A failed
--                   check says why in `reason` (restart, crash, daily_limit, search_limit,
--                   model_unavailable, no_search). `searches` counts the web searches of the answer (automatic and
--                   on demand) and `cost_usd` their cost.
-- fact_items        One statement of an answer: the statement, the quote and its position in the stored
--                   answer text (UTF-16 units, NULL when the quote is not found exactly once), the
--                   verdict, the found value or sentence, the sources (title, url, site), and the
--                   decision of the person (open | corrected | kept | unimportant) with the correction.
-- fact_ask_count    The checks on demand for each conversation and day (at most 10 a day).
-- fact_check_spend  The cost of the searches for each user and UTC day, for the daily limit.
--
-- Access: every statement reaches these rows through the user_id (own rows only). Statement text and
-- sources are private to the owner of the conversation. Nothing of this goes to R2, to a log or to a
-- capture.
--
-- ON DELETE: a deleted conversation removes its checks and items (CASCADE). The retention sweep
-- (soft prune) clears the messages of an old conversation and leaves these rows (known gap).
--
-- The new tables are empty, so the change takes only a short lock.
--
-- DEPLOY ORDER: apply this migration BEFORE the switch AGENT_FACT_CHECK_ENABLED goes on. With the
-- switch off (the default) no statement of the gateway names a table, so the image may deploy before or
-- after this migration.
--
-- ADMIN CREDENTIAL: run as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL (seshat_app cannot
-- run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0064_fact_checks.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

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
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (check_id, n)
);

CREATE INDEX IF NOT EXISTS ix_fact_items_user_open
    ON fact_items (user_id, check_id) WHERE decision = 'open';

-- The checks on demand ("Check this"): one search each, counted for each conversation and UTC day.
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

-- The explicit rights of the app role. The default privileges of 0015 give more, so the REVOKEs below
-- take DELETE away: a check is kept (a deleted conversation removes its rows through the FK).
GRANT SELECT, INSERT, UPDATE ON fact_settings, fact_checks, fact_items, fact_check_spend, fact_ask_count TO seshat_app;
REVOKE DELETE ON fact_settings, fact_checks, fact_items, fact_check_spend, fact_ask_count FROM seshat_app;

COMMIT;
