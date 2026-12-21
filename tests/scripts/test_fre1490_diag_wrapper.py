# ruff: noqa: D103
"""FRE-1490 — the argument handling of the read-only diagnostic wrapper.

The wrapper is the boundary, because a permission rule can only match a prefix of the command
line and ``psql`` and ``cypher-shell`` both let a later flag override an earlier one. These tests
need no database: they check what the wrapper accepts and the exact argument vector that it builds.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from tests.scripts.fre1490_diag_support import load_wrapper

wrapper = load_wrapper()

HOSTILE_ARGS: list[list[str]] = [
    [],
    ["pg"],
    ["pg", "select 1", "extra"],
    ["pg", "-U", "agent", "select current_user"],
    ["pg", "select current_user", "-U", "agent"],
    ["pg", "--username=agent"],
    ["pg", "-U", "agent"],
    ["pg", "-c", "select 1"],
    ["neo4j", "--access-mode", "write", "CREATE (n:X)"],
    ["neo4j", "CREATE (n:X)", "--access-mode", "write"],
    ["neo4j", "--access-mode=write"],
    ["docker", "select 1"],
    ["PG", "select 1"],
    ["pg ", "select 1"],
    ["cloud-sim-postgres", "select 1"],
    ["pg", ""],
    ["pg", "   \n"],
    ["pg", "\\! id"],
    ["pg", "  \\! id"],
    ["pg", "\n\\! id"],
    ["pg", "\\copy sessions to '/tmp/x'"],
    ["pg", "\\o /tmp/x"],
    ["pg", "select 1; select 2"],
    ["pg", "select 1;;"],
    ["pg", "select 1; \\! id"],
    ["pg", "commit; begin read write; select lo_create(0)"],
    ["pg", "-- a comment\nselect 1"],
    ["pg", "-U agent"],
    ["neo4j", ":source /etc/passwd"],
    ["neo4j", "  :use system"],
    ["neo4j", "RETURN 1;\n:connect -u x"],
    ["neo4j", "RETURN 1; RETURN 2"],
    ["neo4j", "--access-mode write"],
    ["neo4j", "CALL apoc.cypher.doIt('CREATE (n:X)', {})"],
    ["neo4j", "CALL APOC.cypher.runTimeboxed('CREATE (n:X)', {}, 5000)"],
    ["neo4j", "CALL apoc.load.jsonParams('http://x', {method: 'POST'}, '{}')"],
    ["neo4j", "CALL apoc . create.node(['X'], {})"],
    ["neo4j", "LOAD CSV FROM 'http://x' AS row RETURN row"],
    ["neo4j", "load\n  csv from 'http://x' as row return row"],
    ["neo4j", "LOAD\tCSV WITH HEADERS FROM 'http://x' AS row RETURN row"],
    ["neo4j", "LOAD/**/CSV FROM 'http://x' AS row RETURN row"],
    ["neo4j", "LOAD // x\nCSV FROM 'http://x' AS row RETURN row"],
    ["neo4j", "CALL dbms.listConfig()"],
    ["neo4j", "CALL DBMS.setConfigValue('a', 'b')"],
    ["neo4j", "CALL dbms .listConfig()"],
    ["neo4j", "CALL dbms/**/.listConfig()"],
    ["neo4j", "RETURN 1 // a comment"],
    ["neo4j", "RETURN 1 /* a comment */"],
    ["neo4j", "CALL a/**/poc.cypher.doIt('x', {})"],
    ["neo4j", "CALL `apoc`.`cypher`.`doIt`('x', {})"],
    ["neo4j", "CALL `dbms`.listConfig()"],
    ["neo4j", "CALL `a`.b()"],
    ["neo4j", "CALL \\u0061poc.load.json('http://x')"],
    ["neo4j", "CALL ap\\u006fc.load.json('http://x')"],
    ["neo4j", "LOAD \\u0043SV FROM 'http://x' AS row RETURN row"],
    ["neo4j-test", "CALL apoc.create.node(['X'], {})"],
    ["neo4j", "-u neo4j"],
]


@pytest.mark.parametrize("args", HOSTILE_ARGS)
def test_hostile_argument_vectors_are_rejected_before_docker(args: list[str]) -> None:
    with pytest.raises(wrapper.Reject):
        wrapper.parse(args)


@pytest.mark.parametrize(
    ("args", "engine", "query"),
    [
        (["pg", "select 1"], "pg", "select 1"),
        (["pg", "select 1;"], "pg", "select 1;"),
        (["pg", "select 1 ;  \n"], "pg", "select 1 ;  \n"),
        (
            ["pg-test", "select a,\n b from t where x = 'y'"],
            "pg-test",
            "select a,\n b from t where x = 'y'",
        ),
        (["pg", "select 'a\\b'"], "pg", "select 'a\\b'"),
        (["neo4j", "MATCH (n) RETURN count(n)"], "neo4j", "MATCH (n) RETURN count(n)"),
        (["neo4j", "CALL db.labels()"], "neo4j", "CALL db.labels()"),
        (
            ["neo4j", "MATCH (n) WHERE n.name = 'x' RETURN n LIMIT 1"],
            "neo4j",
            "MATCH (n) WHERE n.name = 'x' RETURN n LIMIT 1",
        ),
        (
            ["neo4j-test", "MATCH (n)\nRETURN n LIMIT 1;"],
            "neo4j-test",
            "MATCH (n)\nRETURN n LIMIT 1;",
        ),
    ],
)
def test_a_single_query_is_accepted(args: list[str], engine: str, query: str) -> None:
    request = wrapper.parse(args)
    assert (request.engine, request.query) == (engine, query)


def test_the_closed_set_of_engines() -> None:
    assert set(wrapper.TARGETS) == {"pg", "pg-test", "neo4j", "neo4j-test"}
    containers = {name: target.container for name, target in wrapper.TARGETS.items()}
    assert containers["pg"] == "cloud-sim-postgres"
    assert containers["neo4j"] == "cloud-sim-neo4j"
    assert containers["pg-test"] == "seshat-postgres-test-1"
    assert containers["neo4j-test"] == "seshat-neo4j-test-1"


@pytest.mark.parametrize("engine", ["pg", "pg-test"])
def test_sql_argv_has_a_fixed_user_database_and_one_read_only_transaction(engine: str) -> None:
    query = "select current_user"
    argv = wrapper.build_argv(wrapper.Request(engine, query))
    container = wrapper.TARGETS[engine].container
    assert argv == [
        "/usr/bin/docker",
        "exec",
        container,
        "psql",
        "-X",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "seshat_diag_ro",
        "-d",
        "personal_agent",
        "-c",
        "BEGIN TRANSACTION READ ONLY",
        "-c",
        query,
        "-c",
        "ROLLBACK",
    ]
    assert argv.count("-U") == 1
    assert argv.count("-d") == 1
    assert "-f" not in argv


@pytest.mark.parametrize("engine", ["neo4j", "neo4j-test"])
def test_cypher_argv_pins_read_mode_and_keeps_the_query_out_of_the_script(engine: str) -> None:
    query = "MATCH (n) RETURN count(n)"
    argv = wrapper.build_argv(wrapper.Request(engine, query))
    container = wrapper.TARGETS[engine].container
    assert argv[:5] == ["/usr/bin/docker", "exec", container, "sh", "-c"]
    script = argv[5]
    assert query not in script
    assert script.count("--access-mode read") == 1
    assert "write" not in script
    assert script.rstrip().endswith('-- "$1"')
    assert argv[6:] == ["sh", query]


def test_a_query_that_contains_shell_text_never_reaches_a_shell_string() -> None:
    query = "RETURN '$(id)' AS a, \"`id`\" AS b"
    argv = wrapper.build_argv(wrapper.Request("neo4j", query))
    assert query not in argv[5]
    assert argv[-1] == query


def test_the_environment_is_scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PGUSER", "PGOPTIONS", "PGDATABASE", "PGSERVICE", "DOCKER_HOST", "PSQLRC"):
        monkeypatch.setenv(name, "x")
    assert wrapper.clean_env() == {"PATH": "/usr/local/bin:/usr/bin:/bin"}


def test_main_rejects_without_starting_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a rejected request must not start a process")

    monkeypatch.setattr(subprocess, "run", boom)
    assert wrapper.main(["pg", "-U", "agent", "select 1"]) == 2


def test_main_runs_the_built_vector_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("PGUSER", "agent")
    assert wrapper.main(["pg-test", "select 1"]) == 0
    assert seen["argv"] == wrapper.build_argv(wrapper.Request("pg-test", "select 1"))
    assert seen["env"] == {"PATH": "/usr/local/bin:/usr/bin:/bin"}
    assert not seen.get("shell", False)


def test_main_passes_the_exit_status_of_the_command_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 3)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert wrapper.main(["neo4j-test", "RETURN 1"]) == 3
