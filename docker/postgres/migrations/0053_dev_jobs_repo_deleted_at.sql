-- ===========================================================================
-- Migration: 0053 -- the owner can delete the repo of an old job (ADR-0159 D8.3 / FRE-1976)
--
-- dev_jobs.repo_deleted_at   The time at which the owner deleted the job's repo on GitHub, or NULL.
--                            The job row stays: its cost and history depend on it. The delete sets
--                            the column on every job row of the owner that names the same repo (a
--                            fix job keeps the repo of the job that built the page).
--
-- The column is nullable and has no default, so the change is metadata only. The old gateway image
-- never reads or writes it, so it runs on with the column present.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image of FRE-1976 runs. The new image reads
-- the column in every job card query, and a card then fails without it. No job needs to be idle:
-- ADD COLUMN takes only a short lock on `dev_jobs`.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0053_dev_jobs_repo_deleted_at.sql
--
-- Grants: seshat_app has table-level rights on dev_jobs, so the new column needs no grant.
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS repo_deleted_at TIMESTAMPTZ;

COMMIT;
