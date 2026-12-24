-- ===========================================================================
-- Migration: 0054 -- the program that a finished Rust job offers for download
--                    (ADR-0159 D8.3, status update of 2026-12-24 / FRE-1975)
--
-- dev_job_programs   One row for each job and system. The bytes are in the object store, under
--                    dev-programs/<user id>/<job id>/<system>. The gateway rebuilds the key from
--                    ids, so the row stores no key. The row holds what the job card shows and what
--                    the download checks: the file name, the size, the SHA-256 of the bytes that the
--                    gateway took from the check, and the lowest glibc version that the program
--                    needs. The key (job_id, system) lets one job hold more than one program, one
--                    for each system. Only linux-x86_64 is written today.
--
--                    The rows go with the job row (ON DELETE CASCADE). The owner's delete of the
--                    project removes the object and then the rows, in the same statement that marks
--                    the repo as deleted.
--
-- The new table is empty, so the change takes only a short lock. The old gateway image never reads
-- or writes it, so it runs on with the table present.
--
-- DEPLOY ORDER: apply this migration BEFORE the gateway image of FRE-1975 runs. The new image reads
-- the table in every job card query, and a card then fails without it. No job needs to be idle.
--
-- ADMIN CREDENTIAL: run this migration as the `agent` SUPERUSER, through AGENT_DATABASE_ADMIN_URL,
-- not the app's AGENT_DATABASE_URL (seshat_app cannot run DDL -- FRE-808):
--   psql "$(echo $AGENT_DATABASE_ADMIN_URL | sed 's|postgresql+asyncpg|postgresql|')" \
--     -f docker/postgres/migrations/0054_dev_job_programs.sql
--
-- Grants: seshat_app gets its rights from ALTER DEFAULT PRIVILEGES FOR ROLE agent (init.sql, 0015),
-- because the `agent` role creates the table. seshat_dev_broker gets no grant.
--
-- Idempotent. Fresh installs receive this via docker/postgres/init.sql (empty volume only).
-- ===========================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS dev_job_programs (
    job_id      UUID NOT NULL REFERENCES dev_jobs (id) ON DELETE CASCADE,
    system      TEXT NOT NULL CHECK (system ~ '^[a-z0-9]+-[a-z0-9_]+$'),
    file_name   TEXT NOT NULL CHECK (file_name ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'),
    size_bytes  BIGINT NOT NULL CHECK (size_bytes > 0),
    sha256      TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    libc_floor  TEXT CHECK (libc_floor IS NULL OR libc_floor ~ '^[0-9]+(\.[0-9]+){1,2}$'),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, system)
);

COMMIT;
