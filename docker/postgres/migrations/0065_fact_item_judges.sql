-- 0065: the verdict and the probabilities of each judge, stored with a facts-check item (FRE-2011, trial of
-- a second judge).
--
-- fact_items.judges  NULL for an item of before this migration. Else a JSON list with one entry for each judge
--                    that read the item: {"name", "verdict", "against", "for", "readings", "more"}. "name" is
--                    the key of the deployment in config/models.yaml. "readings" and "more" hold the
--                    probabilities [supported, contradicted, not_settled] of the passages 1 to 3 and, for the
--                    safe loop, of the passages 4 to 6. No statement text and no page text.
--
-- The column is nullable and has no default, so the change takes only a short lock and no row is rewritten.
-- The app role has UPDATE on fact_items already (0064).
--
-- DEPLOY ORDER: apply this migration BEFORE the new image runs with AGENT_FACT_CHECK_ENABLED on. Run it as the
-- `agent` superuser (AGENT_DATABASE_ADMIN_URL).

BEGIN;

ALTER TABLE fact_items ADD COLUMN IF NOT EXISTS judges JSONB;

COMMIT;
