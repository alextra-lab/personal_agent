-- ===========================================================================
-- Migration: 0056 -- drop the dead tables captains_log_captures and
--            captains_log_reflections (FRE-1351)
--
-- No code has ever written a row to these two tables. The real Captain's Log
-- store is JSON files on disk (telemetry/captains_log/) plus Elasticsearch
-- (agent-captains-captures-*, agent-captains-reflections-*). The same two names
-- are the data_type names of that store in telemetry/lifecycle.py,
-- lifecycle_manager.py and brainstem/scheduler.py. Those names stay: they
-- archive and purge the disk files, not these tables.
--
-- DESTRUCTIVE, with a guard. The migration counts the rows of each table first.
-- When a table holds a row, it stops with an error and drops nothing. Then it
-- rolls back (psql does this at COMMIT, after the failed statement).
--
-- GRANTS: nothing to change. Migration 0025 grants SELECT to grafana_ro on named
-- tables only, and it names neither of these two (its header names them only as
-- tables that the role must NOT read). A dropped table takes its privileges with it.
-- Do not edit 0025.
--
-- DEPLOY ORDER: deploy the gateway image of FRE-1351 FIRST, then apply this
-- migration. The old image runs a joinability probe that queries both tables. After
-- the drop, the old image marks two checks of the probe yellow until it is replaced.
-- A rollback to the old image after this migration needs the tables back (empty):
-- take the two CREATE TABLE statements from docker/postgres/init.sql at the commit
-- before FRE-1351.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through
-- AGENT_DATABASE_ADMIN_URL, not the app's AGENT_DATABASE_URL (seshat_app cannot
-- run DDL -- FRE-808). Use ON_ERROR_STOP so that psql stops at the guard:
--   psql -v ON_ERROR_STOP=1 \
--     "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0056_drop_dead_captains_log_tables.sql
--
-- Idempotent. Fresh installs never create the tables (docker/postgres/init.sql).
-- ===========================================================================

BEGIN;

DO $$
DECLARE
    tbl text;
    n bigint;
BEGIN
    -- reflections first: it holds a foreign key to captures.
    FOREACH tbl IN ARRAY ARRAY['captains_log_reflections', 'captains_log_captures']
    LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format('SELECT count(*) FROM public.%I', tbl) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION
                    '% holds % row(s); these tables were never written to. Do not drop. Find out who wrote them (FRE-1351).',
                    tbl, n;
            END IF;
        END IF;
    END LOOP;
END
$$;

DROP TABLE IF EXISTS captains_log_reflections;
DROP TABLE IF EXISTS captains_log_captures;

COMMIT;
