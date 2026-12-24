"""FRE-1981: no production start command runs ``uv``.

``uv run`` syncs the project with the default groups before it starts the program. The gateway image is
built with ``uv sync --frozen --no-dev``, so at each start of a new container ``uv run`` fetched the
packages of the dev group (and a build tool that ``uv.lock`` does not pin), and it needed the internet.
It also stayed alive beside the service. A start command must call the program of the venv directly.

The files are parsed, never grepped as text: a comment that names ``uv run`` is not a start command.
Compose files are read for ``command``, ``entrypoint`` and ``healthcheck.test``. Dockerfiles are read for
``CMD``, ``ENTRYPOINT`` and ``HEALTHCHECK``, with continuation lines joined and comment lines dropped.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()

#: ``uv`` or ``uvx`` as a program word. ``uvicorn`` and ``/app/.venv/bin/uvicorn`` do not match: the
#: word must end at the name, and a name that goes on (``uvicorn``, ``uv-cache``) is another word.
_UV_WORD = re.compile(r"(?<![\w-])uvx?(?![\w-])")

_START_KEYS = ("command", "entrypoint")


def uses_uv(text: str) -> bool:
    """Return whether a start command text calls ``uv`` or ``uvx``."""
    return _UV_WORD.search(text) is not None


def _as_text(value: Any) -> str:
    """Join a compose command (a string or a list of words) into one text, without comment lines.

    The command of ``seshat-gateway`` is a shell script with comment lines. A comment is not run.
    """
    if isinstance(value, str):
        text = value
    elif isinstance(value, Sequence):
        text = "\n".join(str(item) for item in value)
    else:
        return ""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def compose_start_commands(doc: Mapping[str, Any], source: str) -> Iterator[tuple[str, str]]:
    """Yield the start commands and health checks of every service of a parsed compose file."""
    for name, service in (doc.get("services") or {}).items():
        if not isinstance(service, Mapping):
            continue
        for key in _START_KEYS:
            if key in service:
                yield f"{source}:{name}.{key}", _as_text(service[key])
        health = service.get("healthcheck")
        if isinstance(health, Mapping) and "test" in health:
            yield f"{source}:{name}.healthcheck", _as_text(health["test"])


def dockerfile_instructions(text: str) -> list[str]:
    """Return the instructions of a Dockerfile, one string each.

    Comment lines are dropped (also between continuation lines), and a line that ends in a backslash
    is joined to the next one.
    """
    instructions: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        instructions.append(current + line)
        current = ""
    if current:
        instructions.append(current)
    return instructions


def dockerfile_start_commands(text: str, source: str) -> Iterator[tuple[str, str]]:
    """Yield the ``CMD``, ``ENTRYPOINT`` and ``HEALTHCHECK`` command of a Dockerfile."""
    for instruction in dockerfile_instructions(text):
        keyword, _, rest = instruction.partition(" ")
        keyword = keyword.upper()
        if keyword not in {"CMD", "ENTRYPOINT", "HEALTHCHECK"}:
            continue
        rest = rest.strip()
        if keyword == "HEALTHCHECK":
            if rest.upper() == "NONE":
                continue
            # Options (--interval=10s ...) come before the CMD word.
            rest = re.sub(r"^(?:--\S+\s+)*CMD\s+", "", rest, flags=re.IGNORECASE)
        if rest.startswith("["):
            try:
                words = json.loads(rest)
            except json.JSONDecodeError:
                words = None
            if isinstance(words, list):
                rest = "\n".join(str(word) for word in words)
        yield f"{source}:{keyword}", rest


def all_start_commands() -> list[tuple[str, str]]:
    """Collect the start commands of every compose file and Dockerfile of the repository."""
    found: list[tuple[str, str]] = []
    compose_files = sorted(
        {*_ROOT.glob("docker-compose*.yml"), *_ROOT.glob("docker/**/docker-compose*.yml")}
    )
    for path in compose_files:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        found.extend(compose_start_commands(doc, str(path.relative_to(_ROOT))))
    dockerfiles = sorted({*_ROOT.glob("Dockerfile*"), *_ROOT.glob("docker/**/Dockerfile*")})
    for path in dockerfiles:
        found.extend(
            dockerfile_start_commands(
                path.read_text(encoding="utf-8"), str(path.relative_to(_ROOT))
            )
        )
    return found


def test_no_production_start_command_runs_uv() -> None:
    """A start command, an entrypoint or a health check that runs ``uv`` fails the test."""
    offenders = [source for source, text in all_start_commands() if uses_uv(text)]
    assert offenders == [], f"these start commands run uv: {offenders}"


def test_the_scan_reaches_the_gateway_start_commands() -> None:
    """The scan is not empty: it holds the compose command and the image CMD of the gateway."""
    sources = {source for source, _ in all_start_commands()}
    assert "docker-compose.cloud.yml:seshat-gateway.command" in sources
    assert "Dockerfile.gateway:CMD" in sources
    assert "Dockerfile.gateway:HEALTHCHECK" in sources


def test_the_gateway_starts_the_program_of_the_venv() -> None:
    """Both places name ``/app/.venv/bin/uvicorn`` for the service app."""
    commands = dict(all_start_commands())
    assert "/app/.venv/bin/uvicorn" in commands["docker-compose.cloud.yml:seshat-gateway.command"]
    assert "/app/.venv/bin/uvicorn" in commands["Dockerfile.gateway:CMD"]


class TestTheDetectorCanFail:
    """Seeded negatives: the old commands, and the shapes that a plain grep would get wrong."""

    def test_the_old_compose_command_is_found(self) -> None:
        """The command of 2026-12-24."""
        assert uses_uv(
            "until curl -sf http://neo4j:7474 -o /dev/null; do sleep 3; done\n"
            "exec uv run uvicorn personal_agent.service.app:app --host 0.0.0.0 --port 9001"
        )

    def test_the_old_dockerfile_cmd_is_found(self) -> None:
        """The old CMD, in its JSON form."""
        text = 'CMD ["uv", "run", "uvicorn", "personal_agent.service.app:app"]'
        [(_, command)] = list(dockerfile_start_commands(text, "Dockerfile.x"))
        assert uses_uv(command)

    def test_a_path_to_uv_and_uvx_are_found(self) -> None:
        """A full path to the program does not hide it."""
        assert uses_uv("/usr/local/bin/uv run python -m x")
        assert uses_uv("exec uvx ruff check")
        assert uses_uv("cd /app && uv sync")

    def test_the_venv_program_is_not_found(self) -> None:
        """``uvicorn`` starts with the letters ``uv`` and is the program that must stay."""
        assert not uses_uv("exec /app/.venv/bin/uvicorn personal_agent.service.app:app")
        assert not uses_uv("exec uvicorn personal_agent.service.app:app")

    def test_a_comment_line_in_a_shell_command_is_not_run(self) -> None:
        """The script of ``sh -c`` can hold comment lines that name uv."""
        doc = yaml.safe_load(
            "services:\n  a:\n    command: [sh, -c, '# uv run x\nexec /app/.venv/bin/uvicorn y']\n"
        )
        [(_, text)] = list(compose_start_commands(doc, "f"))
        assert not uses_uv(text)

    def test_a_comment_in_a_compose_file_is_not_a_command(self) -> None:
        """The comment of docker-compose.cloud.yml about `uv run agent` is not read."""
        doc = yaml.safe_load(
            "services:\n  a:\n    # `uv run agent` keeps a route\n    command: [x]\n"
        )
        assert [t for _, t in compose_start_commands(doc, "f")] == ["x"]

    def test_a_comment_in_a_dockerfile_is_not_a_command(self) -> None:
        """Comment lines are dropped, also between continuation lines."""
        text = '# CMD uv run x\nRUN a \\\n  # uv run here\n  && b\nCMD ["/app/.venv/bin/uvicorn"]\n'
        commands = [t for _, t in dockerfile_start_commands(text, "D")]
        assert commands == ["/app/.venv/bin/uvicorn"]

    def test_a_health_check_is_read_after_its_options(self) -> None:
        """The options of HEALTHCHECK come before the CMD word."""
        text = "HEALTHCHECK --interval=10s --retries=5 \\\n  CMD uv run python -c 1 || exit 1\n"
        [(_, command)] = list(dockerfile_start_commands(text, "D"))
        assert command.startswith("uv run")
        assert uses_uv(command)

    def test_a_compose_health_check_is_read(self) -> None:
        """``healthcheck.test`` is a start-time program too."""
        doc = yaml.safe_load(
            'services:\n  a:\n    healthcheck:\n      test: ["CMD", "uv", "run", "x"]\n'
        )
        [(source, text)] = list(compose_start_commands(doc, "f"))
        assert source == "f:a.healthcheck"
        assert uses_uv(text)


@pytest.mark.parametrize("text", ["", "CMD", "FROM x"])
def test_an_empty_or_unrelated_dockerfile_gives_no_command(text: str) -> None:
    """No crash on odd input."""
    assert [t for _, t in dockerfile_start_commands(text, "D") if uses_uv(t)] == []
