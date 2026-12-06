-- ===========================================================================
-- Migration: 0047 -- the planned repo name of a dev-agent job (ADR-0159 D8.3 / FRE-1828)
--
-- dev_jobs.planned_repo   The repo name that the approval card showed:
--                           <type>-<name>-<8 hex of the job id>, for example
--                           'script-akamai-threat-scan-6d94d440'.
--                         The gateway names the repo before the card (the card shows the final
--                         name and the approval hash covers it). `prepare` creates that repo and
--                         then stores it in `repo`, as before. `repo` stays NULL until `prepare`
--                         has stored it, so nothing that reads `repo` changes.
--                         NULL for every job before this migration: `prepare` names those
--                         'page-<8 hex>'.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image with FRE-1828 runs. The new code
-- reads and writes this column. Without it every job query, every job card and every job
-- creation fails.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0047_dev_jobs_planned_repo.sql
--
-- Idempotent. Additive: one nullable column. Fresh installs receive this via
-- docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS planned_repo TEXT;

COMMIT;
