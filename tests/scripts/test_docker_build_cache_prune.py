# ruff: noqa: D103
"""Tests for the weekly Docker build-cache prune (FRE-1880).

No test touches the real Docker daemon or the real disk. A fake `docker` and a fake `df` stand first
on PATH. The fake `docker` records its arguments. So each test proves the command lines that the
script runs on the VPS. The script must never prune images, volumes or the whole system.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_SCRIPT = _ROOT / "scripts" / "docker-build-cache-prune.sh"
_SERVICE = _ROOT / "infrastructure" / "systemd" / "seshat-docker-prune.service"
_TIMER = _ROOT / "infrastructure" / "systemd" / "seshat-docker-prune.timer"

_PRUNE_ARGS = "builder prune -a -f --filter until=168h"
_GIB = 1024**3

# Prune commands that must never appear in the script or in a unit file. "builder prune" is the
# only prune that the timer may run.
_FORBIDDEN = ("image prune", "system prune", "volume prune", "container prune", "network prune")

_FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
if [ "${FAKE_DOCKER_FAIL:-0}" = "1" ]; then
  echo "Error response from daemon" >&2
  exit 3
fi
echo "Total:	1.5GB"
"""

# The first call answers with the "before" figure, the second with the "after" figure. The count
# lives in a file, because each df call is its own process.
_FAKE_DF = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_DF_LOG"
n=$(wc -l < "$FAKE_DF_LOG")
echo "      Avail Use%"
if [ "$n" -le 1 ]; then
  echo "$FAKE_DF_BEFORE 87%"
else
  echo "$FAKE_DF_AFTER 85%"
fi
"""


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def fakes(tmp_path: Path) -> dict[str, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exe(bin_dir / "docker", _FAKE_DOCKER)
    _write_exe(bin_dir / "df", _FAKE_DF)
    return {
        "bin": bin_dir,
        "docker_log": tmp_path / "docker.log",
        "df_log": tmp_path / "df.log",
    }


def _run(
    fakes: dict[str, Path], *, fail: bool = False, script: Path = _SCRIPT
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{fakes['bin']}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(fakes["docker_log"]),
        "FAKE_DF_LOG": str(fakes["df_log"]),
        "FAKE_DF_BEFORE": str(26 * _GIB),
        "FAKE_DF_AFTER": str(31 * _GIB),
        "FAKE_DOCKER_FAIL": "1" if fail else "0",
        "DOCKER_ROOT": str(fakes["bin"].parent),
    }
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def test_script_is_executable_in_git() -> None:
    # Without the executable bit, systemd fails the unit with exit 203.
    assert _SCRIPT.is_file()
    assert _SCRIPT.stat().st_mode & stat.S_IXUSR
    out = subprocess.run(
        ["git", "ls-files", "-s", str(_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=_ROOT,
        check=False,
    ).stdout
    # Not yet tracked on a first run before `git add`: then the check is skipped.
    if out:
        assert out.startswith("100755"), out


def test_script_runs_exactly_one_docker_command_the_ticket_names(
    fakes: dict[str, Path],
) -> None:
    result = _run(fakes)
    assert result.returncode == 0, result.stderr
    assert fakes["docker_log"].read_text().splitlines() == [_PRUNE_ARGS]


def _forbidden_in(path: Path) -> list[str]:
    """Return the forbidden prune commands that a file contains (whitespace-insensitive)."""
    text = re.sub(r"\s+", " ", path.read_text())
    return [cmd for cmd in _FORBIDDEN if cmd in text]


@pytest.mark.parametrize("path", [_SCRIPT, _SERVICE, _TIMER], ids=lambda p: p.name)
def test_no_forbidden_prune_in_script_or_units(path: Path) -> None:
    assert _forbidden_in(path) == []


@pytest.mark.parametrize("forbidden", _FORBIDDEN)
def test_the_forbidden_guard_fires_on_a_seeded_negative(forbidden: str, tmp_path: Path) -> None:
    # The same guard must catch each command, also when the whitespace differs.
    seeded = tmp_path / "seeded.sh"
    seeded.write_text(_SCRIPT.read_text() + "\ndocker  " + forbidden.replace(" ", "   ") + " -f\n")
    assert _forbidden_in(seeded) == [forbidden]


def test_the_guard_does_not_flag_builder_prune_all(tmp_path: Path) -> None:
    # `builder prune -a` removes build cache only. It is the one prune that the job runs, so the
    # guard must let it pass. `image prune -a` is another command, and the guard must catch it.
    assert "docker builder prune -a -f" in _SCRIPT.read_text()
    assert _forbidden_in(_SCRIPT) == []
    seeded = tmp_path / "seeded.sh"
    seeded.write_text("docker builder prune -a -f --filter until=168h\n")
    assert _forbidden_in(seeded) == []
    seeded.write_text("docker image prune -a -f\n")
    assert _forbidden_in(seeded) == ["image prune"]


def test_the_only_prune_line_is_the_builder_prune_and_nothing_runs_through_eval() -> None:
    text = _SCRIPT.read_text()
    assert "eval " not in text
    prune_lines = [
        ln.strip()
        for ln in text.splitlines()
        if ln.lstrip().startswith("docker ") and "prune" in ln
    ]
    assert len(prune_lines) == 1
    assert prune_lines[0].startswith("docker " + _PRUNE_ARGS)


def test_script_logs_free_space_before_and_after_and_the_difference(
    fakes: dict[str, Path],
) -> None:
    result = _run(fakes)
    lines = result.stdout.splitlines()
    before = [ln for ln in lines if "free before" in ln]
    after = [ln for ln in lines if "free after" in ln]
    assert len(before) == 1 and len(after) == 1, result.stdout
    assert "26.0 GiB" in before[0] and "87%" in before[0]
    assert "31.0 GiB" in after[0] and "85%" in after[0]
    assert "reclaimed 5.0 GiB" in result.stdout
    # The order is: before, prune output, after.
    assert result.stdout.index("free before") < result.stdout.index("Total:")
    assert result.stdout.index("Total:") < result.stdout.index("free after")


def test_script_reads_the_docker_root_not_the_current_directory(
    fakes: dict[str, Path],
) -> None:
    _run(fakes)
    assert str(fakes["bin"].parent) in fakes["df_log"].read_text()


def test_failed_prune_is_logged_after_state_is_logged_and_exit_code_is_nonzero(
    fakes: dict[str, Path],
) -> None:
    result = _run(fakes, fail=True)
    assert result.returncode != 0
    assert "free after" in result.stdout
    assert "failed" in (result.stdout + result.stderr).lower()


def test_service_runs_the_script_as_a_oneshot_after_docker() -> None:
    text = _SERVICE.read_text()
    assert "Type=oneshot" in text
    assert "After=docker.service" in text
    exec_lines = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
    assert exec_lines == ["ExecStart=/opt/seshat/scripts/docker-build-cache-prune.sh"]


def test_timer_is_weekly_and_persistent_and_points_at_the_service() -> None:
    text = _TIMER.read_text()
    assert re.search(r"^OnCalendar=Sun \*-\*-\* \d\d:\d\d:\d\d$", text, re.M)
    assert "Persistent=true" in text
    assert "Unit=seshat-docker-prune.service" in text
    assert "WantedBy=timers.target" in text
