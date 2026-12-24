-- ===========================================================================
-- Migration: 0055 -- drop route_traces.thinking_enabled (FRE-1422 / FRE-1982)
--
-- route_traces.thinking_enabled   Always NULL. The assembler wrote None because no reliable
--                                 turn-level signal for extended thinking exists. The stored
--                                 effort level (route_traces.seshat_effort) replaced it. No
--                                 reader uses the column: the code, the schema reference and the
--                                 Grafana dashboards do not name it.
--
-- DESTRUCTIVE but lossless: every row holds NULL in this column, so the drop removes no data.
-- The change is metadata only. DROP COLUMN takes a short ACCESS EXCLUSIVE lock on route_traces.
--
-- DEPLOY ORDER: deploy the gateway image of FRE-1982 FIRST, then apply this migration. The old
-- image names the column in its INSERT. After the drop, the old image fails every route-trace
-- write. The new image does not name the column, so it runs with the column present or absent.
-- A rollback to the old image after this migration needs the column back:
--   ALTER TABLE route_traces ADD COLUMN thinking_enabled BOOLEAN;
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0055_route_traces_drop_thinking_enabled.sql
--
-- Idempotent. Fresh installs receive the table without the column via docker/postgres/init.sql.
-- ===========================================================================

BEGIN;

ALTER TABLE route_traces DROP COLUMN IF EXISTS thinking_enabled;

COMMIT;
