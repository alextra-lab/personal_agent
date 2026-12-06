-- ===========================================================================
-- Migration: 0044 — why the save step of a dev-agent job gave no save commit (ADR-0159
--                   Amendment 1 A2 / FRE-1822)
--
-- dev_jobs.save_problem   At every end state after the agent ran, the handoff saves the agent's
--                         uncommitted files as one save commit (A2.2). When that step fails, passes
--                         a limit or reaches its time limit, the gateway keeps the agent's last
--                         commit and records why:
--                           'save_too_large' = the files to save pass the total size limit, the
--                                              file count limit, or the bundle size cap
--                           'save_failed'    = the step failed, timed out, or its bundle did not
--                                              pass the gateway's check
--                           NULL             = the save worked, or there was nothing to save
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image with FRE-1822 runs. The new code
-- reads and writes this column. Without it every job card query and every handoff fails.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0044_dev_jobs_save_problem.sql
--
-- Idempotent. Additive: one nullable column, no rewrite of existing rows. Fresh installs receive
-- this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS save_problem TEXT;

COMMIT;
