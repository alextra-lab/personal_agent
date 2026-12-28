-- 0068: the facts check in rounds of three (FRE-2031). Each check stores what the later decision needs, and the
-- list that is still to check, so that a check that waited or that a restart stopped goes on where it was.
--
-- fact_checks.plan         The statements still to check, in order: a JSON list of {"statement", "quote", "main",
--                          "relevance"}. They all passed the privacy guard when the list was made. NULL: no list
--                          is waiting (a check of before this migration, or a check that finished). The text of a
--                          statement is as private as an item.
-- fact_checks.listed       How many statements the list held, before the cap and the guard.
-- fact_checks.rounds       How many rounds ran (one round checks up to 3 statements).
-- fact_checks.not_checked  Statements that were listed and not checked, counted by the reason and the relevance:
--                          {"cap": {"core": 0, "act": 1, "detail": 4}, "private": {...}, "below_limit": {...}}.
--                          Counts only. No text.
-- fact_items.relevance     core | act | detail. NULL for an item of before this migration and for "Check this".
-- fact_items.round         The round that checked it (1 for the first). NULL before this migration.
-- fact_items.cost_usd      The cost of the search of this statement.
-- fact_items.seconds       The time of this statement (query, search, judges, deciding sentence).
--
-- Every column is nullable or has a constant default, so the change takes a short lock and rewrites no row. The
-- app role has SELECT, INSERT and UPDATE on both tables already (0064).
--
-- DEPLOY ORDER: apply this migration BEFORE the new image runs with AGENT_FACT_CHECK_ENABLED on. Run it as the
-- `agent` superuser (AGENT_DATABASE_ADMIN_URL). It can run again without harm.

BEGIN;

ALTER TABLE fact_checks ADD COLUMN IF NOT EXISTS plan JSONB;
ALTER TABLE fact_checks ADD COLUMN IF NOT EXISTS listed INTEGER NOT NULL DEFAULT 0 CHECK (listed >= 0);
ALTER TABLE fact_checks ADD COLUMN IF NOT EXISTS rounds INTEGER NOT NULL DEFAULT 0 CHECK (rounds >= 0);
ALTER TABLE fact_checks ADD COLUMN IF NOT EXISTS not_checked JSONB;

ALTER TABLE fact_items ADD COLUMN IF NOT EXISTS relevance TEXT
    CHECK (relevance IS NULL OR relevance IN ('core', 'act', 'detail'));
ALTER TABLE fact_items ADD COLUMN IF NOT EXISTS round INTEGER CHECK (round IS NULL OR round >= 1);
ALTER TABLE fact_items ADD COLUMN IF NOT EXISTS cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0);
ALTER TABLE fact_items ADD COLUMN IF NOT EXISTS seconds DOUBLE PRECISION NOT NULL DEFAULT 0;

COMMIT;
