# ruff: noqa: D103
"""FRE-1854: the compose service `filebeat-hermes`, its image, its Makefile targets.

Two layers. The plain YAML layer needs no Docker and always runs. The render layer runs
`docker compose config` and `up --dry-run` on the real file, so that the test sees what
`docker compose` reads at run time. It needs the Docker CLI and skips without it.

The compose profile is the point of the design: the Hermes volume belongs to the compose project
`hermes` and may not exist yet. A service with no profile would make every `up -d` of this file
fail while the volume is missing (design M12).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_COMPOSE = _ROOT / "docker-compose.cloud.yml"
_HERMES_COMPOSE = _ROOT / "docker" / "hermes" / "docker-compose.yml"
_OVERRIDE = "tests/scripts/fixtures/gateway_render_override.yml"
_SERVICE = "filebeat-hermes"
_PROFILE = "hermes-telemetry"
# The host folder of the harness heartbeat (FRE-1857): root-owned, outside every Hermes mount.
_HEARTBEAT_DIR = "/var/log/harness-heartbeat"

_RENDER_ENV = {
    **{k: v for k, v in os.environ.items() if k not in {"COMPOSE_PROFILES", "HERMES_DATA_VOLUME"}},
    "POSTGRES_PASSWORD": "test",
    "SESHAT_APP_PASSWORD": "test",
    "NEO4J_PASSWORD": "test",
    "GRAFANA_ADMIN_PASSWORD": "test",
    "GRAFANA_RO_PASSWORD": "test",
    "CF_ACCESS_TEAM_DOMAIN": "team.example.test",
    "GRAFANA_CF_ACCESS_AUD": "0" * 64,
}
_needs_docker = pytest.mark.skipif(
    shutil.which("docker") is None, reason="requires the docker compose CLI"
)


def _service() -> dict[str, Any]:
    service: dict[str, Any] = yaml.safe_load(_COMPOSE.read_text())["services"][_SERVICE]
    return service


def _compose(*args: str, profile: bool = False, extra: dict[str, str] | None = None) -> str:
    """Run `docker compose` on the cloud file with the render override. Returns stdout."""
    command = ["docker", "compose", "-f", "docker-compose.cloud.yml", "-f", _OVERRIDE]
    if profile:
        command += ["--profile", _PROFILE]
    result = subprocess.run(
        [*command, *args],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env={**_RENDER_ENV, **(extra or {})},
        check=False,
    )
    assert result.returncode == 0, result.stderr[-800:]
    return result.stdout


# ── plain YAML: always runs ─────────────────────────────────────────────────────────────────────


def test_the_service_is_behind_its_profile() -> None:
    assert _service()["profiles"] == [_PROFILE]


def test_the_one_mount_is_the_logs_subpath_read_only() -> None:
    volumes = _service()["volumes"]
    hermes = [v for v in volumes if isinstance(v, dict) and v.get("source") == "hermes_data"]
    assert hermes == [
        {
            "type": "volume",
            "source": "hermes_data",
            "target": "/var/log/hermes",
            "read_only": True,
            "volume": {"subpath": "logs"},
        }
    ]
    # No other Hermes path: not the volume root, not sessions/. The ONLY host bind is the heartbeat folder (FRE-1857).
    binds = [v for v in volumes if isinstance(v, dict) and v.get("type") == "bind"]
    assert [b["source"] for b in binds] == [_HEARTBEAT_DIR]


def test_the_heartbeat_folder_is_its_own_read_only_mount_outside_the_hermes_logs_mount() -> None:
    """FRE-1857 round 3: the heartbeat must not sit where the Hermes process can write.

    `logs/` of the data volume is owned by the Hermes uid, so a file there could be a symlink (a root write through
    it) or a forged `state=seshat` line. The folder is root-owned on the host and mounted read-only.
    """
    binds = [
        v
        for v in _service()["volumes"]
        if isinstance(v, dict) and v.get("source") == _HEARTBEAT_DIR
    ]
    assert len(binds) == 1
    (mount,) = binds
    assert mount["type"] == "bind" and mount["read_only"] is True
    assert mount["target"] == _HEARTBEAT_DIR, "its own path, not under /var/log/hermes"
    assert not mount["target"].startswith("/var/log/hermes")


def test_it_has_no_docker_socket_and_no_host_bind_but_the_heartbeat_folder() -> None:
    text = yaml.dump(_service())
    assert "docker.sock" not in text
    assert "/var/lib/docker" not in text
    assert text.count("type: bind") == 1


def test_it_joins_cloud_sim_only() -> None:
    assert _service()["networks"] == ["cloud-sim"]
    hermes = yaml.safe_load(_HERMES_COMPOSE.read_text())["services"]["hermes"]
    assert "cloud-sim" not in (hermes.get("networks") or [])


def test_it_builds_the_hermes_target_and_the_caddy_sidecar_its_own() -> None:
    services = yaml.safe_load(_COMPOSE.read_text())["services"]
    assert services[_SERVICE]["build"]["target"] == "hermes"
    assert services["filebeat"]["build"]["target"] == "caddy"
    assert services[_SERVICE]["build"]["dockerfile"] == "Dockerfile.filebeat"


def test_the_password_is_optional_so_no_compose_command_needs_it() -> None:
    text = _COMPOSE.read_text()
    assert "${ES_FILEBEAT_HERMES_PASSWORD:?" not in text
    assert "${HERMES_DATA_VOLUME:?" not in text
    assert "${HERMES_FILEBEAT_CONFIG_SHA:?" not in text
    assert _service()["environment"] == {
        "ES_FILEBEAT_HERMES_PASSWORD": "${ES_FILEBEAT_HERMES_PASSWORD:-}"
    }


def test_it_is_hardened_like_the_other_sidecars_or_better() -> None:
    service = _service()
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["restart"] == "unless-stopped"


def test_it_reads_the_0660_logs_through_a_group_and_has_no_capability_added() -> None:
    """The logs are 0660 owned by 10001:10000. The shipper is root without DAC_OVERRIDE: it needs the group."""
    service = _service()

    assert service["group_add"] == ["10000"]
    assert "cap_add" not in service
    assert service["cap_drop"] == ["ALL"]
    assert "user" not in service, (
        "the shipper stays root: a different uid would not own its registry"
    )


def test_the_group_of_the_shipper_equals_the_pinned_gid_of_check_bump() -> None:
    """`group_add` and `SHIPPER_LOG_GID` of check-bump.py (check 14, run in the Hermes image) are one number."""
    bump = (_ROOT / "docker" / "hermes" / "check-bump.py").read_text()
    pinned = re.search(r"^SHIPPER_LOG_GID = (\d+)$", bump, re.MULTILINE)
    assert pinned is not None

    assert [pinned.group(1)] == _service()["group_add"]


def test_hermes_does_not_set_a_group_id_that_would_move_the_log_group() -> None:
    """The log files take the `hermes` group of the image.

    The boot hook of the image keeps that group while `HERMES_GID` and its alias `PGID` are unset.
    check-bump.py check 14 pins the gid of the image. This test pins that the compose file does not move it.
    """
    hermes = yaml.safe_load(_HERMES_COMPOSE.read_text())["services"]["hermes"]
    environment = hermes.get("environment") or {}
    names = environment if isinstance(environment, dict) else [e.split("=")[0] for e in environment]

    assert {"HERMES_GID", "PGID"}.isdisjoint(names)


def test_nothing_enables_the_profile_for_every_command() -> None:
    """COMPOSE_PROFILES in a compose file env or .env.example would start it with every `up` (M23)."""
    for path in (_COMPOSE, _ROOT / ".env.example", _ROOT / "Makefile"):
        assert "COMPOSE_PROFILES" not in re.sub(r"(?m)^\s*#.*$", "", path.read_text()), path.name


def test_env_example_names_the_password_and_the_volume_override_and_no_profile() -> None:
    text = (_ROOT / ".env.example").read_text()
    assert re.search(r"(?m)^# ES_FILEBEAT_HERMES_PASSWORD=", text)
    assert re.search(r"(?m)^# HERMES_DATA_VOLUME=hermes_hermes_data", text)
    assert not re.search(r"(?m)^\s*COMPOSE_PROFILES\s*=", text)


def test_the_default_volume_name_is_the_hermes_project_name_plus_the_key() -> None:
    """`docker compose -p hermes` names the volume `hermes_` + the key of the Hermes file."""
    hermes = yaml.safe_load(_HERMES_COMPOSE.read_text())
    assert "hermes_data" in hermes["volumes"]
    assert hermes["volumes"]["hermes_data"] in ({}, None)  # no `name:` override
    declared = yaml.safe_load(_COMPOSE.read_text())["volumes"]["hermes_data"]
    assert declared == {"external": True, "name": "${HERMES_DATA_VOLUME:-hermes_hermes_data}"}
    harness = (_ROOT / "infrastructure" / "scripts" / "harness.sh").read_text()
    assert "compose -p hermes" in harness  # the project name that the default relies on


def test_the_hermes_compose_file_creates_the_logs_folder_for_the_subpath() -> None:
    """A subpath must exist before the mount. hermes-config makes it (or Hermes does at its start)."""
    text = _HERMES_COMPOSE.read_text()
    assert "/opt/data/logs" in text


def test_the_dockerfile_has_one_base_and_the_caddy_stage_last() -> None:
    lines = (_ROOT / "Dockerfile.filebeat").read_text().splitlines()
    froms = [line for line in lines if line.startswith("FROM ")]
    assert len(froms) == 3
    assert (
        sum("@sha256:" in line for line in froms) == 1
    )  # one pinned FROM: a bump touches one line
    assert froms[0].endswith(" AS base")
    assert froms[1] == "FROM base AS hermes"
    assert froms[2] == "FROM base AS caddy"  # the default (last) stage stays the Caddy sidecar


def test_the_caddy_stage_is_unchanged_in_content() -> None:
    text = (_ROOT / "Dockerfile.filebeat").read_text()
    caddy = text.split("FROM base AS caddy", 1)[1]
    assert "COPY config/filebeat/filebeat.yml /usr/share/filebeat/filebeat.yml" in caddy
    assert "hermes" not in caddy


def test_the_hermes_stage_bakes_both_files_and_the_hash_label() -> None:
    text = (_ROOT / "Dockerfile.filebeat").read_text()
    stage = text.split("FROM base AS hermes", 1)[1].split("FROM base AS caddy", 1)[0]
    assert "COPY config/filebeat/filebeat-hermes.yml /usr/share/filebeat/filebeat.yml" in stage
    assert "COPY config/filebeat/hermes-redact.js /usr/share/filebeat/hermes-redact.js" in stage
    assert "LABEL seshat.config-sha256=$HERMES_FILEBEAT_CONFIG_SHA" in stage


def test_the_inventory_still_pins_the_one_filebeat_reference_in_the_dockerfile() -> None:
    inventory = yaml.safe_load((_ROOT / "config" / "third_party_inventory.yaml").read_text())
    entry = next(e for e in inventory["components"] if e["id"] == "filebeat")
    assert entry["pinned_in"] == ["Dockerfile.filebeat"]
    assert entry["reference"] in (_ROOT / "Dockerfile.filebeat").read_text()


def test_the_makefile_hashes_exactly_the_baked_files_and_the_dockerfile() -> None:
    """The hash covers the two baked files and `Dockerfile.filebeat` (a new base digest changes the image)."""
    makefile = (_ROOT / "Makefile").read_text()
    match = re.search(r"^FILEBEAT_HERMES_FILES := (.*)$", makefile, re.MULTILINE)
    assert match is not None
    files = match.group(1).split()
    assert files == [
        "config/filebeat/filebeat-hermes.yml",
        "config/filebeat/hermes-redact.js",
        "Dockerfile.filebeat",
    ]
    dockerfile = (_ROOT / "Dockerfile.filebeat").read_text()
    for name in files[:2]:
        assert f"COPY {name} " in dockerfile
    assert (_ROOT / files[2]).is_file()
    phony = next(line for line in makefile.splitlines() if line.startswith(".PHONY:"))
    assert "rebuild-filebeat-hermes" in phony and "check-filebeat-hermes" in phony


def test_check_filebeat_hermes_fails_on_a_missing_container(tmp_path: Path) -> None:
    """With no such container the check exits 1 and names the fix. A fake docker prints nothing."""
    fake = tmp_path / "docker"
    fake.write_text("#!/usr/bin/env bash\nexit 1\n")
    fake.chmod(0o755)
    result = subprocess.run(
        ["make", "check-filebeat-hermes"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode != 0
    assert "make rebuild-filebeat-hermes" in result.stderr


def test_check_filebeat_hermes_passes_only_on_a_matching_label(tmp_path: Path) -> None:
    listed = re.search(
        r"^FILEBEAT_HERMES_FILES := (.*)$", (_ROOT / "Makefile").read_text(), re.MULTILINE
    )
    assert listed is not None
    sha = subprocess.run(
        f"cat {listed.group(1)} | sha256sum | cut -d' ' -f1",
        shell=True,
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    fake = tmp_path / "docker"
    fake.write_text(
        '#!/usr/bin/env bash\ncase "$*" in\n  *Labels*) echo "$FAKE_LABEL" ;;\n'
        "  *Status*) echo running ;;\nesac\n"
    )
    fake.chmod(0o755)

    def run(label: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "check-filebeat-hermes"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_LABEL": label},
            check=False,
        )

    assert run(sha).returncode == 0
    assert run("unset").returncode != 0
    assert run("0" * 64).returncode != 0


# ── rendered: needs the Docker CLI ──────────────────────────────────────────────────────────────


@_needs_docker
def test_config_renders_without_the_volume_and_without_the_profile() -> None:
    """The external volume does not exist on a CI runner. `config` must still work (M12).

    The test names a volume that exists on no host, so that it also proves the case on the VPS, where
    the real Hermes volume exists.
    """
    missing = {"HERMES_DATA_VOLUME": "fre1854_no_such_volume"}
    rendered = yaml.safe_load(_compose("config", extra=missing))
    assert _SERVICE not in rendered["services"]
    # Nothing mounts the external volume, so Compose does not list it: no lookup, no failure.
    assert "hermes_data" not in rendered.get("volumes", {})


@_needs_docker
def test_config_with_the_profile_works_when_the_volume_is_missing() -> None:
    """`config` does not look the external volume up, with or without the profile (M12)."""
    missing = {"HERMES_DATA_VOLUME": "fre1854_no_such_volume"}
    rendered = yaml.safe_load(_compose("config", profile=True, extra=missing))
    assert _SERVICE in rendered["services"]


@_needs_docker
def test_config_with_the_profile_renders_the_service_and_the_default_volume_name() -> None:
    rendered = yaml.safe_load(_compose("config", profile=True))
    service = rendered["services"][_SERVICE]
    mount = next(v for v in service["volumes"] if v.get("source") == "hermes_data")
    assert mount["volume"]["subpath"] == "logs"
    assert mount["read_only"] is True
    heartbeat = next(v for v in service["volumes"] if v.get("target") == _HEARTBEAT_DIR)
    assert heartbeat["type"] == "bind" and heartbeat["read_only"] is True
    assert rendered["volumes"]["hermes_data"]["name"] == "hermes_hermes_data"
    assert rendered["volumes"]["hermes_data"]["external"] is True


@_needs_docker
def test_the_volume_name_can_be_overridden_by_variable() -> None:
    rendered = yaml.safe_load(
        _compose("config", profile=True, extra={"HERMES_DATA_VOLUME": "other_data"})
    )
    assert rendered["volumes"]["hermes_data"]["name"] == "other_data"


@_needs_docker
def test_the_other_services_do_not_mount_the_hermes_volume() -> None:
    rendered = yaml.safe_load(_compose("config", profile=True))
    for name, service in rendered["services"].items():
        if name == _SERVICE:
            continue
        sources = [v.get("source") for v in service.get("volumes", []) if isinstance(v, dict)]
        assert "hermes_data" not in sources, name
