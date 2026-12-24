-- ===========================================================================
-- Migration: 0057 -- the broker reads the owner's price and cap overrides (FRE-1988)
--
-- The owner edits a price or a cap in the PWA settings menu. The edit is a row of settings_overrides
-- (FRE-1722, FRE-1724). The dev broker is a second process and holds no grant on that table (it holds
-- no secret rows: the table also holds hidden settings), so it never saw an edit:
--   * the model price that it books and reserves stayed the file price, while the gateway's
--     start_dev_job card showed the edited one: two values for one price (the FRE-1927 failure);
--   * CostGate._add_stored_caps failed in the broker with "permission denied for table
--     settings_overrides" at each start (cost_gate_stored_caps_unread), so an edited cap did not bind.
--
-- broker_overrides   The rows that the broker needs and no other: `deployment.*` (a catalog edit,
--                    which carries the prices) and `cap.*` (a budget cap). The view runs with the
--                    rights of its owner, so the broker reads these rows through it and still has
--                    no grant on the table. The columns are parameter and value.
-- seshat_dev_broker  gets SELECT on the view. The view names no row of another family.
--
-- DEPLOY ORDER: apply this migration, then deploy the broker image. The old broker image does not
-- read the view. The new image, with no view, logs a warning and keeps the file values (the state
-- before this change).
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0057_broker_override_view.sql
--
-- Idempotent. Rollback: DROP VIEW broker_overrides. Fresh installs receive the view via
-- docker/postgres/init.sql.
-- ===========================================================================

BEGIN;

CREATE OR REPLACE VIEW broker_overrides AS
    SELECT parameter, value
    FROM settings_overrides
    WHERE parameter LIKE 'deployment.%' OR parameter LIKE 'cap.%';

GRANT SELECT ON broker_overrides TO seshat_dev_broker;

COMMIT;
