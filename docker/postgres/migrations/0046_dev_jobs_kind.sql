-- ===========================================================================
-- Migration: 0046 — the kind of a dev-agent job (ADR-0159 Amendment 1 A3 / FRE-1827)
--
-- dev_jobs.kind   What the job builds:
--                   'page'   = an interactive HTML page (D1, D7). Every job before this migration.
--                   'python' = a Python program, a uv project with its own tests (A3.4). It
--                              publishes no artifact. A passing job moves `main` of its repo.
--
-- A Python job takes mode 'build' only (A3.1): it publishes no artifact that a fix could name.
-- The table refuses the pair, as a second guard behind the tool.
--
-- (0045 belongs to FRE-1826, which runs in parallel.)
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image with FRE-1827 runs. The new code
-- reads and writes this column. Without it every job query, every job card and every job
-- creation fails.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0046_dev_jobs_kind.sql
--
-- Idempotent. Additive: one column with a default, so every existing row is a 'page' job. Fresh
-- installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'page';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'dev_jobs'::regclass AND conname = 'dev_jobs_kind_check'
    ) THEN
        ALTER TABLE dev_jobs
            ADD CONSTRAINT dev_jobs_kind_check CHECK (kind IN ('page', 'python'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'dev_jobs'::regclass AND conname = 'dev_jobs_python_is_build'
    ) THEN
        ALTER TABLE dev_jobs
            ADD CONSTRAINT dev_jobs_python_is_build CHECK (kind <> 'python' OR mode = 'build');
    END IF;
END
$$;

COMMIT;
