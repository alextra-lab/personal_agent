# ruff: noqa: D103
"""Tests for the hourly disk-space warning (FRE-1987).

No test touches the real disk, the real Docker daemon or the real network. A fake `df`, `docker` and
`curl` stand first on PATH. `git` and `du` are real tools behind a wrapper that records each call,
and the merged-worktree part runs on a throwaway repository.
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
_SCRIPT = _ROOT / "scripts" / "disk-space-check.sh"
_SERVICE = _ROOT / "infrastructure" / "systemd" / "seshat-disk-check.service"
_TIMER = _ROOT / "infrastructure" / "systemd" / "seshat-disk-check.timer"

_FAKE_URL = "https://push.example.invalid/fake-topic"
_MIB = 1024**2
_GIB = 1024**3

_FAKE_DF = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG_DIR/df.log"
echo "Use% Avail"
echo "${FAKE_DF_PCT}% ${FAKE_DF_AVAIL}"
"""
_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG_DIR/docker.log"
echo "Images|9.2GB (60%)"
echo "Containers|0B"
echo "Local Volumes|50GB (90%)"
echo "Build Cache|14.1GB"
"""
_FAKE_CURL = """#!/usr/bin/env bash
cat >> "$FAKE_LOG_DIR/curl.log"
echo "----" >> "$FAKE_LOG_DIR/curl.log"
[ "${FAKE_CURL_FAIL:-0}" = "1" ] && exit 22
exit 0
"""
_WRAPPER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG_DIR/{name}.log"
exec /usr/bin/{name} "$@"
"""


def _exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def rig(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _exe(bin_dir / "df", _FAKE_DF)
    _exe(bin_dir / "docker", _FAKE_DOCKER)
    _exe(bin_dir / "curl", _FAKE_CURL)
    for name in ("git", "du"):
        _exe(bin_dir / name, _WRAPPER.replace("{name}", name))
    (tmp_path / "logs").mkdir()
    (tmp_path / "state").mkdir()
    # A repository with one merged worktree (2 MiB) and one unmerged worktree (1 MiB).
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    wt = repo / ".claude" / "worktrees"
    wt.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "-b", "merged-one", str(wt / "merged-one"))
    _git(repo, "worktree", "add", "-q", "-b", "open-one", str(wt / "open-one"))
    (wt / "merged-one" / "blob").write_bytes(b"x" * 2 * _MIB)
    (wt / "open-one" / "blob").write_bytes(b"x" * _MIB)
    (wt / "open-one" / "f.txt").write_text("work")
    _git(wt / "open-one", "add", "f.txt")
    _git(wt / "open-one", "commit", "-q", "-m", "unmerged work")
    return tmp_path


def _run(
    rig: Path,
    *,
    pct: int = 91,
    today: str = "2026-12-24",
    curl_fail: bool = False,
    url: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{rig / 'bin'}:{os.environ['PATH']}",
        "HOME": str(rig),
        "FAKE_LOG_DIR": str(rig / "logs"),
        "FAKE_DF_PCT": str(pct),
        "FAKE_DF_AVAIL": str(12 * _GIB),
        "FAKE_CURL_FAIL": "1" if curl_fail else "0",
        "DISK_CHECK_STATE_DIR": str(rig / "state"),
        "DISK_CHECK_REPO": str(rig / "repo"),
        "DISK_CHECK_MAIN_REF": "main",
        "DISK_CHECK_TODAY": today,
    }
    if url:
        env["SESHAT_BACKUP_NTFY_URL"] = _FAKE_URL
    return subprocess.run(
        ["bash", str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False
    )


def _sent(rig: Path) -> list[str]:
    log = rig / "logs" / "curl.log"
    return [m for m in log.read_text().split("----\n") if m] if log.exists() else []


def _called(rig: Path, tool: str) -> bool:
    return (rig / "logs" / f"{tool}.log").exists()


def test_script_is_executable_in_git() -> None:
    assert _SCRIPT.stat().st_mode & stat.S_IXUSR
    out = subprocess.run(
        ["git", "ls-files", "-s", str(_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=_ROOT,
        check=False,
    ).stdout
    if out:
        assert out.startswith("100755"), out


def test_over_the_limit_sends_exactly_one_message(rig: Path) -> None:
    result = _run(rig)
    assert result.returncode == 0, result.stderr
    sent = _sent(rig)
    assert len(sent) == 1
    assert (rig / "state" / "last-alert-date").read_text().strip() == "2026-12-24"


def test_message_says_how_full_and_names_the_three_parts_largest_first(rig: Path) -> None:
    _run(rig)
    message = _sent(rig)[0]
    assert "91 percent full" in message
    assert "12.0 GiB free" in message
    # Build cache 14.1 GB, images 9.2 GB (decimal units), merged worktrees about 2 MiB.
    order = [message.index(p) for p in ("Docker build cache", "unused images", "merged worktrees")]
    assert order == sorted(order)
    assert "Docker build cache 13.1 GiB" in message
    assert "unused images 8.6 GiB" in message
    assert re.search(r"merged worktrees [23] MiB", message)  # the unmerged worktree is not counted
    assert "Nothing was removed" in message


def test_the_url_is_read_from_stdin_not_from_argv_or_the_log(rig: Path) -> None:
    result = _run(rig)
    assert _FAKE_URL in _sent(rig)[0]  # curl receives it as a config on standard input
    assert _FAKE_URL not in result.stdout + result.stderr
    # `curl -K -` reads the config from stdin: the fake logs stdin only, and argv has no URL.
    assert "-K -" in _SCRIPT.read_text()


def test_a_second_check_on_the_same_day_sends_none(rig: Path) -> None:
    _run(rig)
    again = _run(rig)
    assert again.returncode == 0
    assert len(_sent(rig)) == 1


def test_the_next_day_sends_again(rig: Path) -> None:
    _run(rig)
    _run(rig, today="2026-12-25")
    assert len(_sent(rig)) == 2


@pytest.mark.parametrize("pct", [85, 40])
def test_at_or_under_the_limit_sends_none_and_runs_only_df(rig: Path, pct: int) -> None:
    result = _run(rig, pct=pct)
    assert result.returncode == 0
    assert _sent(rig) == []
    # Cheap: no docker, no git, no du below the limit.
    assert [t for t in ("docker", "git", "du") if _called(rig, t)] == []
    assert not (rig / "state" / "last-alert-date").exists()


def test_a_failed_send_leaves_no_marker_so_the_next_hour_tries_again(rig: Path) -> None:
    failed = _run(rig, curl_fail=True)
    assert failed.returncode != 0
    assert not (rig / "state" / "last-alert-date").exists()
    retry = _run(rig)
    assert retry.returncode == 0
    assert len(_sent(rig)) == 2  # the failed attempt and the good one
    assert (rig / "state" / "last-alert-date").exists()


def test_no_url_fails_and_leaves_no_marker(rig: Path) -> None:
    result = _run(rig, url=False)
    assert result.returncode != 0
    assert "no ntfy URL" in result.stdout
    assert _sent(rig) == []
    assert not (rig / "state" / "last-alert-date").exists()


def test_the_script_removes_nothing() -> None:
    text = _SCRIPT.read_text()
    for forbidden in ("prune", "rmi", "rm -", "rm ", "worktree remove", "docker rm"):
        assert forbidden not in text, forbidden
    docker_calls = re.findall(r"docker [a-z]+ [a-z]+", text)
    assert docker_calls == ["docker system df"]


def test_service_runs_the_script_and_loads_the_existing_ntfy_file() -> None:
    text = _SERVICE.read_text()
    assert "Type=oneshot" in text
    assert "EnvironmentFile=-/etc/seshat-backup/ntfy.env" in text
    assert "ExecStart=/opt/seshat/scripts/disk-space-check.sh" in text
    assert "StateDirectory=seshat-disk-check" in text


def test_timer_is_hourly_and_persistent() -> None:
    text = _TIMER.read_text()
    assert re.search(r"^OnCalendar=\*-\*-\* \*:\d\d:00$", text, re.M)
    assert "Persistent=true" in text
    assert "Unit=seshat-disk-check.service" in text
    assert "WantedBy=timers.target" in text
