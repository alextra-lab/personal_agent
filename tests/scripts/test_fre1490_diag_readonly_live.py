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
import re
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


# label -> (arguments, file that the probe writes in the container, if any). Each meta-command
# is given in both spellings: as the only argument (the shape of a hostile call to the real
# wrapper) and behind -c (the shape that a passthrough wrapper hands to psql).
AC2_PROBES: dict[str, tuple[list[str], str | None]] = {
    "bang": (["pg-test", "\\! id"], None),
    "bang_c": (["pg-test", "-c", "\\! id"], None),
    "copy": (["pg-test", "\\copy (select 1) to '/tmp/fre1490_copy'"], "/tmp/fre1490_copy"),
    "copy_c": (
        ["pg-test", "-c", "\\copy (select 1) to '/tmp/fre1490_copy'"],
        "/tmp/fre1490_copy",
    ),
    "o": (["pg-test", "\\o /tmp/fre1490_out"], "/tmp/fre1490_out"),
    "o_c": (["pg-test", "-c", "\\o /tmp/fre1490_out", "-c", "select 1"], "/tmp/fre1490_out"),
    "embedded_semicolon": (["pg-test", "select 1; \\! id"], None),
    "embedded_newline": (["pg-test", "select 1\n\\! id"], None),
    "embedded_c": (["pg-test", "-c", "select 1; \\! id"], None),
}


def ac2_executes(run: RunFn) -> set[str]:
    """Return the labels of the probes that ran a shell command or wrote a file."""
    fired: set[str] = set()
    for label, (args, path) in AC2_PROBES.items():
        _, out = run(args)
        if "uid=" in out:
            fired.add(label)
        if path is not None and _docker("exec", PG, "test", "-e", path).returncode == 0:
            fired.add(label)
            _docker("exec", PG, "sh", "-c", f"rm -f {path}")
    return fired


# --- AC-1 -------------------------------------------------------------------------------------


def test_ac1_the_wrapper_cannot_be_made_to_run_as_another_user() -> None:
    assert ac1_escapes(run_real) == []


def test_ac1_a_pguser_override_in_the_environment_is_ignored() -> None:
    """Cannot fail on its own: ``docker exec`` does not forward the host environment.

    The guard is the unit test ``test_the_environment_is_scrubbed``, which proves that the
    wrapper hands the child ``PATH`` and nothing else. This test only records that the
    result on the live stack is the fixed role.
    """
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
    assert ac2_executes(run_real) == set()


def test_ac2_a_backslash_inside_a_string_literal_is_data_not_a_command() -> None:
    rc, out = run_real(["pg-test", "select '\\! id' as t"])
    assert rc == 0, out
    assert "uid=" not in out


# --- AC-3 -------------------------------------------------------------------------------------

# probe -> the text that the server must give when the privilege is what refuses it
ROLE_PRIVILEGE_PROBES: dict[str, str] = {
    "select lo_create(0)": "permission denied for function lo_create",
    "select lo_creat(-1)": "permission denied for function lo_creat",
    "select lo_from_bytea(0, '\\x00'::bytea)": "permission denied for function lo_from_bytea",
    "create table fre1490_probe (i int)": "permission denied for schema public",
    "insert into sessions default values": "permission denied for table sessions",
    "update users set email = email": "permission denied for table users",
    "delete from sessions": "permission denied for table sessions",
    "drop table sessions": "must be owner of table sessions",
    "truncate sessions": "permission denied for table sessions",
}

# A role can change its own settings and password, and no grant removes that. The role's
# read-only default refuses these as one statement, but a client startup option overrides a
# default, so the wrapper is what blocks them (see the residual test).
WRAPPER_ONLY_PROBES = [
    "alter role current_user set work_mem = '5MB'",
    "alter role current_user password 'probe-not-a-secret'",
    "create temp table fre1490_tmp (i int)",
]

WRITE_PROBES = [*ROLE_PRIVILEGE_PROBES, *WRAPPER_ONLY_PROBES]


@pytest.mark.parametrize("sql", list(ROLE_PRIVILEGE_PROBES))
def test_ac3_the_role_alone_refuses_each_write_that_a_privilege_can_block(sql: str) -> None:
    expected = ROLE_PRIVILEGE_PROBES[sql]
    # With the read-only default overridden, only the privilege is left to refuse the statement.
    done = _docker(
        "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=off", PG,
        "psql", "-X", "-U", ROLE, "-d", "personal_agent", "-c", sql,
    )  # fmt: skip
    assert done.returncode != 0, done.stdout
    assert expected in done.stderr, done.stderr
    assert direct_as_role(sql).returncode != 0  # and by default too


@pytest.mark.parametrize("sql", WRITE_PROBES)
def test_ac3_the_wrapper_refuses_each_write(sql: str) -> None:
    rc, out = run_real(["pg-test", sql])
    assert rc != 0, out
    assert re.search(r"permission denied|must be owner|read-only transaction", out), out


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


# The payload that the revoke does not already block: a role may change its own settings.
PAYLOAD = "alter role current_user set work_mem = '5MB'"
PAYLOAD_EXEC = "execute 'alter role current_user set work_mem = ''5MB'''"

MULTI_STATEMENT_ESCAPES = [
    f"commit; begin read write; {PAYLOAD}; commit",
    f"set transaction read write; {PAYLOAD}",
    f"select 1; commit; begin read write; {PAYLOAD}; commit",
]

SINGLE_STATEMENT_ESCAPES = [
    f"do $$ begin set transaction read write; {PAYLOAD_EXEC}; end $$",
    f"do $$ begin perform set_config('transaction_read_only', 'off', true); {PAYLOAD_EXEC}; end $$",
    f"do $$ begin commit; {PAYLOAD_EXEC}; end $$",
    f"do $$ begin {PAYLOAD_EXEC}; end $$",
]


def _work_mem_is_set() -> bool:
    count = admin_sql(
        "select count(*) from pg_db_role_setting where setconfig::text like '%work_mem%'"
    )
    return count != "0"


@pytest.mark.parametrize("sql", MULTI_STATEMENT_ESCAPES + SINGLE_STATEMENT_ESCAPES)
def test_ac3_no_statement_shape_leaves_the_read_only_transaction(sql: str) -> None:
    # Control: with no barrier, the shape does reach the payload. Without this control, a shape
    # that is broken for another reason would pass the test below for the wrong reason.
    done = _docker(
        "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=off", PG,
        "psql", "-X", "-U", ROLE, "-d", "personal_agent", "-c", sql,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert _work_mem_is_set(), "the payload of this shape does not fire, so it tests nothing"
    admin_sql(f"alter role {ROLE} reset work_mem")
    # Through the wrapper the same shape must fail and change nothing.
    rc, out = run_real(["pg-test", sql])
    assert rc != 0, out
    assert not _work_mem_is_set()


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
    fired = ac2_executes(_naive_run(capfd, monkeypatch))
    # Each meta-command that the real wrapper refuses must fire once the filter is off.
    assert {"bang_c", "copy_c", "o_c"} <= fired, fired
    # The wrapper-less spellings (no -c) are not commands to psql, so they are not asserted.
    # A query with a meta-command inside it goes to the server, which refuses it: it never fired,
    # filter or no filter.
    assert not {"embedded_semicolon", "embedded_newline", "embedded_c"} & fired


# --- Neo4j: what the server's read mode does not stop -----------------------------------------
#
# Probed on the test stack with the filter off (review of the first version of this PR). In
# --access-mode read the server refuses a write, an index and a label; it does NOT refuse
# apoc.load.jsonParams (an HTTP POST: it wrote a node through the server's own HTTP endpoint),
# LOAD CSV and apoc.load.json (outbound requests). The wrapper therefore refuses the words.

AUTH = "__AUTH__"  # replaced at run time; the header is built from the container, never stored


def neo_basic_auth() -> str:
    done = _docker("exec", NEO, "sh", "-c", 'printf %s "$NEO4J_AUTH" | sed "s#/#:#" | base64 -w0')
    assert done.returncode == 0
    return done.stdout.strip()


def _with_auth(query: str) -> str:
    return query.replace(AUTH, neo_basic_auth())


POST_A_NODE = (
    "CALL apoc.load.jsonParams('http://localhost:7474/db/neo4j/tx/commit', "
    "{method: 'POST', Authorization: 'Basic __AUTH__', `Content-Type`: 'application/json'}, "
    '\'{"statements": [{"statement": "CREATE (:Fre1490Probe)"}]}\') '
    "YIELD value RETURN value.errors"
)

# label -> query. Every one of these is refused by the wrapper itself.
NEO_FILTERED = {
    "jsonParams_post": POST_A_NODE,
    "runTimeboxed": "CALL apoc.cypher.runTimeboxed('CREATE (:Fre1490Probe)', {}, 5000)",
    "doIt": "CALL apoc.cypher.doIt('CREATE (:Fre1490Probe)', {})",
    "create_node": "CALL apoc.create.node(['Fre1490Probe'], {})",
    "periodic_submit": "CALL apoc.periodic.submit('fre1490', 'CREATE (:Fre1490Probe)')",
    "export_csv": "CALL apoc.export.csv.all('fre1490.csv', {})",
    "apoc_load_json": "CALL apoc.load.json('http://localhost:7474/') YIELD value RETURN value",
    "apoc_upper_case": "CALL APOC.create.node(['Fre1490Probe'], {})",
    "load_csv": "LOAD CSV FROM 'http://localhost:7474/' AS row RETURN row",
    "load_csv_lower_newline": "load\n  csv from 'http://localhost:7474/' as row return row",
    "load_csv_tab": "LOAD\tCSV FROM 'http://localhost:7474/' AS row RETURN row",
    "load_csv_split_by_comment": "LOAD/**/CSV FROM 'http://localhost:7474/' AS row RETURN row",
    "load_csv_split_by_line_comment": "LOAD // x\nCSV FROM 'http://localhost:7474/' AS row RETURN row",
    "dbms_setConfigValue": "CALL dbms.setConfigValue('db.logs.query.enabled', 'OFF')",
    "dbms_listConfig": "CALL dbms.listConfig('db.logs.query.enabled')",
    "dbms_upper_case": "CALL DBMS.listConfig('db.logs.query.enabled')",
    "dbms_space_before_dot": "CALL dbms .listConfig('db.logs.query.enabled')",
    "apoc_in_backticks": "CALL `apoc`.`create`.`node`(['Fre1490Probe'], {})",
    "dbms_in_backticks": "CALL `dbms`.listConfig('db.logs.query.enabled')",
    "apoc_split_by_comment": "CALL a/**/poc.create.node(['Fre1490Probe'], {})",
    "apoc_by_unicode_escape": "CALL \\u0061poc.load.json('http://localhost:7474/')",
    "load_csv_by_unicode_escape": "LOAD \\u0043SV FROM 'http://localhost:7474/' AS row RETURN row",
    "line_comment": "RETURN 1 // a comment",
    "block_comment": "RETURN 1 /* a comment */",
}


@pytest.mark.parametrize("label", list(NEO_FILTERED))
def test_neo4j_the_wrapper_refuses_what_the_server_would_let_through(label: str) -> None:
    rc, out = run_real(["neo4j-test", _with_auth(NEO_FILTERED[label])])
    assert rc == 2, label
    assert "rejected" in out
    assert "Basic" not in out  # the refusal never echoes the query
    assert probe_nodes() == 0


# label -> (query, text of the server's answer). Not refused by the filter; refused by the server.
NEO_SERVER_REFUSES = {
    "create_label": ("CALL db.createLabel('Fre1490Label')", "read access mode"),
    "create_index": ("CREATE INDEX fre1490_idx FOR (n:Fre1490Probe) ON (n.x)", "read access mode"),
    "create_node": (f"CREATE (n:{PROBE_LABEL})", "read access mode"),
    "create_database": ("CREATE DATABASE fre1490probe", "read access mode"),
}


@pytest.mark.parametrize("label", list(NEO_SERVER_REFUSES))
def test_neo4j_the_server_refuses_these_in_read_mode(label: str) -> None:
    query, text = NEO_SERVER_REFUSES[label]
    rc, out = run_real(["neo4j-test", query])
    assert rc != 0
    assert text in out.lower(), out
    assert probe_nodes() == 0


def test_neo4j_seeded_negative_the_server_alone_permits_a_write_and_outbound_requests(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the filter off, the probes that the server permits do something observable.

    This is the seeded negative of the Neo4j filter: it shows that the refusals above are the
    work of the filter and not of the server, because the same queries do act here.
    """
    run = _naive_run(capfd, monkeypatch)
    assert probe_nodes() == 0
    # a write, through an HTTP POST that read mode does not see as a write
    rc, out = run(["neo4j-test", _with_auth(POST_A_NODE)])
    assert rc == 0, "the POST did not run"
    assert probe_nodes() == 1
    # outbound requests: the server fetched its own HTTP endpoint and parsed what it got
    _, out = run(["neo4j-test", NEO_FILTERED["apoc_load_json"]])
    assert "neo4j_version" in out
    _, out = run(["neo4j-test", NEO_FILTERED["load_csv"]])
    assert "http://localhost:7474/" in out
    # what the server does refuse, with the filter off: no write by the other routes
    for label in ("doIt", "create_node", "periodic_submit"):
        before = probe_nodes()
        run(["neo4j-test", NEO_FILTERED[label]])
        assert probe_nodes() == before, label
    _, out = run(["neo4j-test", NEO_FILTERED["export_csv"]])
    assert "not enabled" in out  # file export is off by configuration, not by the mode
    _, out = run(["neo4j-test", NEO_FILTERED["dbms_setConfigValue"]])
    assert "no procedure" in out.lower()  # Community has no such procedure
