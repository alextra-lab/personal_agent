-- ===========================================================================
-- Migration: 0046 — the job budget grows in steps that the owner approves (ADR-0159 Amendment 1,
--                   A1 and A5 / FRE-1826)
--
-- dev_job_tokens   gets the job's caps and the pause record. The broker reads them and cannot
--                  change the caps:
--                    start_cap_usd  the cap that the job started with. Never changes.
--                    job_cap_usd    the cap now: the start cap plus the approved steps. Only the
--                                   gateway's Extend transaction raises it. The broker role has
--                                   no UPDATE grant on it (A1.9).
--                    pause_*        written by the broker when a call does not fit a cap (A1.2):
--                                   the token goes from `active` to `paused`, with the reason
--                                   `budget_step` and the amount that the cap lacks.
--                  The status CHECK accepts `paused`. The stop-reason CHECK accepts
--                  `cost_gate_denied` (A1.10).
-- dev_month_caps   One row per UTC month with an approved month step: the month's ceiling.
--                  Only the gateway writes it. A month with no row has the broker.yaml ceiling.
-- dev_job_pauses   One row per pause of a job: the step number, the cap that binds, the amounts.
--                  The gateway's job supervisor writes it (A1.4).
-- dev_job_extensions
--                  One row per answer to a pause: `extend` or `stop`, the job and month amounts,
--                  the owner. Unique for each job and step, so a second answer or a late Extend
--                  fails (A1.6, A1.7, A1.8). Only the PWA answer path writes an `extend`.
-- dev_jobs         gets the state `awaiting_budget` (an active state: the one-job index counts
--                  it) and `paused_seconds`, the time that the job waited for an answer. That time
--                  does not count against the job's time limit (A1.7).
--
-- The broker's role seshat_dev_broker gets SELECT on dev_month_caps and an UPDATE on the pause
-- columns of dev_job_tokens. It gets no grant on dev_job_pauses and dev_job_extensions, and none
-- on the cap columns. The app role seshat_app gets its grants from the ALTER DEFAULT PRIVILEGES
-- FOR ROLE agent of init.sql / 0015.
--
-- DEPLOY ORDER: apply this migration after 0045 and BEFORE the broker and gateway images with
-- FRE-1826 run. Apply it with no job running: a token row that exists now gets the start cap of
-- USD 5 as its default, and a job that runs under the old code has its own cap in memory.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0046_dev_job_budget_steps.sql
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

-- ---- dev_job_tokens: the caps and the pause record -------------------------------------------
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS start_cap_usd NUMERIC(12, 6) NOT NULL DEFAULT 5;
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS job_cap_usd NUMERIC(12, 6) NOT NULL DEFAULT 5;
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS pause_reason TEXT;
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS pause_job_overflow_usd NUMERIC(12, 6);
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS pause_month_overflow_usd NUMERIC(12, 6);
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS pause_month DATE;
ALTER TABLE dev_job_tokens ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ;

ALTER TABLE dev_job_tokens DROP CONSTRAINT IF EXISTS dev_job_tokens_status_check;
ALTER TABLE dev_job_tokens ADD CONSTRAINT dev_job_tokens_status_check
    CHECK (status IN ('active', 'paused', 'stopped', 'revoked'));
ALTER TABLE dev_job_tokens DROP CONSTRAINT IF EXISTS dev_job_tokens_stop_reason_check;
ALTER TABLE dev_job_tokens ADD CONSTRAINT dev_job_tokens_stop_reason_check
    CHECK (stop_reason IN ('cap_reached', 'cost_unknown', 'cost_gate_denied'));
ALTER TABLE dev_job_tokens DROP CONSTRAINT IF EXISTS dev_job_tokens_pause_reason_check;
ALTER TABLE dev_job_tokens ADD CONSTRAINT dev_job_tokens_pause_reason_check
    CHECK (pause_reason IN ('budget_step'));

-- ---- dev_month_caps, dev_job_pauses, dev_job_extensions ---------------------------------------
CREATE TABLE IF NOT EXISTS dev_month_caps (
    month_start DATE PRIMARY KEY,
    cap_usd     NUMERIC(12, 6) NOT NULL CHECK (cap_usd > 0),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dev_job_pauses (
    job_id           UUID NOT NULL,
    step             INTEGER NOT NULL CHECK (step >= 1),
    binding_cap      TEXT NOT NULL CHECK (binding_cap IN ('job', 'month')),
    needed_usd       NUMERIC(12, 6) NOT NULL CHECK (needed_usd > 0),
    job_amount_usd   NUMERIC(12, 6) NOT NULL CHECK (job_amount_usd >= 0),
    month_amount_usd NUMERIC(12, 6) NOT NULL CHECK (month_amount_usd >= 0),
    month_start      DATE NOT NULL,
    started_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, step)
);

CREATE TABLE IF NOT EXISTS dev_job_extensions (
    job_id           UUID NOT NULL,
    step             INTEGER NOT NULL CHECK (step >= 1),
    decision         TEXT NOT NULL CHECK (decision IN ('extend', 'stop')),
    job_amount_usd   NUMERIC(12, 6) NOT NULL CHECK (job_amount_usd >= 0),
    month_amount_usd NUMERIC(12, 6) NOT NULL CHECK (month_amount_usd >= 0),
    -- NULL for a stop that the system wrote: no answer in 15 minutes, a token stop, recovery.
    user_id          UUID,
    created_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, step),
    CHECK (decision = 'extend' OR (job_amount_usd = 0 AND month_amount_usd = 0)),
    CHECK (decision <> 'extend' OR user_id IS NOT NULL)
);

-- ---- dev_jobs: the state and the paused time -------------------------------------------------
ALTER TABLE dev_jobs ADD COLUMN IF NOT EXISTS paused_seconds DOUBLE PRECISION NOT NULL DEFAULT 0;

ALTER TABLE dev_jobs DROP CONSTRAINT IF EXISTS dev_jobs_state_check;
ALTER TABLE dev_jobs ADD CONSTRAINT dev_jobs_state_check CHECK (state IN (
    'queued', 'running', 'awaiting_budget', 'checking', 'delivering', 'succeeded', 'failed',
    'failed_check', 'cap_reached', 'cost_unknown', 'timed_out', 'cancelled'
));

DROP INDEX IF EXISTS dev_jobs_one_active;
CREATE UNIQUE INDEX dev_jobs_one_active ON dev_jobs ((true))
    WHERE state IN ('queued', 'running', 'awaiting_budget', 'checking', 'delivering');

-- ---- the broker's grants ----------------------------------------------------------------------
GRANT UPDATE (
    pause_reason, pause_job_overflow_usd, pause_month_overflow_usd, pause_month, paused_at
) ON dev_job_tokens TO seshat_dev_broker;
GRANT SELECT ON dev_month_caps TO seshat_dev_broker;

COMMIT;
