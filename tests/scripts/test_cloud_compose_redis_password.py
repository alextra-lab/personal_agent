"""FRE-1915: the cloud Redis starts with a password from ``REDIS_PASSWORD``, and still starts without one.

The compose file is parsed, never rendered: ``docker compose config`` would interpolate ``.env``
and print its secrets. Compose turns ``$$`` into ``$`` before the container shell runs the
command, so each test does the same, then runs the real shell text with a stub ``redis-server``
and a stub ``redis-cli`` on ``PATH``. Run against the real ``redis:7.4.12-alpine`` image once,
by hand (see the PR body).
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.cloud.yml"
_PASSWORD = "seeded-Redis.pw_Tq7x91~+="


def _services() -> dict[str, Any]:
    services: dict[str, Any] = yaml.safe_load(_COMPOSE.read_text())["services"]
    return services


def _shell(text: str) -> str:
    """What the container shell receives: compose has turned ``$$`` into ``$``."""
    return text.replace("$$", "$")


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    tmp_path: Path, command: list[str], password: str | None
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "RECORD": str(tmp_path / "record")}
    if password is not None:
        env["REDIS_PASSWORD"] = password
    return subprocess.run(command, capture_output=True, text=True, env=env, timeout=20)


def _server_command() -> list[str]:
    command = _services()["redis"]["command"]
    assert command[:2] == ["sh", "-c"]
    return ["sh", "-c", _shell(command[2])]


def _health_command() -> list[str]:
    test = _services()["redis"]["healthcheck"]["test"]
    assert test[0] == "CMD-SHELL"
    return ["sh", "-c", _shell(test[1])]


def _record_server(tmp_path: Path) -> None:
    """Stand in for the image entrypoint, which then starts ``redis-server`` as the redis user."""
    _stub(tmp_path, "docker-entrypoint.sh", 'echo "$@" > "$RECORD.argv"; cat > "$RECORD.stdin"')


@pytest.mark.parametrize("password", [None, ""])
def test_with_no_password_redis_starts_with_no_requirepass(
    tmp_path: Path, password: str | None
) -> None:
    """An unset or empty ``REDIS_PASSWORD`` (compose gives ``""``) leaves Redis open, as before."""
    _record_server(tmp_path)

    done = _run(tmp_path, _server_command(), password)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "record.argv").read_text().strip() == "redis-server - --appendonly yes"
    assert "requirepass" not in (tmp_path / "record.stdin").read_text()


def test_with_a_password_redis_reads_requirepass_from_stdin_and_argv_holds_no_password(
    tmp_path: Path,
) -> None:
    _record_server(tmp_path)

    done = _run(tmp_path, _server_command(), _PASSWORD)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "record.stdin").read_text().strip() == f"requirepass {_PASSWORD}"
    assert _PASSWORD not in (tmp_path / "record.argv").read_text()
    assert _PASSWORD not in _services()["redis"]["command"][2]


def test_the_server_starts_through_the_image_entrypoint_so_that_redis_does_not_run_as_root() -> (
    None
):
    """The entrypoint drops to the ``redis`` user only when its first argument is ``redis-server``.

    A bare ``sh -c ... redis-server`` keeps Redis at uid 0 (FRE-1915 review). The real image was
    checked by hand: ``ps`` shows the ``redis`` user (uid 999), with and without a password.
    """
    text = _services()["redis"]["command"][2]
    assert "exec docker-entrypoint.sh redis-server - --appendonly yes" in text
    assert "exec redis-server" not in text


@pytest.mark.parametrize(
    "bad", ["has space", 'quo"te', "dollar$x", "back\\slash", "new\nline", "hash#x"]
)
def test_a_password_with_a_character_outside_the_allowed_set_stops_redis_without_printing_it(
    tmp_path: Path, bad: str
) -> None:
    """Redis would print the config line, password included, to ``docker logs`` (FRE-1915 review)."""
    _record_server(tmp_path)

    done = _run(tmp_path, _server_command(), bad)

    assert done.returncode != 0
    assert "A-Za-z0-9._~+=-" in done.stderr
    assert bad not in done.stdout + done.stderr
    assert not (tmp_path / "record.argv").exists()  # the entrypoint was never started


def test_every_allowed_character_is_accepted(tmp_path: Path) -> None:
    _record_server(tmp_path)
    allowed = "AZaz09._~+=-"

    done = _run(tmp_path, _server_command(), allowed)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "record.stdin").read_text().strip() == f"requirepass {allowed}"


def test_the_server_command_has_no_interpolated_password() -> None:
    """Every ``$`` of the command is escaped, so compose never copies the value into the file it renders."""
    text = "\n".join(_services()["redis"]["command"])
    assert "${REDIS_PASSWORD" not in text.replace("$${", "")
    assert _services()["redis"]["environment"]["REDIS_PASSWORD"] == "${REDIS_PASSWORD:-}"


def _record_cli(tmp_path: Path, expected: str) -> None:
    """A ``redis-cli`` that answers PONG only for the right ``REDISCLI_AUTH`` (``-a`` is not read)."""
    _stub(
        tmp_path,
        "redis-cli",
        'echo "$@" > "$RECORD.cliargv"; echo "${REDISCLI_AUTH+set}" > "$RECORD.authset"\n'
        f'if [ -n "{expected}" ] && [ "$REDISCLI_AUTH" != "{expected}" ]; then\n'
        "  echo 'NOAUTH Authentication required.'; exit 0\n"
        "fi\n"
        "echo PONG",
    )


def test_the_healthcheck_authenticates_through_the_environment_not_argv(tmp_path: Path) -> None:
    _record_cli(tmp_path, _PASSWORD)

    done = _run(tmp_path, _health_command(), _PASSWORD)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "record.cliargv").read_text().strip() == "ping"
    assert _PASSWORD not in _services()["redis"]["healthcheck"]["test"][1]


def test_the_healthcheck_fails_when_redis_answers_noauth(tmp_path: Path) -> None:
    """``redis-cli ping`` exits 0 on NOAUTH, so a check that read the exit code would pass."""
    _record_cli(tmp_path, _PASSWORD)

    done = _run(tmp_path, _health_command(), "a-wrong-password")

    assert done.returncode != 0


@pytest.mark.parametrize("password", [None, ""])
def test_the_healthcheck_with_no_password_sets_no_auth_variable(
    tmp_path: Path, password: str | None
) -> None:
    """An empty ``REDISCLI_AUTH`` would send ``AUTH ""`` and fail against an open Redis."""
    _record_cli(tmp_path, "")

    done = _run(tmp_path, _health_command(), password)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "record.authset").read_text().strip() == ""


def test_the_gateway_gets_the_password_as_its_own_setting_and_not_the_raw_name() -> None:
    env = _services()["seshat-gateway"]["environment"]
    assert env["AGENT_EVENT_BUS_REDIS_PASSWORD"] == "${REDIS_PASSWORD:-}"
    assert (
        env["REDIS_PASSWORD"] == ""
    )  # env_file hands the whole .env over; the raw name is blanked
    assert "@" not in env["AGENT_EVENT_BUS_REDIS_URL"]


def test_no_redis_variable_of_the_compose_file_is_required() -> None:
    """``${VAR:?}`` would break every compose command until the secret exists."""
    text = _COMPOSE.read_text()
    assert "REDIS_PASSWORD:?" not in text
