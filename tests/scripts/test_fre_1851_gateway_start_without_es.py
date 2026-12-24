"""FRE-1851: the gateway container starts without Elasticsearch, and still waits for Neo4j.

The command of ``seshat-gateway`` in the cloud compose file waited for Elasticsearch with no limit.
A restart while Elasticsearch was down then kept Seshat off for the whole outage, and the late
attach (FRE-361) never ran.

The compose file is parsed, never rendered (``docker compose config`` would print ``.env``). Compose
turns ``$$`` into ``$`` before the container shell runs the command, so each test does the same, then
runs the real shell text with stubs for ``curl``, ``sleep`` and ``uvicorn`` (the venv path is mapped to the stub directory). The stub
``sleep`` does not sleep. It records the seconds, and it ends the whole script after a limit, which is
how a test sees a wait that never ends.
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from typing import Any

import yaml

_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.cloud.yml"

#: A wait that goes past this many stub sleeps never ends.
_STUCK_AFTER_SLEEPS = 200


def _command() -> str:
    services: dict[str, Any] = yaml.safe_load(_COMPOSE.read_text())["services"]
    command = services["seshat-gateway"]["command"]
    assert command[:2] == ["sh", "-c"]
    return str(command[2]).replace("$$", "$")


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    tmp_path: Path, *, es_codes: list[str], neo4j_up: bool = True
) -> tuple[subprocess.CompletedProcess[str], list[int]]:
    """Run the command. ``es_codes`` is what Elasticsearch answers on each try, the last one for good.

    Returns:
        The process, and the seconds of each stub ``sleep``.
    """
    (tmp_path / "es_codes").write_text("\n".join(es_codes) + "\n")
    # The stub reads the next code, and keeps the last one.
    _stub(
        tmp_path,
        "curl",
        f"""
case "$*" in
  *elasticsearch:9200*)
    n=$(cat "{tmp_path}/es_try" 2>/dev/null || echo 0)
    n=$((n + 1)); echo "$n" > "{tmp_path}/es_try"
    total=$(wc -l < "{tmp_path}/es_codes")
    [ "$n" -gt "$total" ] && n="$total"
    sed -n "${{n}}p" "{tmp_path}/es_codes"
    exit 0 ;;
  *neo4j:7474*)
    [ "{int(neo4j_up)}" = "1" ] && exit 0
    exit 7 ;;
esac
exit 99
""",
    )
    _stub(
        tmp_path,
        "sleep",
        f"""
echo "$1" >> "{tmp_path}/sleeps"
[ "$(wc -l < "{tmp_path}/sleeps")" -gt {_STUCK_AFTER_SLEEPS} ] && kill -TERM $PPID
exit 0
""",
    )
    _stub(tmp_path, "uvicorn", f'echo "uvicorn $*" > "{tmp_path}/started"')
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    command = _command().replace("/app/.venv/bin/", f"{tmp_path}/")  # FRE-1981: the venv program
    done = subprocess.run(
        ["sh", "-c", command], capture_output=True, text=True, env=env, timeout=30
    )
    sleeps_file = tmp_path / "sleeps"
    sleeps = [int(s) for s in sleeps_file.read_text().split()] if sleeps_file.exists() else []
    return done, sleeps


def _started(tmp_path: Path) -> bool:
    return (tmp_path / "started").exists()


class TestElasticsearchWaitIsBounded:
    """The wait for Elasticsearch ends, and the gateway starts."""

    def test_elasticsearch_down_for_good_starts_after_about_a_minute(self, tmp_path: Path) -> None:
        """Elasticsearch down for good starts after about a minute."""
        done, sleeps = _run(tmp_path, es_codes=["000"])
        assert done.returncode == 0, done.stderr
        assert _started(tmp_path)
        assert "uvicorn personal_agent.service.app:app" in (tmp_path / "started").read_text()
        assert 57 <= sum(sleeps) <= 66  # about 60 seconds

    def test_it_says_once_that_it_starts_without_elasticsearch(self, tmp_path: Path) -> None:
        """It says once that it starts without elasticsearch."""
        done, _ = _run(tmp_path, es_codes=["000"])
        lines = [line for line in done.stdout.splitlines() if "without" in line.lower()]
        assert len(lines) == 1
        assert "elasticsearch" in lines[0].lower()
        assert "60" in lines[0]

    def test_an_answer_ends_the_wait_at_once(self, tmp_path: Path) -> None:
        """An answer ends the wait at once."""
        done, sleeps = _run(tmp_path, es_codes=["200"])
        assert _started(tmp_path)
        assert sleeps == []
        assert "without" not in done.stdout.lower()

    def test_a_401_counts_as_an_answer(self, tmp_path: Path) -> None:
        """FRE-361: with security on, an unauthenticated request gets 401. That is up."""
        _, sleeps = _run(tmp_path, es_codes=["401"])
        assert _started(tmp_path)
        assert sleeps == []

    def test_elasticsearch_that_comes_back_in_time_is_waited_for(self, tmp_path: Path) -> None:
        """Elasticsearch that comes back in time is waited for."""
        done, sleeps = _run(tmp_path, es_codes=["000", "000", "000", "200"])
        assert _started(tmp_path)
        assert len(sleeps) == 3
        assert "without" not in done.stdout.lower()


class TestNeo4jWaitIsKept:
    """Memory needs Neo4j, so its wait has no limit."""

    def test_neo4j_down_keeps_the_gateway_from_starting(self, tmp_path: Path) -> None:
        """Neo4j down keeps the gateway from starting."""
        done, sleeps = _run(tmp_path, es_codes=["200"], neo4j_up=False)
        assert not _started(tmp_path)
        assert done.returncode != 0  # the stub ended a wait that did not end
        assert len(sleeps) > _STUCK_AFTER_SLEEPS
        assert "waiting for neo4j" in done.stdout

    def test_both_down_gives_up_on_elasticsearch_only(self, tmp_path: Path) -> None:
        """Both down gives up on elasticsearch only."""
        done, _ = _run(tmp_path, es_codes=["000"], neo4j_up=False)
        assert "without" in done.stdout.lower()  # it gave up on Elasticsearch
        assert not _started(tmp_path)  # and still waits for Neo4j
        assert "waiting for neo4j" in done.stdout


def test_no_other_compose_file_waits_for_elasticsearch() -> None:
    """The other compose files have no such loop."""
    for path in _COMPOSE.parent.glob("docker-compose*.yml"):
        if path == _COMPOSE:
            continue
        text = path.read_text()
        assert "waiting for elasticsearch" not in text, path.name
        assert 'elasticsearch:9200/_cluster/health)" != ' not in text, path.name
