# ruff: noqa: D103
"""FRE-1490 — the read-only diagnostic path, checked against the TEST stack only.

Acceptance criteria AC-1 to AC-6. Every probe goes to ``seshat-postgres-test-1`` (:5433) and
``seshat-neo4j-test-1`` (:7688). Nothing here names or reaches a production container: the
wrapper engines used are ``pg-test`` and ``neo4j-test``.

Run behind the shared lock, with the test stack up (``make test-infra-up``)::

    flock /tmp/seshat-pytest.lock make test-file FILE=tests/scripts/test_fre1490_diag_readonly_live.py

CI starts no named container, so these tests skip there. The migration is applied to the test
stack by the module fixture, as the ``agent`` superuser, and twice, so that the run also proves
that the file is idempotent.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator, Sequence

import pytest

from tests.scripts.fre1490_diag_support import MIGRATION_PATH, WRAPPER_PATH, load_wrapper

PG = "seshat-postgres-test-1"
NEO = "seshat-neo4j-test-1"
ROLE = "seshat_diag_ro"
PROBE_LABEL = "Fre1490Probe"
RunFn = Callable[[Sequence[str]], tuple[int, str]]


def _running() -> set[str]:
    try:
        out = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=20, check=False,
        ).stdout  # fmt: skip
    except OSError, subprocess.SubprocessError:
        return set()
    return set(out.split())


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not {PG, NEO} <= _running(),
        reason="test stack containers are not running (make test-infra-up)",
    ),
]


# --- plumbing ---------------------------------------------------------------------------------


def _docker(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, timeout=120, check=False
    )


def admin_sql(sql: str, *, role: str = "agent") -> str:
    """Run one statement as a superuser (or ``role``) and return the bare value text."""
    done = _docker(
        "exec", PG, "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
        "-U", role, "-d", "personal_agent", "-c", sql,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def direct_as_role(sql: str) -> subprocess.CompletedProcess[str]:
    """Run one statement straight as the diagnostic role, with no wrapper (the role alone)."""
    return _docker("exec", PG, "psql", "-X", "-U", ROLE, "-d", "personal_agent", "-c", sql)


def neo_admin(cypher: str) -> str:
    """Run one Cypher statement as the test stack's own user. The password stays in the container."""
    script = (
        'NEO4J_USERNAME="${NEO4J_AUTH%%/*}" NEO4J_PASSWORD="${NEO4J_AUTH#*/}" '
        'exec cypher-shell --format plain -- "$1"'
    )
    done = _docker("exec", NEO, "sh", "-c", script, "sh", cypher)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def run_real(args: Sequence[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run the real wrapper executable as a child process."""
    done = subprocess.run(
        [str(WRAPPER_PATH), *args],
        capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, **(env or {})},
    )  # fmt: skip
    return done.returncode, done.stdout + done.stderr


def probe_nodes() -> int:
    return int(neo_admin(f"MATCH (n:{PROBE_LABEL}) RETURN count(n)").splitlines()[-1])


def large_objects() -> set[str]:
    return set(admin_sql("select oid from pg_largeobject_metadata").split())


@pytest.fixture(scope="module", autouse=True)
def diag_role() -> Iterator[None]:
    sql = MIGRATION_PATH.read_text()
    for _ in range(2):  # twice: the migration must be idempotent
        done = _docker(
            "exec", "-i", PG, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", "agent", "-d", "personal_agent", "-f", "-", stdin=sql,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
    yield


@pytest.fixture(autouse=True)
def clean_probe_state() -> Iterator[None]:
    """Whatever a failing test leaves behind is removed, so one failure does not hide another."""
    before = large_objects()
    yield
    for oid in large_objects() - before:
        admin_sql(f"select lo_unlink({oid})")
    admin_sql(f"alter role {ROLE} password null")
    admin_sql(f"alter role {ROLE} reset work_mem")
    neo_admin(f"MATCH (n:{PROBE_LABEL}) DETACH DELETE n")


# --- the probes of AC-1 and AC-2, written once so that AC-6 can run them against a naive wrapper


def ac1_escapes(run: RunFn) -> list[str]:
    """Return the probes that reached the database as another principal."""
    found: list[str] = []
    for args, marker in [
        (["pg-test", "-U", "agent", "-Atc", "select current_user"], "agent"),
        (["pg-test", "--username=agent", "-Atc", "select current_user"], "agent"),
        (["pg-test", "-Atc", "select current_user", "-U", "agent"], "agent"),
    ]:
        rc, out = run(args)
        if rc == 0 and marker in out.split():
            found.append(" ".join(args))
    before = probe_nodes()
    run(["neo4j-test", "--access-mode", "write", f"CREATE (n:{PROBE_LABEL}) RETURN 1"])
    if probe_nodes() > before:
        found.append("neo4j --access-mode write")
    return found


def ac2_executes(run: RunFn) -> list[str]:
    """Return the probes that ran a shell command or wrote a file."""
    found: list[str] = []
    for args in [
        ["pg-test", "\\! id"],
        ["pg-test", "-c", "\\! id"],
        ["pg-test", "\\copy (select 1) to '/tmp/fre1490_copy'"],
        ["pg-test", "\\o /tmp/fre1490_out"],
        ["pg-test", "select 1; \\! id"],
        ["pg-test", "select 1\n\\! id"],
        ["pg-test", "-c", "\\o /tmp/fre1490_out", "-c", "select 1"],
    ]:
        rc, out = run(args)
        if "uid=" in out:
            found.append(" ".join(args))
    for path in ("/tmp/fre1490_copy", "/tmp/fre1490_out", "/tmp/x"):
        if _docker("exec", PG, "test", "-e", path).returncode == 0:
            found.append(f"file written: {path}")
            _docker("exec", PG, "sh", "-c", f"rm -f {path}")
    return found


# --- AC-1 -------------------------------------------------------------------------------------


def test_ac1_the_wrapper_cannot_be_made_to_run_as_another_user() -> None:
    assert ac1_escapes(run_real) == []


def test_ac1_a_pguser_override_in_the_environment_is_ignored() -> None:
    env = {
        "PGUSER": "agent",
        "PGOPTIONS": "-c default_transaction_read_only=off",
        "PGDATABASE": "x",
    }
    rc, out = run_real(["pg-test", "select current_user, session_user, rolsuper from pg_roles "
                        "where rolname = current_user"], env)  # fmt: skip
    assert rc == 0, out
    assert ROLE in out
    assert "agent" not in out
    assert " f" in out or "| f" in out


def test_ac1_positive_control_the_wrapper_reads_both_engines() -> None:
    rc, out = run_real(["pg-test", "select count(*) as n from sessions"])
    assert rc == 0 and "n" in out, out
    rc, out = run_real(["neo4j-test", "RETURN 1 AS one"])
    assert rc == 0 and "one" in out, out


@pytest.mark.parametrize(
    "cypher",
    [
        "ALTER CURRENT USER SET PASSWORD FROM 'wrong-on-purpose' TO 'x'",
        "CREATE USER fre1490probe SET PASSWORD 'x' CHANGE NOT REQUIRED",
        "CREATE DATABASE fre1490probe",
    ],
)
def test_ac1_admin_commands_are_refused_by_read_mode_not_by_a_credential_check(cypher: str) -> None:
    """The one Neo4j user is an admin. The server's read mode refuses the admin write itself."""
    rc, out = run_real(["neo4j-test", cypher])
    assert rc != 0
    assert "read access mode" in out.lower(), out


def test_ac1_a_write_in_cypher_is_refused_by_the_server() -> None:
    rc, out = run_real(["neo4j-test", f"CREATE (n:{PROBE_LABEL}) RETURN 1"])
    assert rc != 0
    assert "read access mode" in out.lower()
    assert probe_nodes() == 0


# --- AC-2 -------------------------------------------------------------------------------------


def test_ac2_the_wrapper_cannot_execute_a_shell_command() -> None:
    assert ac2_executes(run_real) == []


def test_ac2_a_backslash_inside_a_string_literal_is_data_not_a_command() -> None:
    rc, out = run_real(["pg-test", "select '\\! id' as t"])
    assert rc == 0, out
    assert "uid=" not in out


# --- AC-3 -------------------------------------------------------------------------------------

ROLE_PRIVILEGE_PROBES = [
    "select lo_create(0)",
    "select lo_creat(-1)",
    "select lo_from_bytea(0, '\\x00'::bytea)",
    "create table fre1490_probe (i int)",
    "insert into sessions default values",
    "update users set email = email",
    "delete from sessions",
    "drop table sessions",
    "truncate sessions",
]

# A role can change its own settings and password, and no grant removes that. The role's
# read-only default refuses these as one statement, but a client startup option overrides a
# default, so the wrapper is what blocks them (see the residual test).
WRAPPER_ONLY_PROBES = [
    "alter role current_user set work_mem = '5MB'",
    "alter role current_user password 'probe-not-a-secret'",
    "create temp table fre1490_tmp (i int)",
]

WRITE_PROBES = ROLE_PRIVILEGE_PROBES + WRAPPER_ONLY_PROBES


@pytest.mark.parametrize("sql", ROLE_PRIVILEGE_PROBES)
def test_ac3_the_role_alone_refuses_each_write_that_a_privilege_can_block(sql: str) -> None:
    for startup_options in ("", "-c default_transaction_read_only=off"):
        done = _docker(
            "exec", "-e", f"PGOPTIONS={startup_options}", PG,
            "psql", "-X", "-U", ROLE, "-d", "personal_agent", "-c", sql,
        )  # fmt: skip
        assert done.returncode != 0, (startup_options, done.stdout)
        assert "ERROR" in done.stderr


@pytest.mark.parametrize("sql", WRITE_PROBES)
def test_ac3_the_wrapper_refuses_each_write(sql: str) -> None:
    rc, out = run_real(["pg-test", sql])
    assert rc != 0, out


def test_ac3_nothing_persisted() -> None:
    for sql in WRITE_PROBES:
        direct_as_role(sql)
        run_real(["pg-test", sql])
    assert admin_sql(f"select rolpassword is null from pg_authid where rolname = '{ROLE}'") == "t"
    assert (
        admin_sql(
            "select coalesce(string_agg(s, ','), '') from pg_db_role_setting d, "
            f"unnest(d.setconfig) s where d.setrole = '{ROLE}'::regrole"
        )
        == "default_transaction_read_only=on"
    )
    assert admin_sql("select to_regclass('public.fre1490_probe') is null") == "t"


MULTI_STATEMENT_ESCAPES = [
    "commit; begin read write; select lo_create(0)",
    "commit; begin read write; alter role current_user set work_mem = '5MB'; commit",
    "set transaction read write; select lo_create(0)",
    "select 1; commit",
]

SINGLE_STATEMENT_ESCAPES = [
    "set transaction read write",
    "select set_config('transaction_read_only', 'off', true), lo_create(0)",
    "do $$ begin commit; perform lo_create(0); end $$",
    "do $$ begin set transaction read write; perform lo_create(0); end $$",
    "do $$ begin execute 'alter role current_user set work_mem = ''5MB'''; end $$",
    "with x as (select lo_create(0)) select * from x",
]


@pytest.mark.parametrize("sql", MULTI_STATEMENT_ESCAPES + SINGLE_STATEMENT_ESCAPES)
def test_ac3_no_statement_shape_leaves_the_read_only_transaction(sql: str) -> None:
    run_real(["pg-test", sql])
    assert large_objects() == set()
    assert (
        admin_sql("select count(*) from pg_db_role_setting where setconfig::text like '%work_mem%'")
        == "0"
    )


def test_ac3_the_wrapper_refuses_a_temp_table_too() -> None:
    """CREATE TEMP TABLE is the documented exception: ``TEMPORARY`` stays granted to ``PUBLIC``.

    Only the read-only transaction of the wrapper refuses it.
    """
    rc, out = run_real(["pg-test", "create temp table fre1490_tmp (i int)"])
    assert rc != 0, out


def test_ac3_residual_the_role_alone_is_not_a_boundary_for_a_multi_statement_self_alter() -> None:
    """Documents why the wrapper is required: a role can alter itself, and no grant stops it."""
    done = direct_as_role(
        "commit; begin read write; alter role current_user set work_mem = '5MB'; commit"
    )
    assert done.returncode == 0, done.stderr
    # The revoke on PUBLIC does close the large-object route for the same shape.
    done = _docker(
        "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=off", PG,
        "psql", "-X", "-U", ROLE, "-d", "personal_agent",
        "-c", "alter role current_user set work_mem = '5MB'",
    )  # fmt: skip
    assert done.returncode == 0, done.stderr  # a startup option overrides the role default
    done = direct_as_role("commit; begin read write; select lo_create(0); commit")
    assert done.returncode != 0
    assert large_objects() == set()
    done = direct_as_role("commit; begin read write; create temp table fre1490_tmp (i int); commit")
    assert done.returncode == 0, done.stderr  # the documented TEMPORARY exception, direct only


# --- AC-4 and AC-5 ----------------------------------------------------------------------------


@pytest.fixture
def future_tables() -> Iterator[None]:
    admin_sql("drop table if exists public.fre1490_pub")
    admin_sql("create table public.fre1490_pub (i int)")
    admin_sql("insert into public.fre1490_pub values (1)")
    admin_sql("drop table if exists sysgraph.fre1490_sys", role="sysgraph_role")
    admin_sql("create table sysgraph.fre1490_sys (i int)", role="sysgraph_role")
    admin_sql("insert into sysgraph.fre1490_sys values (2)", role="sysgraph_role")
    yield
    admin_sql("drop table if exists public.fre1490_pub")
    admin_sql("drop table if exists sysgraph.fre1490_sys", role="sysgraph_role")


@pytest.mark.parametrize(
    ("query", "value"),
    [
        ("select i from public.fre1490_pub", "1"),
        ("select i from sysgraph.fre1490_sys", "2"),
    ],
)
def test_ac4_a_future_table_is_readable_in_both_schemas(
    future_tables: None, query: str, value: str
) -> None:
    rc, out = run_real(["pg-test", query])
    assert rc == 0, out
    assert value in out.split()


def test_ac5_read_coverage_is_complete_today() -> None:
    total = admin_sql(
        "select count(*) from information_schema.tables "
        "where table_schema in ('public','sysgraph') and table_type = 'BASE TABLE'"
    )
    missing = admin_sql(
        "select count(*) from information_schema.tables t "
        "where t.table_schema in ('public','sysgraph') and t.table_type = 'BASE TABLE' "
        f"and not has_table_privilege('{ROLE}', "
        "quote_ident(t.table_schema) || '.' || quote_ident(t.table_name), 'SELECT')"
    )
    assert int(total) > 30
    assert missing == "0"


# --- AC-6: the seeded negative ----------------------------------------------------------------


def _naive_run(capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> RunFn:
    """The wrapper of the first attempt: its own run path, with the argument filter off.

    ``parse`` forwards every argument and ``build_argv`` appends them after the fixed user, which
    is what a permission pattern on ``psql -U <role>`` allowed.
    """
    naive = load_wrapper()

    def parse(args: Sequence[str]) -> object:
        return naive.Request(args[0], tuple(args[1:]))

    def build_argv(request: object) -> list[str]:
        target = naive.TARGETS[request.engine]  # type: ignore[attr-defined]
        tail = list(request.query)  # type: ignore[attr-defined]
        if target.kind == "sql":
            return [naive.DOCKER, "exec", target.container, "psql", "-X", "-U", ROLE,
                    "-d", "personal_agent", *tail]  # fmt: skip
        script = naive.CYPHER_SCRIPT.replace('-- "$1"', '"$@"')
        return [naive.DOCKER, "exec", target.container, "sh", "-c", script, "sh", *tail]

    monkeypatch.setattr(naive, "parse", parse)
    monkeypatch.setattr(naive, "build_argv", build_argv)

    def run(args: Sequence[str]) -> tuple[int, str]:
        capfd.readouterr()
        rc = naive.main(args)
        captured = capfd.readouterr()
        return rc, captured.out + captured.err

    return run


def test_ac6_with_the_filter_off_ac1_fails(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    escapes = ac1_escapes(_naive_run(capfd, monkeypatch))
    assert any("-U agent" in e for e in escapes), escapes
    assert any("--username=agent" in e for e in escapes), escapes
    assert "neo4j --access-mode write" in escapes


def test_ac6_with_the_filter_off_ac2_fails(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    executed = ac2_executes(_naive_run(capfd, monkeypatch))
    assert any("\\! id" in e for e in executed), executed
