-- ===========================================================================
-- Migration: 0048 -- coding-agent telemetry (ADR-0159 / FRE-1831)
--
-- dev_job_calls.cached_tokens   The input tokens that the provider reported as read from its prompt
--                               cache, for this call. NULL means the provider reported no count
--                               (or the call had none). 0 means the provider reported zero. The
--                               broker writes it in the settle, in its own savepoint, so a failed
--                               write never fails the settle.
-- dev_jobs.phase_seconds        One duration in seconds per phase of the job (queued, prepare,
--                               agent_run, budget_pause, stop, save, fetch, check, delivery,
--                               cleanup), as a JSON object. NULL for a job that no supervisor ran
--                               from start to end (every job before this migration, a recovered job).
-- dev_jobs.agent_test_runs      The number of shell actions of the agent that ran a test program
--                               (pytest and the like), how many of them ended with a non-zero exit
-- dev_jobs.agent_test_failures  code, and how many had a result that the exit code does not tell
-- dev_jobs.agent_test_unknown   (the test program had a pipe or a list operator after it, so the
--                               exit code is the one of a later command). Unknown runs are in
--                               agent_test_runs and not in agent_test_failures. NULL when not
--                               recorded.
--
-- Three views for the Grafana Postgres datasource. grafana_ro (SELECT only) gets the views and no
-- table: dev_jobs holds the owner's task text and check output, which a Viewer must not read.
--   dev_job_overview        one row per job: the end state, the cost, the times, the phases.
--   dev_job_call_overview   one row per model call: the tokens (with the cache count) and the cost.
--   dev_job_check_steps     one row per check step: its name and whether it passed.
--
-- DEPLOY ORDER: apply this migration BEFORE the broker image and the gateway image with FRE-1831
-- run. The broker's settle and the gateway's end-of-job write both name the new columns. They
-- survive a missing column (each write has its own savepoint and only logs the error), but they
-- record nothing until the migration is applied. The Grafana panels need the views.
--
-- WHEN TO RUN: when no coding-agent job is active. ALTER TABLE dev_jobs waits for every open
-- transaction on the table, and a fenced job holds a row lock on its dev_jobs row for the length
-- of its end-of-job step. A job that is active makes the ALTER wait (and every new query on
-- dev_jobs waits behind the ALTER). Check `SELECT count(*) FROM dev_jobs WHERE state IN
-- ('queued', 'running', 'awaiting_budget', 'checking', 'delivering')` first, and run the
-- migration when the count is 0.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0048_dev_job_telemetry.sql
--
-- seshat_dev_broker already holds table-grain SELECT, INSERT and UPDATE on dev_job_calls, so the
-- new column needs no grant, and the broker gains no write on a cap table.
--
-- Idempotent. Additive: four nullable columns and three views. Fresh installs receive this via
-- docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_job_calls
    ADD COLUMN IF NOT EXISTS cached_tokens INTEGER
        CHECK (cached_tokens IS NULL OR cached_tokens >= 0);

ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS phase_seconds JSONB;
ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS agent_test_runs INTEGER;
ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS agent_test_failures INTEGER;
ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS agent_test_unknown INTEGER;

CREATE OR REPLACE VIEW dev_job_overview AS
SELECT id AS job_id, kind, mode, state, model_id, spend_usd, created_at, started_at, ended_at,
       paused_seconds, phase_seconds, agent_test_runs, agent_test_failures, agent_test_unknown
  FROM dev_jobs;

CREATE OR REPLACE VIEW dev_job_call_overview AS
SELECT call_id, job_id, model_key, status, input_tokens, output_tokens, cached_tokens,
       settled_usd, created_at, settled_at
  FROM dev_job_calls;

CREATE OR REPLACE VIEW dev_job_check_steps AS
SELECT j.id AS job_id, j.ended_at, s.step_no::int AS step_no, s.step ->> 'name' AS step,
       (s.step ->> 'passed')::boolean AS passed
  FROM dev_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.check_result -> 'steps') WITH ORDINALITY AS s (step, step_no)
 WHERE jsonb_typeof(j.check_result -> 'steps') = 'array';

GRANT SELECT ON dev_job_overview, dev_job_call_overview, dev_job_check_steps TO grafana_ro;

COMMIT;
