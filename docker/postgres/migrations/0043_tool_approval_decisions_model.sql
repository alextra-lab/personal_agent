-- ===========================================================================
-- Migration: 0043 — the owner's model on an approval card's durable decision
--            (ADR-0159 Amendment 1, Q2 / FRE-1824)
--
-- tool_approval_decisions.model_id  The model that the owner chose on a card that offered a choice
--                                   (the card of start_dev_job). NULL for every card with no
--                                   choice, and for every row that exists before this migration.
--
-- A dev_jobs row is created only when its decision row holds the same model_id as the job request
-- (AC-4 of ADR-0159 AC-16), so a forged decision whose model differs from the request creates no
-- job. The gateway writes the column only for a card that offered a choice, so a card of any other
-- tool is unaffected if this migration is not applied yet. Dev jobs need it: apply it before the
-- gateway restarts with the FRE-1824 code.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0043_tool_approval_decisions_model.sql
--
-- Idempotent. Additive: one nullable column. Fresh installs receive this via docker/postgres/init.sql
-- (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE tool_approval_decisions ADD COLUMN IF NOT EXISTS model_id TEXT;

COMMIT;
