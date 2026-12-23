-- ===========================================================================
-- Migration: 0052 — two more kinds of dev-agent job (ADR-0159 Amendment 2, B1 / FRE-1963)
--
-- dev_jobs.kind   Gains 'rust' and 'go' next to 'page' and 'python'. A Rust or Go job builds a
--                 program with its own tests and publishes no artifact, as a Python job does.
--
-- Only a page may take mode 'fix' (it is the only kind with an artifact that a fix can name). The
-- constraint dev_jobs_python_is_build, from migration 0045, keeps its name and now says
-- `kind = 'page' OR mode = 'build'`, so it refuses 'fix' for every other kind. The name stays so
-- that a tool or test that reads the constraint name finds the same one.
--
-- The code refuses a 'rust' or 'go' job before the card until its stage is live (FRE-1964 to
-- FRE-1968), so no such row exists after this migration. The table takes them already, so a later
-- stage needs no second migration.
--
-- DEPLOY ORDER: the gateway image of FRE-1963 writes no new kind, so the order of this migration and
-- that image does not matter for stage 1. Apply it BEFORE the image of stage 4 (FRE-1966), which is
-- the first one that writes a 'rust' job.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0052_dev_job_toolchain_kinds.sql
--
-- Idempotent. Catalog-only for the data: the two constraints are dropped and added again in one
-- transaction. Existing rows are 'page' and 'python' jobs and satisfy both. The ALTER takes a
-- short lock on `dev_jobs`, so apply it with no job running. Fresh installs receive this via
-- docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_jobs DROP CONSTRAINT IF EXISTS dev_jobs_kind_check;
ALTER TABLE dev_jobs ADD CONSTRAINT dev_jobs_kind_check
    CHECK (kind IN ('page', 'python', 'rust', 'go'));

ALTER TABLE dev_jobs DROP CONSTRAINT IF EXISTS dev_jobs_python_is_build;
ALTER TABLE dev_jobs ADD CONSTRAINT dev_jobs_python_is_build
    CHECK (kind = 'page' OR mode = 'build');

COMMIT;
