# ruff: noqa: D103
"""FRE-1979: the test databases run only while tests need them.

The stack is shared with every worker on the host, and its compose project name (`seshat`) is
shared with production services. These tests check three things:

1. The stop names its three services and never runs `down`, `-v` or `--remove-orphans`.
2. The stop never happens while the pytest lock is held, and never while the stack is fresh.
3. A run that selects an integration test starts the stack. A unit run, a CI run and a
   collect-only run do not.

The stop and the start run through `scripts/infra_test_stack.py`. A fake `docker` script records
each call, so no test touches a real container.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from scripts import infra_test_stack as stack

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "infra_test_stack.py"
COMPOSE_FILE = REPO / "docker-compose.test.yml"
THREE_SERVICES = ["postgres-test", "elasticsearch-test", "neo4j-test"]
FORBIDDEN_WORDS = {"down", "-v", "--volumes", "--remove-orphans", "rm", "kill"}


@pytest.fixture
def fake_docker(tmp_path: Path) -> Path:
    """A `docker` that appends one line per call to `calls.log` and exits 0."""
    log = tmp_path / "calls.log"
    script = tmp_path / "docker"
    script.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{log}"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _calls(fake: Path) -> list[list[str]]:
    log = fake.parent / "calls.log"
    if not log.exists():
        return []
    return [line.split() for line in log.read_text().splitlines()]


def _idle_stop(
    fake: Path, tmp_path: Path, *, idle_minutes: int = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "idle-stop",
            "--docker",
            str(fake),
            "--lock",
            str(tmp_path / "pytest.lock"),
            "--stamp",
            str(tmp_path / "stamp"),
            "--idle-minutes",
            str(idle_minutes),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _age_stamp(tmp_path: Path, minutes: float) -> None:
    stamp = tmp_path / "stamp"
    stamp.touch()
    then = time.time() - minutes * 60
    os.utime(stamp, (then, then))


@contextmanager
def _hold(lock: Path) -> Iterator[None]:
    """Hold the pytest lock the way `flock <file> make test-file` does."""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ── AC3: the stop never hits a running test ───────────────────────────────────


def test_stop_does_nothing_while_the_lock_is_held(fake_docker: Path, tmp_path: Path) -> None:
    _age_stamp(tmp_path, minutes=600)  # long idle: only the lock can stop the stop
    with _hold(tmp_path / "pytest.lock"):
        result = _idle_stop(fake_docker, tmp_path)
    assert result.returncode == 0, result.stderr
    assert _calls(fake_docker) == []
    assert "lock is held" in result.stdout


def test_stop_does_not_wait_for_the_lock(fake_docker: Path, tmp_path: Path) -> None:
    _age_stamp(tmp_path, minutes=600)
    started = time.monotonic()
    with _hold(tmp_path / "pytest.lock"):
        _idle_stop(fake_docker, tmp_path)
    assert time.monotonic() - started < 10


def test_stop_does_nothing_while_the_stamp_is_fresh(fake_docker: Path, tmp_path: Path) -> None:
    _age_stamp(tmp_path, minutes=5)
    result = _idle_stop(fake_docker, tmp_path, idle_minutes=30)
    assert result.returncode == 0, result.stderr
    assert _calls(fake_docker) == []


def test_stop_without_a_stamp_starts_the_clock_and_does_not_stop(
    fake_docker: Path, tmp_path: Path
) -> None:
    result = _idle_stop(fake_docker, tmp_path)
    assert result.returncode == 0, result.stderr
    assert _calls(fake_docker) == []
    assert (tmp_path / "stamp").exists()


def test_stop_after_the_idle_time_runs_one_stop_of_three_services(
    fake_docker: Path, tmp_path: Path
) -> None:
    _age_stamp(tmp_path, minutes=31)
    result = _idle_stop(fake_docker, tmp_path, idle_minutes=30)
    assert result.returncode == 0, result.stderr
    calls = _calls(fake_docker)
    assert len(calls) == 1
    argv = calls[0]
    assert argv[-3:] == THREE_SERVICES
    assert argv[argv.index("stop") + 1 : -3] == ["-t", "60"]  # Neo4j needs time to shut down
    assert "-p" in argv and argv[argv.index("-p") + 1] == "seshat"


def test_stop_releases_the_lock_when_it_ends(fake_docker: Path, tmp_path: Path) -> None:
    _age_stamp(tmp_path, minutes=31)
    _idle_stop(fake_docker, tmp_path)
    fd = os.open(tmp_path / "pytest.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if the stop kept the lock
    finally:
        os.close(fd)


# ── The shared project name: never down, never -v, never --remove-orphans ─────


def test_the_stop_names_exactly_the_three_test_services() -> None:
    assert list(stack.SERVICES) == THREE_SERVICES
    assert stack.PROJECT == "seshat"


def test_the_three_services_exist_in_the_test_compose_file() -> None:
    import yaml  # noqa: PLC0415

    services = yaml.safe_load(COMPOSE_FILE.read_text())["services"]
    assert sorted(services) == sorted(THREE_SERVICES)


@pytest.mark.parametrize("verb", ["stop", "start"])
def test_no_command_of_the_stack_code_holds_a_destructive_word(
    fake_docker: Path, tmp_path: Path, verb: str
) -> None:
    del verb
    _age_stamp(tmp_path, minutes=31)
    _idle_stop(fake_docker, tmp_path)
    ensured = stack.ensure_up(
        docker=str(fake_docker),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: False,
    )
    assert ensured
    calls = _calls(fake_docker)
    assert len(calls) == 2
    for argv in calls:
        assert not FORBIDDEN_WORDS & set(argv), argv


def test_the_stack_code_source_holds_no_down_or_orphan_removal() -> None:
    source = SCRIPT.read_text()
    for word in ('"down"', "'down'", "remove-orphans", '"-v"', "--volumes"):
        assert word not in source, word


# ── AC2: a run that needs the stack starts it ─────────────────────────────────


def test_ensure_up_does_nothing_when_all_three_ports_answer(
    fake_docker: Path, tmp_path: Path
) -> None:
    ok = stack.ensure_up(
        docker=str(fake_docker),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: True,
    )
    assert ok
    assert _calls(fake_docker) == []
    assert (tmp_path / "stamp").exists()  # use is recorded, so the idle clock restarts


def test_ensure_up_starts_the_three_services_without_recreating(
    fake_docker: Path, tmp_path: Path
) -> None:
    ok = stack.ensure_up(
        docker=str(fake_docker),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: False,
    )
    assert ok
    (argv,) = _calls(fake_docker)
    assert "--no-recreate" in argv and "--wait" in argv and "-d" in argv
    assert argv[argv.index("up") :][-3:] == THREE_SERVICES
    assert argv[argv.index("-p") + 1] == "seshat"
    # The bind mount of init.sql resolves against the project directory, not a worktree.
    assert argv[argv.index("--project-directory") + 1] == str(REPO)


def test_ensure_up_reports_a_failed_start_and_does_not_raise(tmp_path: Path) -> None:
    failing = tmp_path / "docker"
    failing.write_text("#!/bin/sh\nexit 3\n")
    failing.chmod(failing.stat().st_mode | stat.S_IXUSR)
    ok = stack.ensure_up(
        docker=str(failing),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: False,
    )
    assert ok is False


def test_ensure_up_survives_a_missing_docker(tmp_path: Path) -> None:
    ok = stack.ensure_up(
        docker=str(tmp_path / "no-such-docker"),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: False,
    )
    assert ok is False


def test_a_later_run_does_not_cut_a_hold_short(fake_docker: Path, tmp_path: Path) -> None:
    """`make test-infra-up HOLD=120`, then another worker's run with no hold (FRE-1979)."""
    kwargs = {
        "docker": str(fake_docker),
        "compose_file": COMPOSE_FILE,
        "project_dir": REPO,
        "stamp": tmp_path / "stamp",
        "probe": lambda: True,
    }
    stack.ensure_up(hold_minutes=120, **kwargs)  # type: ignore[arg-type]
    held_until = (tmp_path / "stamp").stat().st_mtime
    stack.ensure_up(hold_minutes=0, **kwargs)  # type: ignore[arg-type]
    assert (tmp_path / "stamp").stat().st_mtime >= held_until - 1


def test_a_hold_pushes_the_idle_clock_into_the_future(fake_docker: Path, tmp_path: Path) -> None:
    stack.ensure_up(
        docker=str(fake_docker),
        compose_file=COMPOSE_FILE,
        project_dir=REPO,
        stamp=tmp_path / "stamp",
        probe=lambda: True,
        hold_minutes=120,
    )
    # 31 minutes after the touch the stack is still inside the hold: no stop.
    then = (tmp_path / "stamp").stat().st_mtime - 31 * 60
    os.utime(tmp_path / "stamp", (then, then))
    result = _idle_stop(fake_docker, tmp_path, idle_minutes=30)
    assert result.returncode == 0, result.stderr
    assert _calls(fake_docker) == []


class _Item:
    def __init__(self, integration: bool) -> None:
        self._integration = integration

    def get_closest_marker(self, name: str) -> object | None:
        return object() if (name == "integration" and self._integration) else None


def _wants(items: list[_Item], *, environ: dict[str, str] | None = None, **flags: bool) -> bool:
    return stack.session_needs_stack(
        items,
        collect_only=flags.get("collect_only", False),
        is_xdist_worker=flags.get("is_xdist_worker", False),
        environ=environ or {},
    )


def test_a_run_with_an_integration_test_needs_the_stack() -> None:
    assert _wants([_Item(False), _Item(True)])


def test_a_unit_run_does_not_need_the_stack() -> None:
    assert not _wants([_Item(False), _Item(False)])
    assert not _wants([])


def test_ci_does_not_start_the_stack() -> None:
    assert not _wants([_Item(True)], environ={"CI": "true"})


def test_the_opt_out_does_not_start_the_stack() -> None:
    assert not _wants([_Item(True)], environ={"SESHAT_TEST_STACK_AUTOSTART": "0"})


def test_collect_only_and_xdist_workers_do_not_start_the_stack() -> None:
    assert not _wants([_Item(True)], collect_only=True)
    assert not _wants([_Item(True)], is_xdist_worker=True)


def test_the_hook_in_the_root_conftest_calls_the_decision() -> None:
    source = (REPO / "tests" / "conftest.py").read_text()
    assert "session_needs_stack" in source
    assert "pytest_collection_finish" in source


# ── The memory limits (FRE-1979 item 2) ───────────────────────────────────────


def test_neo4j_and_elasticsearch_have_a_memory_limit_and_a_small_heap() -> None:
    import yaml  # noqa: PLC0415

    services = yaml.safe_load(COMPOSE_FILE.read_text())["services"]
    for name in ("neo4j-test", "elasticsearch-test"):
        assert services[name].get("mem_limit"), f"{name} has no mem_limit"
    neo4j_env = services["neo4j-test"]["environment"]
    assert "NEO4J_server_memory_heap_max__size" in neo4j_env
    assert "NEO4J_server_memory_pagecache_size" in neo4j_env
    es_opts = [e for e in services["elasticsearch-test"]["environment"] if "ES_JAVA_OPTS" in e]
    assert es_opts and "-Xmx" in es_opts[0]


def test_the_test_compose_file_does_not_pin_the_project_name() -> None:
    """A pin would make a raw `compose -f` from a worktree act on the shared stack (FRE-1979).

    The script passes `-p seshat` itself. Without a pin, a raw command from a worktree starts a
    separate project and stays away from the shared containers and volumes.
    """
    import yaml  # noqa: PLC0415

    assert "name" not in yaml.safe_load(COMPOSE_FILE.read_text())


# ── The systemd unit runs the script with the system Python ───────────────────


def test_the_script_parses_under_the_system_python() -> None:
    """The unit runs `/usr/bin/python3`, which can be older than the project's 3.14.

    `ruff format` for 3.14 strips the parentheses of `except (A, B):`, and 3.13 rejects the
    result. The first run on the host hit this.
    """
    system_python = Path("/usr/bin/python3")
    if not system_python.exists():
        pytest.skip("no system python3")
    done = subprocess.run(
        [
            str(system_python),
            "-c",
            "import ast,sys; ast.parse(open(sys.argv[1]).read())",
            str(SCRIPT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_the_service_unit_runs_the_script_and_keeps_the_real_tmp() -> None:
    unit = (REPO / "docker" / "test-stack" / "seshat-test-stack-idle-stop.service").read_text()
    assert "scripts/infra_test_stack.py idle-stop" in unit
    assert "PrivateTmp=yes" not in unit  # a private /tmp would hide the pytest lock
    assert (
        "down"
        not in [
            line.split("=", 1)[-1].split()
            for line in unit.splitlines()
            if line.startswith("ExecStart")
        ][0]
    )


# ── The guard: an unmarked database test that skips for an unreachable stack is visible ─────


@pytest.mark.parametrize(
    "reason",
    [
        "test-stack Postgres unavailable (Multiple exceptions: [Errno 111] Connect call failed)",
        "test Postgres :5433 unreachable — run make test-infra-up",
        "Test Postgres (port 5433) not reachable — run make test-infra-up",
        "Neo4j not available (docker compose up -d)",
        "test Elasticsearch is not reachable",
        "Skipped: test-stack Postgres (:5433) unreachable",
    ],
)
def test_the_reasons_of_the_unmarked_database_tests_are_recognised(reason: str) -> None:
    assert stack.is_database_skip(reason)


@pytest.mark.parametrize(
    "reason",
    [
        "LLM server unavailable — LLM server at http://localhost:9099/v1/models not reachable",
        "requires the docker compose CLI",
        "root can read any file",
        "Requires PERSONAL_AGENT_INTEGRATION=1 and a live Docker daemon",
    ],
)
def test_other_skip_reasons_are_not_flagged(reason: str) -> None:
    assert not stack.is_database_skip(reason)


def test_the_root_conftest_reports_the_unmarked_database_skips() -> None:
    source = (REPO / "tests" / "conftest.py").read_text()
    assert "is_database_skip" in source
    assert "pytest_terminal_summary" in source


# ── FRE-2032: a test database older than init.sql is built again ─────────────


FAKE_PSQL_DOCKER = '''#!/usr/bin/env python3
"""A `docker` that plays postgres-test: one JSON state file, one JSON line per call."""
import json, os, re, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path)) if os.path.exists(state_path) else {}
argv = sys.argv[1:]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
sql = argv[argv.index("-c") + 1] if "-c" in argv else ""
log = state.setdefault("calls", [])
log.append({"argv": argv, "sql": sql, "stdin": stdin})
code = 0
if "shobj_description" in sql:
    print(state.get("comment", ""))
elif "pg_stat_activity" in sql:
    print(state.get("others", 0))
elif sql.startswith("DROP DATABASE"):
    state.pop("comment", None)
elif sql.startswith("COMMENT ON DATABASE"):
    state["comment"] = re.search(r"IS '([^']*)'", sql).group(1)
elif argv[-2:] == ["-f", "-"] and state.get("init_fails"):
    print("ERROR: boom", file=sys.stderr)
    code = 3
json.dump(state, open(state_path, "w"))
sys.exit(code)
'''


class _FakePostgres:
    """The fake `docker` and its state file."""

    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state.json"
        self.docker = tmp_path / "docker-psql"
        self.docker.write_text(FAKE_PSQL_DOCKER)
        self.docker.chmod(self.docker.stat().st_mode | stat.S_IXUSR)
        self.init_sql = tmp_path / "init.sql"
        self.init_sql.write_text("CREATE TABLE a (x int);\n")
        self.lock = tmp_path / "pytest.lock"

    def set(self, **values: object) -> None:
        data = json.loads(self.state.read_text()) if self.state.exists() else {}
        data.update(values)
        self.state.write_text(json.dumps(data))

    def calls(self) -> list[dict[str, Any]]:
        if not self.state.exists():
            return []
        return json.loads(self.state.read_text()).get("calls", [])  # type: ignore[no-any-return]

    def sqls(self) -> list[str]:
        return [str(c["sql"]) for c in self.calls() if c["sql"]]

    def rebuild(self, *, lock_held: bool = False) -> str:
        return stack.rebuild_if_stale(
            docker=str(self.docker),
            compose_file=COMPOSE_FILE,
            project_dir=REPO,
            init_sql=self.init_sql,
            lock=self.lock,
            lock_held=lock_held,
        )

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.init_sql.read_bytes()).hexdigest()


@pytest.fixture
def pg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakePostgres]:
    fake = _FakePostgres(tmp_path)
    monkeypatch.setenv("FAKE_STATE", str(fake.state))
    yield fake


def test_a_database_without_a_stored_hash_is_built_again_from_init_sql(pg: _FakePostgres) -> None:
    assert pg.rebuild() == "rebuilt"
    sqls = pg.sqls()
    drop = next(i for i, s in enumerate(sqls) if s.startswith("DROP DATABASE"))
    create = next(i for i, s in enumerate(sqls) if s.startswith("CREATE DATABASE"))
    comment = next(i for i, s in enumerate(sqls) if s.startswith("COMMENT ON DATABASE"))
    assert drop < create < comment
    assert pg.digest in sqls[comment]
    (init_call,) = [c for c in pg.calls() if c["argv"][-2:] == ["-f", "-"]]
    assert init_call["stdin"] == pg.init_sql.read_text()
    assert init_call["argv"][init_call["argv"].index("-d") + 1] == "personal_agent"


def test_a_second_ensure_changes_nothing(pg: _FakePostgres) -> None:
    assert pg.rebuild() == "rebuilt"
    before = len(pg.calls())
    assert pg.rebuild() == "current"
    writes = [s for s in pg.sqls()[before:] if not s.startswith("SELECT")]
    assert writes == []
    assert not [c for c in pg.calls()[before:] if c["argv"][-2:] == ["-f", "-"]]


def test_a_changed_init_sql_builds_the_database_again(pg: _FakePostgres) -> None:
    assert pg.rebuild() == "rebuilt"
    pg.init_sql.write_text("CREATE TABLE a (x int, y int);\n")
    assert pg.rebuild() == "rebuilt"
    assert pg.rebuild() == "current"


def test_a_database_that_another_session_uses_is_left_alone(pg: _FakePostgres) -> None:
    pg.set(others=2)
    assert pg.rebuild() == "busy"
    assert not [s for s in pg.sqls() if s.startswith(("DROP", "CREATE", "COMMENT"))]


def test_a_held_pytest_lock_stops_the_rebuild_unless_the_caller_holds_it(
    pg: _FakePostgres,
) -> None:
    with _hold(pg.lock):
        assert pg.rebuild() == "lock-held"
        assert not [s for s in pg.sqls() if s.startswith(("DROP", "CREATE", "COMMENT"))]
        assert pg.rebuild(lock_held=True) == "rebuilt"  # the caller is the run that holds it


def test_the_rebuild_releases_the_lock_it_took(pg: _FakePostgres) -> None:
    assert pg.rebuild() == "rebuilt"
    with _hold(pg.lock):  # would block for ever if the rebuild kept the lock
        pass


def test_a_failed_init_leaves_no_hash_so_the_next_run_tries_again(pg: _FakePostgres) -> None:
    pg.set(init_fails=True)
    assert pg.rebuild() == "failed"
    assert not [s for s in pg.sqls() if s.startswith("COMMENT")]
    pg.set(init_fails=False)
    assert pg.rebuild() == "rebuilt"


def test_the_rebuild_touches_only_postgres_test_and_uses_no_destructive_compose_word(
    pg: _FakePostgres,
) -> None:
    assert pg.rebuild() == "rebuilt"
    for call in pg.calls():
        argv = call["argv"]
        assert isinstance(argv, list)
        assert not FORBIDDEN_WORDS & set(argv), argv
        assert "exec" in argv and "postgres-test" in argv
        assert "elasticsearch-test" not in argv and "neo4j-test" not in argv
        assert argv[argv.index("-p") + 1] == "seshat"
        assert argv[argv.index("--project-directory") + 1] == str(REPO)


def test_the_ensure_command_checks_the_database_after_the_start(
    pg: _FakePostgres, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(stack, "ensure_up", lambda **kw: True)
    code = stack.main(
        [
            "ensure",
            "--docker",
            str(pg.docker),
            "--compose-file",
            str(COMPOSE_FILE),
            "--project-dir",
            str(REPO),
            "--init-sql",
            str(pg.init_sql),
            "--lock",
            str(pg.lock),
            "--stamp",
            str(pg.lock.parent / "stamp"),
        ]
    )
    assert code == 0
    assert "rebuilt" in capsys.readouterr().out
    assert any(s.startswith("COMMENT ON DATABASE") for s in pg.sqls())


def test_the_ensure_command_fails_when_the_rebuild_fails(
    pg: _FakePostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.set(init_fails=True)
    monkeypatch.setattr(stack, "ensure_up", lambda **kw: True)
    argv = [
        "ensure",
        "--docker",
        str(pg.docker),
        "--project-dir",
        str(REPO),
        "--init-sql",
        str(pg.init_sql),
        "--lock",
        str(pg.lock),
    ]
    assert stack.main(argv) == 1


def test_the_root_conftest_checks_the_database_under_the_lock_of_the_run() -> None:
    source = (REPO / "tests" / "conftest.py").read_text()
    assert "ensure_stack(lock_held=True)" in source
