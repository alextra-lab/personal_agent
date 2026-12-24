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
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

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
