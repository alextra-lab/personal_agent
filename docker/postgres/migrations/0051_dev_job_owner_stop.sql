-- ===========================================================================
-- Migration: 0051 — the owner can stop a running job (ADR-0159 Amendment 2, A6 / FRE-1948)
--
-- dev_job_tokens   The stop-reason CHECK accepts `owner_stop`. The owner's Stop button on the job
--                  card sets a running or paused token to `stopped` with this reason. The
--                  broker then refuses the next model call, and the supervisor reads the stop on
--                  its next lease renewal, like a `cap_reached` stop (D5.8).
-- dev_jobs         The state CHECK accepts `stopped_by_owner`: the end state of a job that the
--                  owner stopped. The agent's work is saved on the job branch, as at every stop
--                  (A2.1). The state does not hold the one-job slot, so the index
--                  `dev_jobs_one_active` does not change.
--
-- The broker's grants do not change: it never writes `owner_stop`. The gateway's role writes it.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image of FRE-1948 runs. A gateway that
-- runs before it fails the CHECK when the owner taps Stop (the tap then answers `error`; the job
-- goes on). The broker needs no new image and no restart. Apply it with no job running: the
-- ALTER of the state CHECK takes a short lock on `dev_jobs`.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0051_dev_job_owner_stop.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

ALTER TABLE dev_job_tokens DROP CONSTRAINT IF EXISTS dev_job_tokens_stop_reason_check;
ALTER TABLE dev_job_tokens ADD CONSTRAINT dev_job_tokens_stop_reason_check
    CHECK (stop_reason IN ('cap_reached', 'cost_unknown', 'cost_gate_denied', 'owner_stop'));

ALTER TABLE dev_jobs DROP CONSTRAINT IF EXISTS dev_jobs_state_check;
ALTER TABLE dev_jobs ADD CONSTRAINT dev_jobs_state_check CHECK (state IN (
    'queued', 'running', 'awaiting_budget', 'checking', 'delivering', 'succeeded', 'failed',
    'failed_check', 'cap_reached', 'cost_unknown', 'timed_out', 'cancelled', 'stopped_by_owner'
));

COMMIT;
