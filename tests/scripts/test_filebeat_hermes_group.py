"""The Hermes shipper reads the 0660 logs only through its group (FRE-1854, follow-up).

Hermes writes `agent.log` mode 0660 owned by 10001:10000. The shipper runs as root with every capability dropped, so
root has no DAC_OVERRIDE: it needs `group_add`. The files here are made by a container as 10001:10000, like in
production (an earlier proof used a file that the test user owned, and it missed this). The run uses the flags of the
compose service and the pinned Filebeat image. It uses a scratch Docker volume and no network. In CI it must run.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from tests.scripts.filebeat_hermes_harness import require_filebeat

_COMPOSE = repo_root() / "docker-compose.cloud.yml"
_SEED = """set -eu
mkdir -p /d/logs/usage
for i in 1 2 3; do
  echo "2026-12-15 10:00:0$i,100 INFO [20261215_100000_abcd1234] gateway.run: group-proof-line-$i with padding" >>/d/logs/agent.log
done
echo "mode-0600-content" >/d/logs/gateway-shutdown-diag.log
echo '{"ts_ms":1797242400123}' >/d/logs/usage/usage.jsonl
chown -R 10001:10000 /d/logs
chmod 0755 /d/logs /d/logs/usage
chmod 0660 /d/logs/agent.log
chmod 0600 /d/logs/gateway-shutdown-diag.log
chmod 0644 /d/logs/usage/usage.jsonl
"""
_CONFIG = """filebeat.inputs:
  - type: filestream
    id: group-proof
    paths: [/var/log/hermes/agent.log]
    file_identity.fingerprint: ~
    prospector.scanner.fingerprint: {enabled: true, offset: 0, length: 64}
output.console: {pretty: false}
"""


def _shipper_flags() -> list[str]:
    """The security flags of `filebeat-hermes` in the compose file, as `docker run` flags (group_add excluded)."""
    service = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]["filebeat-hermes"]
    assert service["cap_drop"] == ["ALL"] and service["read_only"] is True
    assert service["security_opt"] == ["no-new-privileges:true"]
    return [
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
    ]


def _group_flags() -> list[str]:
    service = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]["filebeat-hermes"]
    return [flag for gid in service.get("group_add", []) for flag in ("--group-add", str(gid))]


@pytest.fixture(scope="module")
def volume(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str]]:
    """A scratch volume with the three files of production modes. Yields (image, volume name)."""
    image = require_filebeat()
    name = f"fre1854-group-{uuid.uuid4().hex[:8]}"
    seed = tmp_path_factory.mktemp("seed") / "seed.sh"
    seed.write_text(_SEED, encoding="utf-8")
    seed.chmod(0o755)
    subprocess.run(["docker", "volume", "create", name], capture_output=True, check=True)
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "--user", "root", "-v", f"{name}:/d",
             "-v", f"{seed}:/seed.sh:ro", "--entrypoint", "sh", image, "/seed.sh"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr[-300:]
        yield image, name
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", name], capture_output=True, check=False)


def _mount(name: str) -> list[str]:
    return ["--mount", f"type=volume,src={name},dst=/var/log/hermes,volume-subpath=logs,readonly"]


def _readable(image: str, name: str, group: list[str]) -> dict[str, bool]:
    """Whether the shipper user (root, no capability) can read each file."""
    script = (
        "for f in agent.log gateway-shutdown-diag.log usage/usage.jsonl; do "
        'if head -c 1 "/var/log/hermes/$f" >/dev/null 2>&1; then echo "$f yes"; else echo "$f no"; fi; done'
    )
    argv = ["docker", "run", "--rm", "--network", "none", "--user", "root", *_shipper_flags(), *group,
            *_mount(name), "--entrypoint", "sh", image, "-c", script]  # fmt: skip
    out = subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    return {line.split()[0]: line.split()[1] == "yes" for line in out.splitlines()}


def _ship(image: str, name: str, group: list[str], tmp: Path, seconds: float) -> tuple[str, str]:
    """Run real Filebeat for a while on the volume. Returns (stdout, stderr)."""
    conf = tmp / f"{uuid.uuid4().hex[:6]}.yml"
    conf.write_text(_CONFIG, encoding="utf-8")
    conf.chmod(0o644)
    run = f"fre1854-ship-{uuid.uuid4().hex[:8]}"
    argv = ["docker", "run", "--rm", "--name", run, "--network", "none", "--user", "root", "--tmpfs",
            "/usr/share/filebeat/data", *_shipper_flags(), *group, *_mount(name),
            "-v", f"{conf}:/usr/share/filebeat/g.yml:ro", "--entrypoint", "filebeat", image,
            "-e", "--strict.perms=false", "-c", "/usr/share/filebeat/g.yml"]  # fmt: skip
    out_path, err_path = tmp / f"{run}.out", tmp / f"{run}.err"
    with out_path.open("w") as out_f, err_path.open("w") as err_f:
        proc = subprocess.Popen(argv, stdout=out_f, stderr=err_f)  # noqa: S603 - fixed argv
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and "group-proof-line-3" not in out_path.read_text():
            time.sleep(0.5)
        subprocess.run(["docker", "kill", run], capture_output=True, check=False)
        proc.wait(timeout=30)
    return out_path.read_text(), err_path.read_text()


def test_without_the_group_root_without_capabilities_cannot_read_the_0660_log(
    volume: tuple[str, str],
) -> None:
    """No group: the 0660 log is closed to root without capabilities, the 0644 usage file is open."""
    image, name = volume

    seen = _readable(image, name, [])

    assert seen == {
        "agent.log": False,
        "gateway-shutdown-diag.log": False,
        "usage/usage.jsonl": True,
    }


def test_with_the_compose_group_the_log_is_readable_and_a_0600_file_stays_closed(
    volume: tuple[str, str],
) -> None:
    """The group of the compose file opens the 0660 log and nothing else: the 0600 file stays closed."""
    image, name = volume

    seen = _readable(image, name, _group_flags())

    assert seen == {
        "agent.log": True,
        "gateway-shutdown-diag.log": False,
        "usage/usage.jsonl": True,
    }


def test_filebeat_warns_and_ships_nothing_without_the_group(
    volume: tuple[str, str], tmp_path: Path
) -> None:
    """The production failure: the scanner warning on every scan and no event."""
    image, name = volume

    out, err = _ship(image, name, [], tmp_path, seconds=15)

    assert "cannot create a file descriptor for an ingest target" in err
    assert "group-proof-line" not in out


def test_filebeat_ships_the_log_with_the_compose_group(
    volume: tuple[str, str], tmp_path: Path
) -> None:
    """The fix: with the group of the compose file the three lines reach the output."""
    image, name = volume

    out, err = _ship(image, name, _group_flags(), tmp_path, seconds=60)

    assert all(f"group-proof-line-{n}" in out for n in (1, 2, 3)), err[-400:]
    assert "cannot create a file descriptor" not in err
