-- ---------------------------------------------------------------------------
-- Migration: 0050 — seshat_diag_ro, a full-read, zero-write diagnostic role (FRE-1490)
--
-- Owner-directed 2026-09-11 ("Create a read only full access account"). This is the second
-- attempt. The first (closed PR #1127, migration text 0032) had four defects; each is fixed
-- below and each has a test in tests/scripts/test_fre1490_diag_readonly_live.py.
--
-- WHY THIS EXISTS
-- A session that diagnoses live behaviour reads across the whole database. Every one of those
-- reads ran as `agent`, a superuser, so only the typed command stood between a SELECT and a
-- DROP. A permission pattern cannot close that gap (`psql -U a -U b` connects as b; `-c '\! id'`
-- runs a shell), so the guarantee has two parts: this role, and the wrapper
-- scripts/diag/seshat-diag, which fixes the user, the database and the transaction mode. Read
-- docs/reference/READ_ONLY_DIAGNOSTICS.md for what each part blocks.
--
-- WHY NOT REUSE grafana_ro
-- grafana_ro (migration 0025) is table-grain by deliberate convention. It cannot read 8 tables
-- and would hide every new table from diagnosis. Widening it would enlarge what a leaked
-- Grafana credential reaches, so this is a separate role.
--
-- SCOPE
-- SELECT on all tables and sequences in public and sysgraph, present and future. No INSERT,
-- UPDATE, DELETE, TRUNCATE or DDL on a persistent object. Not a superuser, no membership, no
-- BYPASSRLS, no password.
--
-- DEFECTS OF THE FIRST ATTEMPT, AND THE FIX
-- 1. `lo_create(0)` succeeded. EXECUTE on lo_create, lo_creat and lo_from_bytea is granted to
--    PUBLIC by default, and a REVOKE from one role cannot remove a grant that comes through
--    PUBLIC. Fixed below: REVOKE FROM PUBLIC, then GRANT back to seshat_app. This is a global
--    change. Nothing in src/ uses large objects. The other roles (grafana_ro, sysgraph_role,
--    recall_role, seshat_dev_broker) lose the right to create one. `agent` is a superuser and
--    keeps it.
-- 2. `ALTER ROLE CURRENT_USER SET ...` and `... PASSWORD ...` succeeded. PostgreSQL lets every
--    role change its own settings and password, and no grant removes that. Two things close it.
--    There is NO password, so the role cannot pass the `host all all all scram-sha-256` line:
--    the network path stays closed without a secret, and the local socket is `trust` inside the
--    container. And the role's default_transaction_read_only is on, so each of these statements
--    fails with "cannot execute ALTER ROLE in a read-only transaction". That second part is
--    only a default. `COMMIT; BEGIN READ WRITE; ALTER ROLE ...` leaves it, and so does a client
--    startup option (PGOPTIONS='-c default_transaction_read_only=off'); both were observed on the
--    test stack. The wrapper closes it (one statement, inside BEGIN TRANSACTION READ ONLY, no
--    startup option). Do not describe the role alone as a boundary against a self-ALTER.
-- 3. Future sysgraph tables were unreadable. Every sysgraph table is owned by sysgraph_role, not
--    by agent, and ALTER DEFAULT PRIVILEGES FOR ROLE agent grants nothing there (migration 0025
--    says so). Fixed below with FOR ROLE sysgraph_role.
-- 4. It was applied to production before review. Master applies this file, after review.
--
-- ONE THING IT CAN STILL DO, by design: CREATE TEMP TABLE. TEMPORARY on the database is granted
-- to PUBLIC, and it is revocable only from PUBLIC, which would also strip `agent` and
-- `seshat_app`. A temp table is session-local and cannot change persistent data. The wrapper's
-- read-only transaction refuses it; a direct connection can create one.
--
-- RESIDUAL GAP, recorded and not hidden: a table created by a role other than agent, seshat_app
-- or sysgraph_role is unreadable until it is granted. The count in the AC-5 check below finds it.
--
-- Apply as the `agent` superuser via AGENT_DATABASE_ADMIN_URL, never as seshat_app, which
-- cannot run DDL (FRE-808). Idempotent: a second run changes nothing.
-- ---------------------------------------------------------------------------

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seshat_diag_ro') THEN
        CREATE ROLE seshat_diag_ro LOGIN;
    END IF;
END
$$;

ALTER ROLE seshat_diag_ro NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE seshat_diag_ro PASSWORD NULL;
ALTER ROLE seshat_diag_ro SET default_transaction_read_only = on;

GRANT CONNECT ON DATABASE personal_agent TO seshat_diag_ro;

-- USAGE only. No CREATE on either schema.
GRANT USAGE ON SCHEMA public   TO seshat_diag_ro;
GRANT USAGE ON SCHEMA sysgraph TO seshat_diag_ro;

GRANT SELECT ON ALL TABLES    IN SCHEMA public   TO seshat_diag_ro;
GRANT SELECT ON ALL TABLES    IN SCHEMA sysgraph TO seshat_diag_ro;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public   TO seshat_diag_ro;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA sysgraph TO seshat_diag_ro;

-- Future objects. FOR ROLE names the role that CREATES the object, so each creator needs its
-- own line. sysgraph_role owns the sysgraph schema (defect 3).
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA public   GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA public   GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA sysgraph GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE agent         IN SCHEMA sysgraph GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE seshat_app    IN SCHEMA public   GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE seshat_app    IN SCHEMA public   GRANT SELECT ON SEQUENCES TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE sysgraph_role IN SCHEMA sysgraph GRANT SELECT ON TABLES    TO seshat_diag_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE sysgraph_role IN SCHEMA sysgraph GRANT SELECT ON SEQUENCES TO seshat_diag_ro;

-- Defect 1: the three functions that create a large object. lo_import and lo_export are already
-- restricted to superusers.
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid)             FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_creat(integer)          FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION pg_catalog.lo_from_bytea(oid, bytea)  FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_create(oid)             TO seshat_app;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_creat(integer)          TO seshat_app;
GRANT  EXECUTE ON FUNCTION pg_catalog.lo_from_bytea(oid, bytea)  TO seshat_app;

COMMIT;

-- ---------------------------------------------------------------------------
-- Verification, after applying (expected result in brackets). Run as agent.
--
--   -- AC-5: no readable-table gap today:
--   SELECT count(*) FROM information_schema.tables t
--    WHERE t.table_schema IN ('public','sysgraph') AND t.table_type = 'BASE TABLE'
--      AND NOT has_table_privilege('seshat_diag_ro',
--            quote_ident(t.table_schema) || '.' || quote_ident(t.table_name), 'SELECT');
--   [0]
--
--   -- no password, and one role setting:
--   SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'seshat_diag_ro';      [t]
--   SELECT setconfig FROM pg_db_role_setting WHERE setrole = 'seshat_diag_ro'::regrole;
--   [{default_transaction_read_only=on}]
--
--   -- no PUBLIC grant on the large-object creators:
--   SELECT proname, proacl FROM pg_proc
--    WHERE proname IN ('lo_create','lo_creat','lo_from_bytea');   [no "=X/" entry in any proacl]
-- ---------------------------------------------------------------------------
