# ruff: noqa: D103
"""FRE-1857 (review): the harness heartbeat, the true signal of which harness is active.

The Grafana rule "no Hindsight lines" must page only while the harness is `hermes`. The state file is on the host, and
Grafana cannot read it. So a host timer writes one log line with the state every 5 minutes into a file that
`filebeat-hermes` already ships (`logs/heartbeat/heartbeat.log` of the Hermes data volume). The line is the proof of
two facts: the state, and (by its absence) that the shipper or the timer is down.

These tests run the real script with a docker shim and the real installer under a throwaway root. The line goes
through the real Filebeat pipeline in tests/scripts/test_hindsight_alerting.py.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_DIR = _ROOT / "docker" / "hermes" / "heartbeat"
_SCRIPT = _DIR / "harness-heartbeat"
_INSTALLER = _DIR / "install-harness-heartbeat.sh"
_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO harness\.heartbeat: state=(hermes|seshat|unknown) every=5m$"
)

_DOCKER_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/docker.log"
[ "$1" = compose ] && { echo "the heartbeat must not call docker compose" >&2; exit 99; }
if [ "$1" = volume ] && [ "$2" = inspect ]; then
  [ "${STUB_VOLUME:-up}" = up ] || { echo "Error: No such volume" >&2; exit 1; }
  echo "$STUB_MOUNTPOINT"
  exit 0
fi
exit 0
"""


@pytest.fixture
def rig(tmp_path: Path) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(_DOCKER_SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "harness_state"
    state.write_text("hermes\n")
    mount = tmp_path / "volume" / "_data"
    (mount / "logs").mkdir(parents=True)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SHIM_LOG_DIR": str(tmp_path),
        "STUB_MOUNTPOINT": str(mount),
        "HARNESS_HEARTBEAT_STATE_FILE": str(state),
    }
    return {"tmp": tmp_path, "env": env, "state": state, "mount": mount}


def _run(rig: dict[str, object], **extra: str) -> subprocess.CompletedProcess[str]:
    env = {**rig["env"], **extra}  # type: ignore[dict-item]
    return subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def _log(rig: dict[str, object]) -> Path:
    return Path(str(rig["mount"])) / "logs" / "heartbeat" / "heartbeat.log"


@pytest.mark.parametrize("state", ["hermes", "seshat"])
def test_the_line_carries_the_state_in_the_shape_of_the_hermes_log(
    rig: dict[str, object], state: str
) -> None:
    Path(str(rig["state"])).write_text(f"{state}\n")
    done = _run(rig)
    assert done.returncode == 0, done.stderr
    lines = _log(rig).read_text().splitlines()
    assert len(lines) == 1
    match = _LINE.match(lines[0])
    assert match and match.group(1) == state
    assert len(lines[0]) >= 64, (
        "filebeat fingerprints the first 64 bytes: the first line must reach them"
    )


@pytest.mark.parametrize("content", [None, "", "garbage", "hermes seshat", "HERMES"])
def test_a_missing_or_unknown_state_is_written_as_unknown_and_never_as_hermes(
    rig: dict[str, object], content: str | None
) -> None:
    """`unknown` pages nobody. A guess of `hermes` would page, and a guess of `seshat` would hide a real fault."""
    state = Path(str(rig["state"]))
    if content is None:
        state.unlink()
    else:
        state.write_text(content)
    assert _run(rig).returncode == 0
    (line,) = _log(rig).read_text().splitlines()
    assert "state=unknown" in line and _LINE.match(line)


def test_the_time_is_utc_and_the_runs_append(rig: dict[str, object]) -> None:
    assert _run(rig).returncode == 0 and _run(rig).returncode == 0
    lines = _log(rig).read_text().splitlines()
    assert len(lines) == 2
    stamp = datetime.strptime(lines[1][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - stamp).total_seconds()) < 30, (
        "the line is stamped with UTC (filebeat-hermes reads the stamp as UTC)"
    )


def test_the_folder_and_file_are_readable_by_the_shipper_and_owned_by_the_writer(
    rig: dict[str, object],
) -> None:
    assert _run(rig).returncode == 0
    folder = _log(rig).parent
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert stat.S_IMODE(_log(rig).stat().st_mode) == 0o644, (
        "the shipper reads it with no group and no capability"
    )


def test_the_folder_is_found_through_the_docker_volume_and_never_through_compose(
    rig: dict[str, object],
) -> None:
    assert _run(rig).returncode == 0
    calls = (Path(str(rig["tmp"])) / "docker.log").read_text().splitlines()
    assert calls == ["volume inspect --format {{.Mountpoint}} hermes_hermes_data"]


def test_the_volume_name_can_be_set(rig: dict[str, object]) -> None:
    assert _run(rig, HARNESS_HEARTBEAT_VOLUME="other_data").returncode == 0
    calls = (Path(str(rig["tmp"])) / "docker.log").read_text()
    assert "other_data" in calls


def test_a_missing_volume_fails_and_writes_nothing(rig: dict[str, object]) -> None:
    done = _run(rig, STUB_VOLUME="down")
    assert done.returncode != 0 and "volume" in done.stderr
    assert not _log(rig).exists()


def test_a_big_file_is_rotated_to_dot_1_and_keeps_one_old_file(rig: dict[str, object]) -> None:
    assert _run(rig).returncode == 0
    log = _log(rig)
    log.write_text("x" * (70 * 1024) + "\n")
    assert _run(rig).returncode == 0
    assert (log.parent / "heartbeat.log.1").read_text().startswith("xxx")
    (line,) = log.read_text().splitlines()
    assert _LINE.match(line)
    log.write_text("y" * (70 * 1024) + "\n")
    assert _run(rig).returncode == 0
    assert (log.parent / "heartbeat.log.1").read_text().startswith("yyy"), "one old file, replaced"
    assert not (log.parent / "heartbeat.log.2").exists()


def test_the_folder_override_needs_no_docker(rig: dict[str, object]) -> None:
    target = Path(str(rig["tmp"])) / "elsewhere"
    assert _run(rig, HARNESS_HEARTBEAT_DIR=str(target)).returncode == 0
    assert _LINE.match((target / "heartbeat.log").read_text().strip())
    assert not (Path(str(rig["tmp"])) / "docker.log").exists()


# ---- the units and the installer ------------------------------------------------------------------------


def test_the_timer_runs_every_5_minutes_and_after_boot() -> None:
    timer = (_DIR / "harness-heartbeat.timer").read_text()
    assert re.search(r"^OnCalendar=\*:0/5$", timer, re.M)
    assert re.search(r"^OnBootSec=1min$", timer, re.M)
    assert "WantedBy=timers.target" in timer


def test_the_service_is_a_root_oneshot_with_a_narrow_write_path_and_no_secret() -> None:
    svc = (_DIR / "harness-heartbeat.service").read_text()
    assert re.search(r"^Type=oneshot$", svc, re.M)
    assert re.search(r"^ExecStart=/usr/local/libexec/harness-heartbeat$", svc, re.M)
    assert "EnvironmentFile" not in re.sub(r"(?m)^#.*$", "", svc), "it needs no secret"
    assert re.search(
        r"^ReadWritePaths=-/var/lib/docker/volumes/hermes_hermes_data/_data/logs$", svc, re.M
    )
    assert re.search(r"^ProtectSystem=strict$", svc, re.M)
    assert not re.search(r"^OnFailure=", svc, re.M), (
        "a failed heartbeat is the signal itself: the rule reads its absence"
    )


def _install(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_INSTALLER), "--root", str(root), "--no-systemctl", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_installer_dry_run_changes_nothing(tmp_path: Path) -> None:
    done = _install(tmp_path / "r", "--dry-run")
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "r").exists()
    assert "harness-heartbeat.timer" in done.stdout


def test_the_installer_puts_the_files_in_place_and_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "r"
    for _ in range(2):
        assert _install(root).returncode == 0
    exe = root / "usr/local/libexec/harness-heartbeat"
    assert exe.stat().st_mode & stat.S_IXUSR
    assert exe.read_text() == _SCRIPT.read_text()
    for unit in ("harness-heartbeat.service", "harness-heartbeat.timer"):
        assert (root / "etc/systemd/system" / unit).read_text() == (_DIR / unit).read_text()


def test_the_timer_is_enabled_only_when_asked(tmp_path: Path) -> None:
    plain = subprocess.run(  # noqa: S603
        ["bash", str(_INSTALLER), "--root", str(tmp_path / "r"), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert plain.returncode == 0 and "+ systemctl enable" not in plain.stdout
    asked = subprocess.run(  # noqa: S603
        ["bash", str(_INSTALLER), "--root", str(tmp_path / "r"), "--dry-run", "--enable-timer"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "+ systemctl enable --now harness-heartbeat.timer" in asked.stdout


def test_the_scripts_are_valid_bash() -> None:
    bash = shutil.which("bash")
    assert bash
    for path in (_SCRIPT, _INSTALLER):
        assert subprocess.run([bash, "-n", str(path)], check=False).returncode == 0
