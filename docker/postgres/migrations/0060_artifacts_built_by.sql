-- ===========================================================================
-- Migration: 0060 -- the models that built a page, in order (FRE-1999)
--
-- artifacts.built_by
--     TEXT[], the ordered catalog keys of the models that built and changed the page. The first
--     is the builder (artifact_draft) or the answering model (artifact_write, workspace_publish).
--     A model that rebuilt and published a page of the same session and slug later comes after
--     it, with no repeat of the last one: ARRAY['model-a', 'model-b'] shows as "model-a, changed
--     by model-b". The default is an empty array, so a row that exists before this migration
--     holds no model, and the app shows none for it. artifacts.created_by is not usable: it is
--     CHECK-limited to 'agent' or 'user'.
--
-- The column has a constant default, so the change takes only a short lock and rewrites no row.
-- The grants of the table cover the new column.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image of FRE-1999 deploys. That image
-- names the column in every artifact write and in the artifact list, so without the column
-- every artifact write and the list fail until the migration runs. The old image does not name
-- the column, so the migration is safe to run first.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0060_artifacts_built_by.sql
--
-- Idempotent. Fresh installs receive the column via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE artifacts
    ADD COLUMN IF NOT EXISTS built_by TEXT[] NOT NULL DEFAULT '{}';

COMMIT;
