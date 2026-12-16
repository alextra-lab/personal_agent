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
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_DIR = _ROOT / "docker" / "hermes" / "heartbeat"
_SCRIPT = _DIR / "harness-heartbeat"
_INSTALLER = _DIR / "install-harness-heartbeat.sh"
_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO harness\.heartbeat: state=(hermes|seshat|unknown) every=5m$"
)

# The heartbeat folder is a root-owned host folder, outside every Hermes mount (round 3 of FRE-1857). The script must
# not call Docker at all: a shim that records each call and fails proves it.
_DOCKER_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/docker.log"
echo "the heartbeat must not call docker" >&2
exit 99
"""
_HOST_DIR = "/var/log/harness-heartbeat"


@pytest.fixture
def rig(tmp_path: Path) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(_DOCKER_SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "harness_state"
    state.write_text("hermes\n")
    folder = tmp_path / "harness-heartbeat"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SHIM_LOG_DIR": str(tmp_path),
        "HARNESS_HEARTBEAT_STATE_FILE": str(state),
        "HARNESS_HEARTBEAT_DIR": str(folder),
    }
    return {"tmp": tmp_path, "env": env, "state": state, "folder": folder}


def _run(rig: dict[str, object], **extra: str) -> subprocess.CompletedProcess[str]:
    env = {**rig["env"], **extra}  # type: ignore[dict-item]
    return subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def _log(rig: dict[str, object]) -> Path:
    return Path(str(rig["folder"])) / "heartbeat.log"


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


def test_the_state_both_is_written_as_hermes_so_the_hindsight_rules_stay_active(
    rig: dict[str, object],
) -> None:
    """FRE-1868: Hermes runs in `both`. `unknown` would silence every rule that needs `state=hermes`."""
    Path(str(rig["state"])).write_text("both\n")
    done = _run(rig)
    assert done.returncode == 0, done.stderr
    (line,) = _log(rig).read_text().splitlines()
    match = _LINE.match(line)
    assert match and match.group(1) == "hermes"
    assert "both" not in line and "unknown" not in line


@pytest.mark.parametrize("content", [None, "", "garbage", "hermes seshat", "HERMES", "BOTH"])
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


def test_the_script_never_calls_docker_and_writes_to_a_root_owned_host_folder(
    rig: dict[str, object],
) -> None:
    """Round 3: no volume of the Hermes stack, so no `docker volume inspect`, no `docker compose`, no call at all."""
    assert _run(rig).returncode == 0
    assert not (Path(str(rig["tmp"])) / "docker.log").exists()
    code = re.sub(r"(?m)^\s*#.*$", "", _SCRIPT.read_text())
    assert "docker" not in code and "hermes_data" not in code
    assert f"DIR=${{HARNESS_HEARTBEAT_DIR:-{_HOST_DIR}}}" in code


def test_the_default_folder_is_outside_the_hermes_volume() -> None:
    code = _SCRIPT.read_text()
    assert "/var/lib/docker/volumes" not in code and "/var/log/hermes" not in code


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
    assert re.findall(r"^ReadWritePaths=(.*)$", svc, re.M) == [_HOST_DIR], (
        "only the root-owned folder; nothing of the Hermes volume"
    )
    assert re.search(r"^ProtectSystem=strict$", svc, re.M)
    assert re.search(r"^PrivateDevices=yes$", svc, re.M), (
        "ProtectSystem=strict leaves /dev writable"
    )
    assert "/var/lib/docker" not in re.sub(r"(?m)^#.*$", "", svc)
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


def test_the_installer_makes_the_root_owned_folder_before_anything_starts(tmp_path: Path) -> None:
    root = tmp_path / "r"
    assert _install(root).returncode == 0
    folder = root / _HOST_DIR.lstrip("/")
    assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o755
    dry = _install(tmp_path / "d", "--dry-run")
    assert f"+ install -d -m 755 {tmp_path / 'd' / _HOST_DIR.lstrip('/')}" in dry.stdout


@pytest.mark.parametrize(
    "unit",
    [
        _DIR / "harness-heartbeat.service",
        _ROOT / "docker/hermes/backup/hindsight-backup.service",
        _ROOT / "docker/hermes/backup/hindsight-backup-failure.service",
    ],
    ids=lambda p: p.name,
)
def test_each_root_unit_of_this_ticket_has_a_private_dev(unit: Path) -> None:
    """ProtectSystem=strict does not cover /dev: a link to a block device would get a root write."""
    assert re.search(r"^PrivateDevices=yes$", unit.read_text(), re.M)


def test_the_backup_script_needs_nothing_of_dev_but_dev_null() -> None:
    """PrivateDevices gives /dev/null, zero, full, random, urandom and tty. The job names only /dev/null.

    `docker exec` talks to the socket in /run and runs with no tty (`-t` is not used), so a private /dev costs nothing.
    """
    code = (_ROOT / "docker/hermes/backup/hindsight-backup").read_text()
    assert set(re.findall(r"/dev/[a-z0-9]+", code)) == {"/dev/null"}
    assert not re.search(r"docker exec\s+-\w*t", code)


# ---- the folder is outside every mount of the Hermes stack ----------------------------------------------


def _mounts_of(compose: Path) -> list[tuple[str, str]]:
    """(source, target) of every volume entry of every service. Named volumes have a source with no slash."""
    doc = yaml.safe_load(compose.read_text())
    pairs: list[tuple[str, str]] = []
    for service in doc["services"].values():
        for entry in service.get("volumes") or []:
            if isinstance(entry, dict):
                pairs.append((str(entry.get("source", "")), str(entry.get("target", ""))))
            else:
                src, _, rest = str(entry).partition(":")
                pairs.append((src, rest.split(":")[0]))
    return pairs


def _reaches(host_path: str, folder: str) -> bool:
    """A bind of `host_path` shows `folder` when it is `folder`, a parent of it, or inside it."""
    a, b = host_path.rstrip("/") + "/", folder.rstrip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def test_the_heartbeat_folder_is_reachable_from_no_mount_of_the_hermes_stack() -> None:
    """Round 3 of FRE-1857: the Hermes process, Hindsight and the sandbox must not reach the folder.

    Else Hermes could forge `state=seshat` lines (every Hindsight rule would go silent) or plant a symlink for the root
    timer. A bind of the folder, of a parent (`/`, `/var`, `/var/log`) or of a child is a way in. The docker volumes of
    the Hermes stack live in /var/lib/docker/volumes, which is not on the path of the folder either.
    """
    compose = _ROOT / "docker/hermes/docker-compose.yml"
    mounts = _mounts_of(compose)
    assert mounts, "the parser must see the mounts of the stack"
    assert any(src == "hermes_data" for src, _ in mounts), "a known named volume is in the list"
    assert any(src == "/opt/data/output" for src, _ in mounts), "a known host bind is in the list"
    for source, target in mounts:
        if source.startswith("/"):
            assert not _reaches(source, _HOST_DIR), (source, target)
    # The sandbox: what Hermes asks the Podman service to mount (config.yaml `terminal.docker_volumes`).
    for name in ("config.yaml", "managed-config.yaml"):
        text = (_ROOT / "docker/hermes" / name).read_text()
        for host in re.findall(r'"(/[^":]*):/[^":]*"', text):
            assert not _reaches(host, _HOST_DIR), (name, host)
    # The Podman units name no mount of it either.
    for path in (_ROOT / "docker/hermes/podman").iterdir():
        if path.is_file():
            assert "harness-heartbeat" not in path.read_text(errors="ignore"), path.name


@pytest.mark.parametrize(
    ("bind", "reaches"),
    [
        ("/var/log/harness-heartbeat", True),
        ("/var/log", True),
        ("/var", True),
        ("/", True),
        ("/var/log/harness-heartbeat/sub", True),
        ("/var/log/hermes", False),
        ("/var/log/harness-heartbeat2", False),
        ("/opt/data/output", False),
    ],
)
def test_the_reach_check_has_a_seeded_negative(bind: str, reaches: bool) -> None:
    """A guard that never fails proves nothing: the check must catch the folder, a parent and a child."""
    assert _reaches(bind, _HOST_DIR) is reaches


def test_the_only_service_that_mounts_the_folder_is_the_shipper_and_read_only() -> None:
    cloud = yaml.safe_load((_ROOT / "docker-compose.cloud.yml").read_text())
    users: dict[str, list[object]] = {}
    for name, service in cloud["services"].items():
        for entry in service.get("volumes") or []:
            src = entry.get("source", "") if isinstance(entry, dict) else str(entry).split(":")[0]
            if src.rstrip("/") == _HOST_DIR:
                users.setdefault(name, []).append(entry)
    assert list(users) == ["filebeat-hermes"]
    (entry,) = users["filebeat-hermes"]
    assert isinstance(entry, dict) and entry["read_only"] is True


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
