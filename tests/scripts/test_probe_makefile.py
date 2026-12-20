# ruff: noqa: D103
"""The commands that ``make probe-turn`` and ``make probe-read`` build hold no secret (FRE-1888).

``make -n`` prints the recipe without running it, so no test here calls a service.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TRACE = "11111111-2222-4333-8444-555555555555"
SECRETS = ("sk-test-es-secret", "cf-test-client-secret", "cf-test-client-id")


def _dry_run(*args: str) -> str:
    env = {
        **os.environ,
        "CF_PROBE_CLIENT_SECRET": SECRETS[1],
        "CF_PROBE_CLIENT_ID": SECRETS[2],
        "ES_TOOLS_RO_PASSWORD": SECRETS[0],
    }
    done = subprocess.run(
        ["make", "-n", "-C", str(ROOT), *args], capture_output=True, text=True, env=env, check=True
    )
    return done.stdout


def test_probe_turn_command_has_no_secret_and_passes_the_message_by_variable() -> None:
    out = _dry_run("probe-turn", 'MSG=say "hi"; echo pwned', "SESSION=abc", "MODEL=m")
    assert '--message="$MSG"' in out  # the shell expands it, so the text is never re-parsed
    assert "pwned" not in out.split("--message")[0]
    for secret in SECRETS:
        assert secret not in out
    for word in ("secret", "password", "CF-Access", "Authorization", "token"):
        assert word.lower() not in out.lower()


def test_probe_turn_passes_timeout_only_when_given() -> None:
    assert '--timeout "600"' in _dry_run("probe-turn", "MSG=hi", "TIMEOUT=600")
    assert "--timeout" not in _dry_run("probe-turn", "MSG=hi", "MODEL=m")


def test_probe_turn_requires_a_message() -> None:
    done = subprocess.run(
        ["make", "-C", str(ROOT), "probe-turn"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2
    assert "MSG" in done.stdout + done.stderr


def test_probe_read_pipes_both_passwords_through_stdin_from_pass() -> None:
    out = _dry_run("probe-read", f"TRACE={TRACE}")
    assert "pass show seshat/ES_TOOLS_RO_PASSWORD" in out
    assert "pass show seshat/GRAFANA_RO_PASSWORD" in out
    # printf is a shell builtin, so the secret is in no process argument; the pipe feeds stdin.
    assert out.count("printf '%s\\n' \"$(pass show") == 2
    assert "| uv run python -m scripts.probe.read_back" in out
    assert '--trace="$TRACE"' in out
    for secret in SECRETS:
        assert secret not in out
    for word in ("--password", "--es-password", "-p ", "PGPASSWORD", "curl", "psql"):
        assert word not in out
    # AC3: the superuser is not named in the recipe.
    assert "ES_ELASTIC_PASSWORD" not in out


def test_probe_read_requires_a_trace() -> None:
    done = subprocess.run(
        ["make", "-C", str(ROOT), "probe-read"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2
    assert "TRACE" in done.stdout + done.stderr


def test_the_targets_are_phony_and_listed_in_help() -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert "probe-turn probe-read" in makefile.split("help:")[0]
    assert "probe-turn:  ##" in makefile
    assert "probe-read:  ##" in makefile


@pytest.mark.parametrize("path", ["docs/guides/PROBE_TURNS.md"])
def test_the_guide_exists(path: str) -> None:
    assert (ROOT / path).is_file()


def test_no_ladder_row_is_authored_here_and_master_is_gated_on_a_dated_grant() -> None:
    console = (ROOT / "docs/plans/OWNER_CONSOLE.md").read_text()
    # Only the owner moves a ladder row: a probe row is allowed only with an owner-dated grant.
    probe_rows = [line for line in console.splitlines() if "probe-turn" in line]
    for row in probe_rows:
        granted = row.split("|")[3]
        assert re.search(r"\d{4}-\d{2}-\d{2} · owner", granted), row
    guide = (ROOT / "docs/guides/PROBE_TURNS.md").read_text()
    assert "## Authority" in guide
    skill = (ROOT / ".claude/skills/master/SKILL.md").read_text()
    assert "owner-dated grant" in skill
    assert "A proposal" in skill and "grants nothing" in skill
