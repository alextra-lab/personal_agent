# ruff: noqa: D103
"""Tests for the harness switch (FRE-1852): Hermes or Seshat runs, the platform stays on.

No test touches Docker. A fake `docker` on PATH records its arguments and answers the two reads that
the script makes (the busy query and `ps`). So each test proves the command lines that the script
would run on the VPS. The live proof is the runbook in docs/guides/HARNESS_SWITCH.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_SCRIPT = _ROOT / "infrastructure" / "scripts" / "harness.sh"
_DEPLOY = _ROOT / "infrastructure" / "scripts" / "deploy.sh"
_CLOUD = _ROOT / "docker-compose.cloud.yml"
_HERMES_COMPOSE = _ROOT / "docker" / "hermes" / "docker-compose.yml"

# The ticket's table, written out. The script's own lists must equal these.
_PLATFORM = [
    "postgres",
    "elasticsearch",
    "tempo",
    "otel-collector",
    "grafana",
    "caddy",
    "filebeat",
    "cloudflared",
]
_SESHAT = [
    "seshat-gateway",
    "seshat-pwa",
    "neo4j",
    "redis",
    "seshat-dev-broker",
    "dev-agent-proxy",
    "dev-fetch-proxy",
]
_HERMES = ["hermes", "hermes-signal", "hermes-proxy", "hindsight", "hindsight-db"]
# Cloud services with a Compose profile (FRE-1854): neither platform nor harness.
_ADDONS = ["filebeat-hermes"]
_HERMES_ONE_SHOTS = {"hermes-config", "hermes-overlay-check"}

_FAKE_DOCKER = """#!/usr/bin/env bash
args="$*"
printf '%s\\n' "${args//$'\\n'/ }" >>"$FAKE_DOCKER_LOG"
printf '%s\\n' "${HERMES_FILEBEAT_CONFIG_SHA:-unset}" >>"$FAKE_DOCKER_LOG.sha"
case " $* " in
  *" network inspect "*)
    [ -z "${FAKE_NETWORK_FAIL:-}" ] || exit 1
    ;;
  *" psql "*)
    [ -z "${FAKE_PSQL_FAIL:-}" ] || exit 1
    echo "${FAKE_PSQL_OUT-0 0 0}"
    ;;
  *" ps --services --status running"*)
    case " $* " in
      *" -p hermes "*) printf '%s' "${FAKE_RUNNING_HERMES:-}" ;;
      *) printf '%s' "${FAKE_RUNNING_CLOUD:-}" ;;
    esac
    ;;
esac
"""
_FAKE_SSH = '#!/usr/bin/env bash\nshift\nexec bash -c "$1"\n'
_FAKE_GIT = '#!/usr/bin/env bash\n[ "$1" = rev-parse ] && echo main\nexit 0\n'


def _baked_files() -> list[str]:
    """The files that the Makefile hashes for the shipper (`FILEBEAT_HERMES_FILES`)."""
    makefile = (_ROOT / "Makefile").read_text()
    match = re.search(r"^FILEBEAT_HERMES_FILES := (.*)$", makefile, re.MULTILINE)
    assert match is not None
    return match.group(1).split()


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Harness:
    """One test's fake Docker, state file and environment."""

    def __init__(self, tmp_path: Path) -> None:
        """Write the fake commands and the environment under ``tmp_path``."""
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        _executable(self.bin / "docker", _FAKE_DOCKER)
        _executable(self.bin / "ssh", _FAKE_SSH)
        _executable(self.bin / "git", _FAKE_GIT)
        _executable(self.bin / "sleep", "#!/usr/bin/env bash\nexit 0\n")
        self.log = tmp_path / "docker.log"
        self.log.write_text("")
        self.state = tmp_path / "state" / "harness_state"
        # FRE-1856: `switch hermes` refuses without the Hindsight env file and its network.
        self.hindsight_env = tmp_path / "env.hindsight"
        self.hindsight_env.write_text("PLACEHOLDER_NAME=\n")
        self.env: dict[str, str] = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_DOCKER_LOG": str(self.log),
            "HARNESS_STATE_FILE": str(self.state),
            "HINDSIGHT_ENV_FILE": str(self.hindsight_env),
        }
        for name in ("HARNESS_DRY_RUN", "HARNESS_FORCE", "HINDSIGHT_MODEL_NET_NAME"):
            self.env.pop(name, None)

    def set_state(self, value: str) -> None:
        """Write the state file."""
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(f"{value}\n")

    def script(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """Run harness.sh with the fake Docker."""
        return self.run(["bash", str(_SCRIPT), *args], extra=extra)

    def run(
        self, command: Sequence[str], cwd: Path = _ROOT, extra: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run a command with the fake Docker on PATH."""
        return subprocess.run(
            list(command),
            cwd=cwd,
            env={**self.env, **(extra or {})},
            capture_output=True,
            text=True,
            check=False,
        )

    def network_reads(self) -> list[str]:
        """The `docker network inspect` reads of the Hindsight preflight (FRE-1856), in order."""
        return [
            line.strip()
            for line in self.log.read_text().splitlines()
            if line.startswith("network inspect ")
        ]

    def commands(self) -> list[str]:
        """The recorded Docker commands, with the repository path made short.

        The read `network inspect` of the Hindsight preflight is left out: `network_reads` has it.
        """
        text = self.log.read_text().replace(str(_ROOT), "<root>")
        lines = [ln for ln in text.splitlines() if not ln.startswith("network inspect ")]
        text = "\n".join(lines)
        return [
            re.sub(r"^compose -f \S*docker-compose\.cloud\.yml", "cloud", line)
            .replace("compose -p hermes -f <root>/docker/hermes/docker-compose.yml", "hermes")
            .strip()
            for line in text.splitlines()
        ]

    def changing_commands(self) -> list[str]:
        """Every recorded command except the two reads (the busy query and `ps`)."""
        reads = (" psql ", " ps ")
        return [c for c in self.commands() if not any(r in f" {c} " for r in reads)]


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def _services(command: str, verb: str) -> list[str]:
    """The words after `<prefix> <verb> [options]`."""
    words = command.split()
    return [w for w in words[words.index(verb) + 1 :] if not w.startswith("-")]


# ── AC-1: the lists ─────────────────────────────────────────────────────────────────────────────


def test_the_script_lists_equal_the_ticket_table() -> None:
    text = _SCRIPT.read_text()
    for name, expected in (
        ("PLATFORM", _PLATFORM),
        ("SESHAT", _SESHAT),
        ("HERMES", _HERMES),
        ("ADDONS", _ADDONS),
    ):
        match = re.search(rf"^{name}=\(([^)]*)\)", text, re.MULTILINE)
        assert match is not None, name
        assert match.group(1).split() == expected


def test_the_lists_cover_both_compose_files_exactly() -> None:
    cloud = set(yaml.safe_load(_CLOUD.read_text())["services"])
    hermes = set(yaml.safe_load(_HERMES_COMPOSE.read_text())["services"])
    assert cloud == set(_PLATFORM) | set(_SESHAT) | set(_ADDONS), (
        "a new cloud service needs a list in harness.sh"
    )
    # Every cloud service is in exactly one list.
    assert not set(_PLATFORM) & set(_SESHAT)
    assert not set(_ADDONS) & (set(_PLATFORM) | set(_SESHAT))
    assert len(_PLATFORM) + len(_SESHAT) + len(_ADDONS) == len(cloud)
    assert hermes == set(_HERMES) | _HERMES_ONE_SHOTS, "a new Hermes service needs a list"


def test_every_service_keeps_restart_unless_stopped() -> None:
    """A service that `stop` stopped stays stopped after a reboot only under this policy."""
    cloud = yaml.safe_load(_CLOUD.read_text())["services"]
    hermes = yaml.safe_load(_HERMES_COMPOSE.read_text())["services"]
    for name in _PLATFORM + _SESHAT + _ADDONS:
        assert cloud[name]["restart"] == "unless-stopped", name
    for name in _HERMES:
        assert hermes[name]["restart"] == "unless-stopped", name


def _transitive_dependencies(services: Mapping[str, Mapping[str, object]], name: str) -> set[str]:
    found: set[str] = set()
    todo = [name]
    while todo:
        depends = services[todo.pop()].get("depends_on") or {}
        for dep in depends:  # type: ignore[attr-defined]
            if dep not in found:
                found.add(dep)
                todo.append(dep)
    return found


def test_the_platform_services_that_pull_in_the_seshat_harness() -> None:
    """These are the services whose plain `up -d` starts the gateway again (master's measurement)."""
    cloud = yaml.safe_load(_CLOUD.read_text())["services"]
    hazard = {n for n in _PLATFORM if _transitive_dependencies(cloud, n) & set(_SESHAT)}
    assert hazard == {"caddy", "filebeat", "cloudflared"}


def test_caddy_health_does_not_probe_the_gateway() -> None:
    """Caddy stays healthy with the gateway stopped: its check reads Caddy's own admin API."""
    caddy = yaml.safe_load(_CLOUD.read_text())["services"]["caddy"]
    probe = " ".join(caddy["healthcheck"]["test"])
    assert "2019" in probe
    assert not re.search(r"9001|gateway|pwa|3000", probe)


def test_switch_to_hermes_stops_exactly_the_seshat_harness(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes")
    assert result.returncode == 0, result.stderr
    stop, start, build, addon = harness.changing_commands()
    assert stop.startswith("cloud stop ")
    assert sorted(_services(stop, "stop")) == sorted(_SESHAT)
    assert not set(_services(stop, "stop")) & set(_PLATFORM)
    assert start == "hermes up -d"
    # The shipper starts after Hermes (the volume exists then). It is built first with the hash of
    # its baked files (the step of `make rebuild-filebeat-hermes`), then recreated without dependencies.
    assert build == "cloud build filebeat-hermes"
    assert addon == "cloud up -d --no-deps --build filebeat-hermes"
    assert harness.state.read_text().strip() == "hermes"


def test_switch_to_hermes_builds_the_shipper_with_the_hash_of_the_baked_files(
    harness: Harness,
) -> None:
    """Review item H: the build gets the config hash, so that `check-filebeat-hermes` never reads `unset`."""
    harness.set_state("seshat")
    assert harness.script("switch", "hermes").returncode == 0
    commands = harness.commands()
    # The first call is the Hindsight preflight read (`network inspect`), which `commands()` leaves out.
    hashes = harness.log.with_name(harness.log.name + ".sha").read_text().splitlines()[1:]
    wanted = hashlib.sha256(
        b"".join((_ROOT / name).read_bytes() for name in _baked_files())
    ).hexdigest()

    shipper = [h for c, h in zip(commands, hashes, strict=True) if "filebeat-hermes" in c]
    assert len(shipper) == 2, "one build and one up"
    assert shipper == [wanted, wanted], "both calls carry the hash of the files in git"
    other = [h for c, h in zip(commands, hashes, strict=True) if "filebeat-hermes" not in c]
    assert set(other) == {"unset"}, "no other call carries a hash"


def test_switch_to_seshat_stops_exactly_the_hermes_services(harness: Harness) -> None:
    harness.set_state("hermes")
    result = harness.script("switch", "seshat")
    assert result.returncode == 0, result.stderr
    stop, start = harness.changing_commands()
    assert stop.startswith("hermes stop ")
    assert sorted(_services(stop, "stop")) == sorted(_HERMES)
    assert start.startswith("cloud up -d ")
    assert sorted(_services(start, "up")) == sorted(_SESHAT)
    assert not set(_services(start, "up")) & set(_PLATFORM)
    assert harness.state.read_text().strip() == "seshat"
    # The shipper keeps running after a switch to Seshat: nothing in the stop list names it.
    assert "filebeat-hermes" not in " ".join(harness.commands())
    assert _HERMES_ONE_SHOTS.isdisjoint(" ".join(harness.commands()).split())


@pytest.mark.parametrize("target", ["hermes", "seshat"])
def test_a_switch_never_removes_anything(harness: Harness, target: str) -> None:
    result = harness.script("switch", target)
    assert result.returncode == 0, result.stderr
    for command in harness.commands():
        words = command.split()
        assert not {"down", "rm", "kill", "prune", "network", "volume", "-v", "--volumes"} & set(
            words
        ), command
        assert not any("seshat_hermes_net" in w for w in words)


def test_a_switch_stops_the_old_harness_before_it_starts_the_new_one(harness: Harness) -> None:
    harness.script("switch", "hermes")
    verbs = [c.split()[1] for c in harness.commands()]
    assert verbs[-4:] == ["stop", "up", "build", "up"]
    assert harness.commands()[-1].endswith("filebeat-hermes")


@pytest.mark.parametrize(
    "bad", ["", "Both", "both seshat", "Hermes", "hermes seshat", "hermes;ls", "-v"]
)
def test_an_unknown_target_is_refused(harness: Harness, bad: str) -> None:
    result = harness.script("switch", bad) if bad else harness.script("switch")
    assert result.returncode != 0
    assert harness.commands() == []
    assert not harness.state.exists()


def test_dry_run_prints_the_commands_and_changes_nothing(harness: Harness) -> None:
    result = harness.script("switch", "hermes", HARNESS_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert harness.commands() == []
    assert not harness.state.exists()
    printed = [line for line in result.stdout.splitlines() if line.startswith("+ docker")]
    assert any(" stop seshat-gateway " in line for line in printed)
    assert any(line.rstrip().endswith("up -d") for line in printed)


# ── AC-3: the busy check ────────────────────────────────────────────────────────────────────────


def test_it_refuses_while_a_dev_job_is_active(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", FAKE_PSQL_OUT="1 0 0")
    assert result.returncode != 0
    assert "dev job" in result.stderr
    assert harness.changing_commands() == []
    assert harness.state.read_text().strip() == "seshat"


def test_it_refuses_while_a_chat_turn_is_open(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", FAKE_PSQL_OUT="0 2 0")
    assert result.returncode != 0
    assert "chat turn" in result.stderr
    assert harness.changing_commands() == []
    assert harness.state.read_text().strip() == "seshat"


def test_it_refuses_while_a_session_was_just_active(harness: Harness) -> None:
    """A new turn writes no event before its first phase, but its user message bumps the session."""
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", FAKE_PSQL_OUT="0 0 1")
    assert result.returncode != 0
    assert "last 60 seconds" in result.stderr
    assert harness.changing_commands() == []


@pytest.mark.parametrize("answer", ["", "garbage", "0 0", "x 0 0", "0 y 0", "0 0 z"])
def test_it_refuses_when_it_cannot_read_the_busy_state(harness: Harness, answer: str) -> None:
    assert harness.script("switch", "hermes", FAKE_PSQL_OUT=answer).returncode != 0
    assert harness.changing_commands() == []


def test_it_refuses_when_the_busy_query_fails(harness: Harness) -> None:
    result = harness.script("switch", "hermes", FAKE_PSQL_FAIL="1")
    assert result.returncode != 0
    assert harness.changing_commands() == []


def test_force_skips_the_busy_check(harness: Harness) -> None:
    result = harness.script("switch", "hermes", FAKE_PSQL_OUT="1 1 1", HARNESS_FORCE="1")
    assert result.returncode == 0, result.stderr
    assert not any(" psql " in f" {c} " for c in harness.commands())
    assert harness.changing_commands()[0].startswith("cloud stop ")


def test_the_busy_check_reads_the_one_job_slot_and_the_turn_end_events() -> None:
    """The query names every dev-job state of the one-job index, and the three turn ends."""
    script = _SCRIPT.read_text()
    index = (_ROOT / "docker" / "postgres" / "init.sql").read_text()
    active = re.search(
        r"dev_jobs_one_active ON dev_jobs \(\(true\)\)\s+WHERE state IN \(([^)]*)\)", index
    )
    assert active is not None
    for state in re.findall(r"'(\w+)'", active.group(1)):
        assert f"'{state}'" in script, state
    for event in ("DONE", "CANCELLED", "RUN_ERROR"):
        assert f"'{event}'" in script
    assert "last_active_at" in script


def test_switching_to_seshat_does_not_run_the_busy_check(harness: Harness) -> None:
    harness.script("switch", "seshat")
    assert not any(" psql " in f" {c} " for c in harness.commands())


# ── AC-2: no Seshat service starts while Hermes is active ──────────────────────────────────────


def test_a_missing_state_file_means_seshat(harness: Harness) -> None:
    assert harness.script("up").returncode == 0
    assert harness.changing_commands() == ["cloud up -d"]


def test_a_missing_state_file_with_hermes_running_stops_every_start(harness: Harness) -> None:
    """A re-clone or a `git clean` removes the file. Reading it as `seshat` would start the gateway."""
    running = {
        "FAKE_RUNNING_HERMES": "hermes\nhermes-signal\nhermes-proxy\nhindsight\nhindsight-db\n"
    }
    for args in (("up",), ("up", "caddy"), ("guard", "caddy"), ("guard",)):
        result = harness.script(*args, **running)
        assert result.returncode != 0, args
        assert "no state file" in result.stderr
    assert [c for c in harness.commands() if " up " in f" {c} "] == []
    assert not harness.state.exists()
    # `status` still reports: the default `seshat` against running Hermes services is a mismatch.
    status = harness.script("status", **running)
    assert status.returncode != 0
    assert "MISMATCH" in status.stderr
    # With a state file, the same command is allowed.
    harness.set_state("hermes")
    assert harness.script("up", "caddy", **running).returncode == 0


@pytest.mark.parametrize("value", ["true", "yes", "2", "on", " 1"])
def test_a_flag_other_than_0_or_1_stops_the_script(harness: Harness, value: str) -> None:
    for name in ("HARNESS_DRY_RUN", "HARNESS_FORCE"):
        result = harness.script("switch", "hermes", **{name: value})
        assert result.returncode != 0
        assert "must be 0 or 1" in result.stderr
    assert harness.commands() == []
    assert not harness.state.exists()


def test_force_0_does_not_skip_the_busy_check(harness: Harness) -> None:
    result = harness.script("switch", "hermes", FAKE_PSQL_OUT="1 0 0", HARNESS_FORCE="0")
    assert result.returncode != 0
    assert "dev job" in result.stderr
    assert harness.changing_commands() == []


def test_dry_run_0_runs_for_real(harness: Harness) -> None:
    result = harness.script("switch", "hermes", HARNESS_DRY_RUN="0")
    assert result.returncode == 0, result.stderr
    assert harness.changing_commands()[0].startswith("cloud stop ")
    assert harness.state.read_text().strip() == "hermes"


@pytest.mark.parametrize("content", ["", "BOTH\n", "HERMES\n", "hermes seshat\n"])
def test_a_bad_state_file_stops_every_start(harness: Harness, content: str) -> None:
    harness.state.parent.mkdir(parents=True)
    harness.state.write_text(content)
    assert harness.script("up").returncode != 0
    assert harness.script("up", "caddy").returncode != 0
    assert harness.script("guard", "seshat-gateway").returncode != 0
    assert harness.commands() == []


def test_while_seshat_is_active_up_is_the_old_command(harness: Harness) -> None:
    harness.set_state("seshat")
    harness.script("up")
    harness.script("up", "seshat-gateway")
    assert harness.commands() == ["cloud up -d", "cloud up -d seshat-gateway"]


def test_while_hermes_is_active_up_starts_the_platform_without_dependencies(
    harness: Harness,
) -> None:
    harness.set_state("hermes")
    assert harness.script("up").returncode == 0
    [command] = harness.commands()
    assert command.startswith("cloud up -d --no-deps ")
    assert _services(command, "up") == _PLATFORM


def test_up_with_no_name_never_starts_an_add_on(harness: Harness) -> None:
    for state in ("seshat", "hermes"):
        harness.set_state(state)
        assert harness.script("up").returncode == 0
    for command in harness.commands():
        assert "filebeat-hermes" not in command


def test_up_starts_an_add_on_by_name_in_either_state(harness: Harness) -> None:
    harness.set_state("seshat")
    assert harness.script("up", "filebeat-hermes").returncode == 0
    harness.set_state("hermes")
    assert harness.script("up", "filebeat-hermes").returncode == 0
    assert harness.commands() == [
        "cloud up -d filebeat-hermes",
        "cloud up -d --no-deps filebeat-hermes",
    ]


def test_while_hermes_is_active_a_caddy_recreate_has_no_dependencies(harness: Harness) -> None:
    harness.set_state("hermes")
    assert harness.script("up", "caddy").returncode == 0
    assert harness.commands() == ["cloud up -d --no-deps caddy"]


@pytest.mark.parametrize("service", _SESHAT)
def test_while_hermes_is_active_a_seshat_service_is_not_started(
    harness: Harness, service: str
) -> None:
    harness.set_state("hermes")
    result = harness.script("up", service)
    assert result.returncode == 0
    assert harness.commands() == []
    assert "not started" in result.stderr


def test_while_hermes_is_active_an_unknown_service_is_refused(harness: Harness) -> None:
    harness.set_state("hermes")
    assert harness.script("up", "caddy", "something-new").returncode != 0
    assert harness.commands() == []


def _deploy_tree(harness: Harness, tmp_path: Path) -> Path:
    """A copy of the VPS layout that deploy.sh and harness.sh need, with a state file."""
    tree = tmp_path / "vps"
    (tree / "infrastructure" / "scripts").mkdir(parents=True)
    shutil.copy(_SCRIPT, tree / "infrastructure" / "scripts" / "harness.sh")
    (tree / ".env").write_text("")
    (tree / "docker-compose.cloud.yml").write_text("services: {}\n")
    harness.env["HARNESS_STATE_FILE"] = str(tree / "telemetry" / "harness_state")
    harness.state = tree / "telemetry" / "harness_state"
    return tree


def _deploy(harness: Harness, tree: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return harness.run(
        ["bash", str(_DEPLOY), *flags],
        cwd=tree,
        extra={"VPS_SSH_HOST": "vps-test", "VPS_DEPLOY_PATH": str(tree)},
    )


def _starting_commands(harness: Harness) -> list[str]:
    return [c for c in harness.commands() if " up " in f" {c} "]


@pytest.mark.parametrize("flags", [(), ("--build",), ("--full",)], ids=["deploy", "build", "full"])
def test_a_deploy_starts_no_seshat_service_while_hermes_is_active(
    harness: Harness, tmp_path: Path, flags: tuple[str, ...]
) -> None:
    tree = _deploy_tree(harness, tmp_path)
    harness.set_state("hermes")
    result = _deploy(harness, tree, *flags)
    assert result.returncode == 0, result.stdout + result.stderr
    starts = _starting_commands(harness)
    for command in starts:
        assert "--no-deps" in command.split(), command
        assert set(_services(command, "up")) <= set(_PLATFORM), command
    if not flags or flags == ("--full",):
        assert starts == [f"cloud up -d --no-deps {' '.join(_PLATFORM)}"]
    else:  # --build: the image is built, and no service starts
        assert starts == []
        assert any(c.endswith("build seshat-gateway") for c in harness.commands())


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ((), "cloud up -d"),
        (("--build",), "cloud up -d seshat-gateway"),
        (("--full",), "cloud up -d"),
    ],
    ids=["deploy", "build", "full"],
)
def test_a_deploy_is_unchanged_while_seshat_is_active(
    harness: Harness, tmp_path: Path, flags: tuple[str, ...], expected: str
) -> None:
    tree = _deploy_tree(harness, tmp_path)
    harness.set_state("seshat")
    result = _deploy(harness, tree, *flags)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _starting_commands(harness) == [expected]


def test_a_deploy_with_a_bad_state_file_starts_nothing(harness: Harness, tmp_path: Path) -> None:
    tree = _deploy_tree(harness, tmp_path)
    harness.state.parent.mkdir(parents=True)
    harness.state.write_text("garbage\n")
    assert _deploy(harness, tree).returncode != 0
    assert _starting_commands(harness) == []


def test_deploy_sh_has_no_bare_compose_up() -> None:
    """Every start in deploy.sh goes through harness.sh."""
    for line in _DEPLOY.read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        assert not re.search(r"docker compose .*\bup\b", line), line


def _make(harness: Harness, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return harness.run(["make", "--no-print-directory", *args], extra=extra)


@pytest.mark.parametrize(
    "args",
    [
        ("rebuild", "ENV=cloud", "SERVICE=seshat-gateway"),
        ("rebuild", "ENV=cloud", "SERVICE=seshat-pwa"),
        ("rebuild", "ENV=cloud", "SERVICE=neo4j"),
        ("rebuild-pwa",),
        ("up", "ENV=cloud"),
        ("up", "ENV=cloud", "SERVICE=redis"),
        ("restart", "ENV=cloud"),
        ("restart", "ENV=cloud", "SERVICE=seshat-gateway"),
    ],
)
def test_make_refuses_to_start_a_seshat_service_while_hermes_is_active(
    harness: Harness, args: tuple[str, ...]
) -> None:
    harness.set_state("hermes")
    result = _make(harness, *args)
    assert result.returncode != 0
    assert "Hermes is active" in result.stderr
    assert harness.commands() == []


def test_make_rebuild_of_caddy_keeps_no_deps_and_passes_the_guard(harness: Harness) -> None:
    harness.set_state("hermes")
    result = _make(harness, "-n", "rebuild", "ENV=cloud", "SERVICE=caddy")
    assert result.returncode == 0
    assert "harness.sh guard caddy" in result.stdout
    assert "up -d --no-deps caddy" in result.stdout
    real = harness.script("guard", "caddy", "filebeat", "grafana")
    assert real.returncode == 0
    assert harness.commands() == []


@pytest.mark.parametrize("service", ["caddy", "filebeat", "cloudflared"])
def test_make_up_of_a_service_that_depends_on_the_gateway_has_no_dependencies(
    harness: Harness, service: str
) -> None:
    """A plain `up -d caddy` would start the gateway and the PWA again through depends_on."""
    harness.set_state("hermes")
    result = _make(harness, "up", "ENV=cloud", f"SERVICE={service}")
    assert result.returncode == 0, result.stderr
    assert harness.commands() == [f"cloud up -d --no-deps {service}"]


def test_make_up_of_a_platform_service_is_unchanged_while_seshat_is_active(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    assert _make(harness, "up", "ENV=cloud", "SERVICE=caddy").returncode == 0
    assert harness.commands() == ["cloud up -d caddy"]


def test_make_restart_of_a_platform_service_is_plain(harness: Harness) -> None:
    """Measured on a scratch project (Compose v5.5.1): `restart <service>` starts no stopped dependency."""
    harness.set_state("hermes")
    assert _make(harness, "restart", "ENV=cloud", "SERVICE=caddy").returncode == 0
    assert harness.commands() == ["cloud restart caddy"]


@pytest.mark.parametrize(("state", "expected"), [("hermes", "--no-deps "), ("seshat", "")])
def test_make_tunnel_up_goes_through_the_harness_script(
    harness: Harness, state: str, expected: str
) -> None:
    """`docker compose start cloudflared` starts stopped dependencies: caddy, the gateway, the PWA."""
    harness.set_state(state)
    result = _make(harness, "tunnel-up", f"VPS_DEPLOY_PATH={_ROOT}")
    assert result.returncode == 0, result.stderr
    assert harness.commands() == [f"cloud up -d {expected}cloudflared"]
    assert "CLOUD_EXEC) start" not in (_ROOT / "Makefile").read_text()


def test_make_harness_runs_the_script_and_the_status_target_reads(harness: Harness) -> None:
    # The variables go after the target, as the runbook says: make exports them to the recipe.
    dry = _make(harness, "harness", "HARNESS=hermes", "HARNESS_DRY_RUN=1")
    assert dry.returncode == 0, dry.stderr
    assert "stop seshat-gateway seshat-pwa" in dry.stdout
    assert harness.commands() == []
    assert _make(harness, "harness").returncode != 0
    harness.set_state("hermes")
    harness.env["FAKE_RUNNING_CLOUD"] = "postgres\ncaddy\n"
    harness.env["FAKE_RUNNING_HERMES"] = (
        "hermes\nhermes-signal\nhermes-proxy\nhindsight\nhindsight-db\n"
    )
    status = _make(harness, "harness-status")
    assert status.returncode == 0, status.stderr
    assert "active harness (state file): hermes" in status.stdout


# ── status ──────────────────────────────────────────────────────────────────────────────────────


def test_status_reports_a_mismatch(harness: Harness) -> None:
    harness.set_state("hermes")
    running = "postgres\nseshat-gateway\n"
    result = harness.script("status", FAKE_RUNNING_CLOUD=running)
    assert result.returncode != 0
    assert "MISMATCH" in result.stderr
    assert "seshat harness running (1/6): seshat-gateway" in result.stdout
    harness.set_state("seshat")
    result = harness.script("status", FAKE_RUNNING_HERMES="hermes\n")
    assert result.returncode != 0
    assert "MISMATCH" in result.stderr


def test_status_is_clean_when_the_state_matches_the_containers(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("status", FAKE_RUNNING_CLOUD="postgres\nneo4j\nseshat-gateway\n")
    assert result.returncode == 0, result.stderr
    assert "hermes harness running (0/5): none" in result.stdout
    assert "add-ons running (0/1): none" in result.stdout
    running = "postgres\nfilebeat-hermes\n"
    result = harness.script("status", FAKE_RUNNING_CLOUD=running)
    assert result.returncode == 0, result.stderr
    assert "add-ons running (1/1): filebeat-hermes" in result.stdout


# ── AC-4: the permission rules ──────────────────────────────────────────────────────────────────


def test_the_ask_rules_cover_the_switch_and_nothing_allows_it() -> None:
    permissions = json.loads((_ROOT / ".claude" / "settings.json").read_text())["permissions"]
    assert "Bash(make harness:*)" in permissions["ask"]
    assert "Bash(bash infrastructure/scripts/harness.sh:*)" in permissions["ask"]
    assert not [rule for rule in permissions["allow"] if "harness" in rule]


def test_the_makefile_lists_the_new_targets_as_phony() -> None:
    phony = next(
        line for line in (_ROOT / "Makefile").read_text().splitlines() if line.startswith(".PHONY")
    )
    assert " harness " in phony and " harness-status " in phony


def _lines(text: str) -> Iterator[str]:
    yield from (line for line in text.splitlines() if line.strip())


def test_the_state_file_is_outside_git() -> None:
    ignored = set(_lines((_ROOT / ".gitignore").read_text()))
    assert "telemetry/harness_state" in ignored


# ── FRE-1856: the Hindsight preconditions of `switch hermes` ────────────────────────────────────


def test_switch_to_hermes_checks_the_hindsight_env_file_and_network_before_anything_else(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    assert harness.script("switch", "hermes").returncode == 0
    assert harness.network_reads() == ["network inspect seshat_hindsight_model"]
    # The read is the first line of the log: before the busy query and before any stop.
    assert harness.log.read_text().splitlines()[0] == "network inspect seshat_hindsight_model"


def test_switch_to_hermes_refuses_without_the_hindsight_env_file_and_changes_nothing(
    harness: Harness, tmp_path: Path
) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", HINDSIGHT_ENV_FILE=str(tmp_path / "missing.env"))
    assert result.returncode == 1
    assert "env.hindsight" in result.stderr or "missing.env" in result.stderr
    assert "Hindsight env file" in result.stderr
    # No busy query, no stop, no start, and the state file still says seshat.
    assert harness.commands() == []
    assert harness.state.read_text().strip() == "seshat"


def test_switch_to_hermes_refuses_without_the_hindsight_network_and_changes_nothing(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", FAKE_NETWORK_FAIL="1")
    assert result.returncode == 1
    assert "seshat_hindsight_model" in result.stderr
    assert "Caddy" in result.stderr
    assert harness.network_reads() == ["network inspect seshat_hindsight_model"]
    assert harness.commands() == []
    assert harness.state.read_text().strip() == "seshat"


def test_the_refusal_comes_before_the_busy_check_and_holds_with_force_and_in_a_dry_run(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    forced = harness.script("switch", "hermes", FAKE_NETWORK_FAIL="1", HARNESS_FORCE="1")
    assert forced.returncode == 1 and "seshat_hindsight_model" in forced.stderr
    dry = harness.script("switch", "hermes", FAKE_NETWORK_FAIL="1", HARNESS_DRY_RUN="1")
    assert dry.returncode == 1 and "seshat_hindsight_model" in dry.stderr
    assert not any(" psql " in f" {c} " for c in harness.commands())


def test_the_network_name_follows_the_variable_that_the_compose_file_reads(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "hermes", HINDSIGHT_MODEL_NET_NAME="other_model_net")
    assert result.returncode == 0, result.stderr
    assert harness.network_reads() == ["network inspect other_model_net"]


def test_switch_to_seshat_needs_neither_the_env_file_nor_the_network(
    harness: Harness, tmp_path: Path
) -> None:
    harness.set_state("hermes")
    result = harness.script(
        "switch", "seshat", HINDSIGHT_ENV_FILE=str(tmp_path / "missing.env"), FAKE_NETWORK_FAIL="1"
    )
    assert result.returncode == 0, result.stderr


# ── FRE-1868: the state `both` ──────────────────────────────────────────────────────────────────

_ALL_SESHAT = "\n".join(_SESHAT) + "\n"
_ALL_HERMES = "\n".join(_HERMES) + "\n"
_PLATFORM_UP = "\n".join(_PLATFORM) + "\n"
_SHIPPER = ["cloud build filebeat-hermes", "cloud up -d --no-deps --build filebeat-hermes"]


def test_switch_both_from_seshat_starts_hermes_and_stops_nothing(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "both", FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT)
    assert result.returncode == 0, result.stderr
    assert harness.changing_commands() == ["hermes up -d", *_SHIPPER]
    assert harness.state.read_text().strip() == "both"
    assert harness.network_reads() == ["network inspect seshat_hindsight_model"]


def test_switch_both_from_hermes_starts_the_seshat_services_and_stops_nothing(
    harness: Harness,
) -> None:
    harness.set_state("hermes")
    result = harness.script(
        "switch",
        "both",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP,
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    [start] = harness.changing_commands()
    assert start.startswith("cloud up -d ")
    assert sorted(_services(start, "up")) == sorted(_SESHAT)
    assert not set(_services(start, "up")) & set(_PLATFORM)
    assert harness.state.read_text().strip() == "both"
    # Hermes runs in full: no Hindsight read, no Hermes command, no shipper build.
    assert harness.network_reads() == []
    assert not any(
        c.startswith("hermes ") or "filebeat-hermes" in c for c in harness.changing_commands()
    )


def test_switch_both_with_both_running_runs_no_start_command(harness: Harness) -> None:
    """A group that runs in full gets no `up -d`: Compose could recreate a container with new config."""
    harness.set_state("both")
    result = harness.script(
        "switch",
        "both",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT,
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    assert harness.changing_commands() == []
    assert harness.state.read_text().strip() == "both"


def test_switch_both_with_nothing_running_starts_both_groups(harness: Harness) -> None:
    result = harness.script("switch", "both")
    assert result.returncode == 0, result.stderr
    seshat, hermes_up, *shipper = harness.changing_commands()
    assert sorted(_services(seshat, "up")) == sorted(_SESHAT)
    assert hermes_up == "hermes up -d"
    assert shipper == _SHIPPER
    assert harness.state.read_text().strip() == "both"


def test_switch_both_starts_a_group_that_is_only_partly_up(harness: Harness) -> None:
    result = harness.script(
        "switch",
        "both",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + "seshat-gateway\n",
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    [start] = harness.changing_commands()
    assert sorted(_services(start, "up")) == sorted(_SESHAT)


@pytest.mark.parametrize("running", ["", _ALL_SESHAT, _ALL_HERMES, _ALL_SESHAT + _ALL_HERMES])
def test_switch_both_never_stops_or_removes_anything(harness: Harness, running: str) -> None:
    result = harness.script(
        "switch", "both", FAKE_RUNNING_CLOUD=running, FAKE_RUNNING_HERMES=running
    )
    assert result.returncode == 0, result.stderr
    for command in harness.commands():
        words = set(command.split())
        assert not {"stop", "down", "rm", "kill", "prune", "network", "volume", "-v"} & words, (
            command
        )
        assert not any("seshat_hermes_net" in w for w in words)


def test_switch_both_does_not_run_the_busy_check(harness: Harness) -> None:
    """Nothing stops, so a dev job or an open turn is no reason to refuse."""
    result = harness.script("switch", "both", FAKE_PSQL_OUT="1 2 3")
    assert result.returncode == 0, result.stderr
    assert not any(" psql " in f" {c} " for c in harness.commands())


def test_switch_both_refuses_without_the_hindsight_network_and_changes_nothing(
    harness: Harness,
) -> None:
    harness.set_state("seshat")
    result = harness.script("switch", "both", FAKE_NETWORK_FAIL="1")
    assert result.returncode == 1
    assert "seshat_hindsight_model" in result.stderr
    assert harness.changing_commands() == []
    assert harness.state.read_text().strip() == "seshat"


def test_switch_both_dry_run_prints_the_commands_and_writes_no_state(harness: Harness) -> None:
    result = harness.script("switch", "both", HARNESS_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert harness.changing_commands() == []
    assert not harness.state.exists()
    printed = [line for line in result.stdout.splitlines() if line.startswith("+ docker")]
    assert any(" up -d seshat-gateway " in line for line in printed)
    assert not any(" stop " in line for line in printed)


def test_guard_allows_every_service_while_both_run(harness: Harness) -> None:
    harness.set_state("both")
    for service in _SESHAT + _PLATFORM + _ADDONS:
        assert harness.script("guard", service).returncode == 0, service
    assert harness.script("guard", *_SESHAT).returncode == 0
    assert harness.script("guard").returncode == 0, "no name: every service may start"
    assert harness.commands() == []


def test_guard_still_refuses_a_seshat_service_while_hermes_is_active(harness: Harness) -> None:
    harness.set_state("hermes")
    assert harness.script("guard", "seshat-gateway").returncode != 0
    assert harness.script("guard", "caddy").returncode == 0


def test_up_acts_as_in_the_seshat_state_while_both_run(harness: Harness) -> None:
    harness.set_state("both")
    assert harness.script("up").returncode == 0
    assert harness.script("up", "seshat-gateway").returncode == 0
    assert harness.script("up", "caddy").returncode == 0
    assert harness.commands() == ["cloud up -d", "cloud up -d seshat-gateway", "cloud up -d caddy"]


def test_make_rebuild_of_a_seshat_service_passes_the_guard_while_both_run(
    harness: Harness,
) -> None:
    harness.set_state("both")
    for service in ("seshat-gateway", "seshat-pwa", "seshat-dev-broker"):
        result = _make(harness, "-n", "rebuild", "ENV=cloud", f"SERVICE={service}")
        assert result.returncode == 0, result.stderr
        assert f"harness.sh guard {service}" in result.stdout
        assert harness.script("guard", service).returncode == 0
    assert harness.commands() == []


def test_make_harness_both_runs_the_switch(harness: Harness) -> None:
    dry = _make(harness, "harness", "HARNESS=both", "HARNESS_DRY_RUN=1")
    assert dry.returncode == 0, dry.stderr
    assert "up -d seshat-gateway" in dry.stdout
    assert not harness.state.exists()


def test_status_both_is_clean_when_every_service_of_both_groups_runs(harness: Harness) -> None:
    harness.set_state("both")
    result = harness.script(
        "status",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT,
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    assert "active harness (state file): both" in result.stdout
    assert "seshat harness running (6/6)" in result.stdout
    assert "hermes harness running (5/5)" in result.stdout


@pytest.mark.parametrize(
    ("cloud", "hermes_running", "missing"),
    [
        # FRE-1984: the broker is on demand, so it is never named as a missing service.
        (_PLATFORM_UP, _ALL_HERMES, [n for n in _SESHAT if n != "seshat-dev-broker"]),
        (_PLATFORM_UP + _ALL_SESHAT, "", _HERMES),
        (_PLATFORM_UP + _ALL_SESHAT, "hermes\nhindsight\n", ["hermes-signal", "hermes-proxy"]),
        (
            _PLATFORM_UP + "seshat-gateway\n",
            _ALL_HERMES,
            [n for n in _SESHAT if n not in ("seshat-gateway", "seshat-dev-broker")],
        ),
        ("", "", [n for n in _SESHAT if n != "seshat-dev-broker"] + _HERMES),
    ],
    ids=["seshat-down", "hermes-down", "hermes-partial", "seshat-partial", "both-down"],
)
def test_status_both_reports_a_mismatch_when_a_group_is_down(
    harness: Harness, cloud: str, hermes_running: str, missing: list[str]
) -> None:
    harness.set_state("both")
    result = harness.script("status", FAKE_RUNNING_CLOUD=cloud, FAKE_RUNNING_HERMES=hermes_running)
    assert result.returncode != 0
    assert "MISMATCH" in result.stderr
    for name in missing:
        assert name in result.stderr
    assert "HARNESS=both" in result.stderr


def test_status_of_seshat_and_hermes_ignores_the_new_check(harness: Harness) -> None:
    """The old states keep their rule: a group that is down is no mismatch."""
    harness.set_state("seshat")
    assert harness.script("status", FAKE_RUNNING_CLOUD=_PLATFORM_UP).returncode == 0
    harness.set_state("hermes")
    assert harness.script("status", FAKE_RUNNING_HERMES=_ALL_HERMES).returncode == 0


# ── FRE-1984: the broker runs only while a job needs it, so a stopped broker is normal ───────────

_ALL_SESHAT_BUT_THE_BROKER = "".join(f"{name}\n" for name in _SESHAT if name != "seshat-dev-broker")


def test_switch_both_does_not_start_the_seshat_group_because_the_broker_is_off(
    harness: Harness,
) -> None:
    harness.set_state("both")
    result = harness.script(
        "switch",
        "both",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT_BUT_THE_BROKER,
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    assert harness.changing_commands() == []


def test_status_in_state_both_is_clean_with_the_broker_off(harness: Harness) -> None:
    harness.set_state("both")
    result = harness.script(
        "status",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT_BUT_THE_BROKER,
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode == 0, result.stderr
    assert "seshat harness running (6/6)" in result.stdout
    assert "on demand, stopped is normal: seshat-dev-broker 0/1 running" in result.stdout


def test_status_in_state_both_still_reports_another_service_that_is_down(
    harness: Harness,
) -> None:
    harness.set_state("both")
    result = harness.script(
        "status",
        FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT_BUT_THE_BROKER.replace("redis\n", ""),
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode != 0
    assert "redis" in result.stderr


def test_status_shows_a_running_broker_as_running_and_not_as_a_mismatch(harness: Harness) -> None:
    harness.set_state("seshat")
    result = harness.script("status", FAKE_RUNNING_CLOUD=_PLATFORM_UP + _ALL_SESHAT)
    assert result.returncode == 0, result.stderr
    assert "seshat harness running (6/6)" in result.stdout
    assert "seshat-dev-broker 1/1 running" in result.stdout


def test_a_running_broker_while_hermes_is_active_is_a_mismatch(harness: Harness) -> None:
    # With Hermes active no gateway runs to stop the broker, so it must not stay up unseen.
    harness.set_state("hermes")
    result = harness.script(
        "status",
        FAKE_RUNNING_CLOUD="postgres\nseshat-dev-broker\n",
        FAKE_RUNNING_HERMES=_ALL_HERMES,
    )
    assert result.returncode != 0
    assert "MISMATCH" in result.stderr


def test_the_broker_stays_in_the_seshat_list_so_that_up_creates_it_and_switch_hermes_stops_it(
    harness: Harness,
) -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "ON_DEMAND=(seshat-dev-broker)" in text
    result = harness.script("switch", "hermes", FAKE_RUNNING_HERMES="")
    assert result.returncode == 0, result.stderr
    stop = next(c for c in harness.changing_commands() if c.startswith("cloud stop"))
    assert "seshat-dev-broker" in _services(stop, "stop")
