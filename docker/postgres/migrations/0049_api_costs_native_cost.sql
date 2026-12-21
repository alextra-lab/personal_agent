-- ===========================================================================
-- Migration: 0049 -- api_costs native amount and currency (ADR-0120 T0 / FRE-899)
--
-- api_costs.cost_native    The amount the vendor billed, in cost_currency. The EUR embedders
--                          (OVH, and the Scaleway fallback) bill EUR; cost_usd holds that amount
--                          converted at write time with settings.eur_usd_rate. NULL means the call
--                          was billed in USD, and cost_usd is the bill.
-- api_costs.cost_currency  ISO 4217 code of cost_native ('EUR'). NULL together with cost_native.
--
-- Both columns are nullable with no default: this is a metadata-only change, and no existing row
-- is rewritten. Every row before this migration has NULL in both. The table grants of seshat_app
-- and grafana_ro cover the new columns.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image with FRE-899 runs. The embedding
-- cost write names the two columns. Without them that INSERT fails, and the cost row is lost
-- (logged as cost_recording_failed). Every other api_costs INSERT is unchanged and does not
-- need this migration.
--
-- Idempotent. Run as the agent superuser (AGENT_DATABASE_ADMIN_URL), not as seshat_app.
-- ===========================================================================

ALTER TABLE api_costs
    ADD COLUMN IF NOT EXISTS cost_native DECIMAL(18, 12),
    ADD COLUMN IF NOT EXISTS cost_currency VARCHAR(3);
