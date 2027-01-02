# ruff: noqa: D103
"""Guards for the Hermes assistant (FRE-1839): network, Caddy guard, proxy, config and secrets script.

Hermes holds the Docker socket and sits on a network that Caddy joins. These checks read the
committed files and fail when a change opens a second exit, lets the Hermes subnet reach a Seshat
listener, or lets the Hermes model controls drift from Seshat's own. Static, except the compose
renders, which need the Docker CLI but no daemon. The live proof is the runbook in
docker/hermes/README.md. No phone number appears in this file: the fake numbers are built at run time.
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from personal_agent.llm_client.litellm_client import _dialect_params
from personal_agent.llm_client.models import Dialect, ModeSpec

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_CLOUD = _ROOT / "docker-compose.cloud.yml"
_CADDYFILE = _ROOT / "config" / "cloud-sim" / "Caddyfile"
_SQUID = _HERMES / "squid.conf"
_SCRIPT = _HERMES / "write-env.sh"
_MODELS = _ROOT / "config" / "models.yaml"
_NET = "hermes-net"
_QWEN4 = "qwen4-35b-a3b"

_CLOUD_ENV = {
    **os.environ,
    "POSTGRES_PASSWORD": "test",
    "SESHAT_APP_PASSWORD": "test",
    "NEO4J_PASSWORD": "test",
    "AGENT_OWNER_EMAIL": "test@example.com",
    "GRAFANA_ADMIN_PASSWORD": "test",
    "GRAFANA_RO_PASSWORD": "test",
    "CF_ACCESS_TEAM_DOMAIN": "team.example.test",
    "GRAFANA_CF_ACCESS_AUD": "0" * 64,
}

# Fake numbers, built from pieces so that no number is written in this file.
_BOT = "+" + "1555" + "0100001"
_OWNER = "+" + "1555" + "0100002"
_PHONE = re.compile(r"\+[1-9][0-9]{6,14}")


# The gateway service reads an absolute host path (env_file: /opt/seshat/.env) that a CI runner or a
# fresh clone does not have, and `docker compose config` then refuses to render. The same override as
# test_gateway_depends_on.py clears that field; nothing in this file reads it.
_RENDER_OVERRIDE = "tests/scripts/fixtures/gateway_render_override.yml"


def _render(args: list[str], env: dict[str, str]) -> dict[str, object]:
    result = subprocess.run(
        ["docker", "compose", *args, "config"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    # Show why a render fails (stderr names the missing variable or file), not only the exit status.
    assert result.returncode == 0, (
        f"docker compose {' '.join(args)} config failed:\n{result.stderr}"
    )
    doc = yaml.safe_load(result.stdout)
    assert isinstance(doc, dict)
    return doc


@pytest.fixture(scope="module")
def cloud() -> dict[str, object]:
    """The Seshat compose file, rendered on its own: the Hermes project does not exist."""
    return _render(["-f", "docker-compose.cloud.yml", "-f", _RENDER_OVERRIDE], _CLOUD_ENV)


@pytest.fixture(scope="module")
def hermes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    env_file = tmp_path_factory.mktemp("hermes") / "env.hermes"
    env_file.write_text("SIGNAL_ACCOUNT='x'\n", encoding="utf-8")
    env = {**os.environ, "HERMES_ENV_FILE": str(env_file), "HINDSIGHT_ENV_FILE": str(env_file)}
    return _render(["-f", "docker/hermes/docker-compose.yml"], env)


def _services(doc: dict[str, object]) -> dict[str, dict[str, object]]:
    services = doc["services"]
    assert isinstance(services, dict)
    return services


def _networks_of(service: dict[str, object]) -> set[str]:
    networks = service.get("networks", {})
    assert isinstance(networks, (dict, list))
    return set(networks)


# ---------------------------------------------------------------- Seshat compose, without Hermes


def test_seshat_compose_renders_without_the_hermes_project(cloud: dict[str, object]) -> None:
    assert "hermes" not in _services(cloud)
    assert _NET in _networks_of(_services(cloud)["caddy"])


def test_the_hermes_network_is_internal_pinned_and_named(cloud: dict[str, object]) -> None:
    networks = cloud["networks"]
    assert isinstance(networks, dict)
    net = networks[_NET]
    assert net["name"] == "seshat_hermes_net"
    assert net["internal"] is True
    assert [c["subnet"] for c in net["ipam"]["config"]] == ["10.209.0.0/24"]


def test_only_caddy_joins_the_hermes_network_from_the_seshat_file(cloud: dict[str, object]) -> None:
    members = {n for n, svc in _services(cloud).items() if _NET in _networks_of(svc)}
    assert members == {"caddy"}


def test_the_hermes_subnet_overlaps_no_other_seshat_network(cloud: dict[str, object]) -> None:
    networks = cloud["networks"]
    assert isinstance(networks, dict)
    hermes = ipaddress.ip_network(networks[_NET]["ipam"]["config"][0]["subnet"])
    for name, net in networks.items():
        if name == _NET:
            continue
        for cfg in (net.get("ipam") or {}).get("config", []):
            assert not hermes.overlaps(ipaddress.ip_network(cfg["subnet"])), name


def test_the_hermes_network_has_no_ipv6(cloud: dict[str, object]) -> None:
    """The Caddy guard names the IPv4 subnet. An IPv6 peer on this network would not match it."""
    networks = cloud["networks"]
    assert isinstance(networks, dict)
    assert not networks[_NET].get("enable_ipv6", False)
    assert "enable_ipv6: false" in _CLOUD.read_text(encoding="utf-8")


# ---------------------------------------------------------------- Hermes compose


def test_the_hermes_project_renders(hermes: dict[str, object]) -> None:
    assert set(_services(hermes)) == {
        "hermes-config",
        "hermes-overlay-check",
        "hermes",
        "hermes-signal",
        "hermes-proxy",
        "hindsight",
        "hindsight-db",
    }


def test_hermes_joins_the_shared_network_but_not_the_seshat_one(hermes: dict[str, object]) -> None:
    services = _services(hermes)
    # `hindsight-link` (FRE-1856) is shared with Hindsight only; Caddy is not on it.
    assert _networks_of(services["hermes"]) == {_NET, "hermes-private", "hindsight-link"}
    for name, svc in services.items():
        assert "cloud-sim" not in _networks_of(svc), name
    networks = hermes["networks"]
    assert isinstance(networks, dict)
    assert networks[_NET]["external"] is True
    assert networks[_NET]["name"] == "seshat_hermes_net"
    assert "cloud-sim" not in networks


def test_only_hermes_joins_the_shared_network_from_the_hermes_file(
    hermes: dict[str, object],
) -> None:
    members = {n for n, svc in _services(hermes).items() if _NET in _networks_of(svc)}
    # Strict (FRE-1856, code review): Hindsight is NOT a member. On this network it could reach the Hermes Webapp.
    # It has a network of its own for the model listener (tests/scripts/test_hermes_hindsight.py).
    assert members == {"hermes"}


def test_the_private_network_is_internal_and_the_egress_networks_have_one_member_each(
    hermes: dict[str, object],
) -> None:
    networks = hermes["networks"]
    assert isinstance(networks, dict)
    assert networks["hermes-private"]["internal"] is True
    services = _services(hermes)
    for egress, owner in (
        ("hermes-proxy-egress", "hermes-proxy"),
        ("hermes-signal-egress", "hermes-signal"),
    ):
        assert not networks[egress].get("internal", False)
        members = {n for n, svc in services.items() if egress in _networks_of(svc)}
        assert members == {owner}, egress


def test_no_service_holds_the_docker_socket(hermes: dict[str, object]) -> None:
    """FRE-1841: the Docker socket is root on the host. The sandboxes run in a rootless Podman runtime."""
    for name, svc in _services(hermes).items():
        text = yaml.safe_dump(svc.get("volumes", [])) + yaml.safe_dump(svc.get("environment", {}))
        assert "docker.sock" not in text, name
        assert "/var/run" not in text and "/run/docker" not in text, name


def test_no_service_publishes_a_port_or_runs_privileged(hermes: dict[str, object]) -> None:
    for name, svc in _services(hermes).items():
        assert "ports" not in svc, name
        assert not svc.get("privileged"), name
        # the one-shot overlay check (FRE-1842) has no network at all
        assert svc.get("network_mode", "none" if name == "hermes-overlay-check" else None) == (
            "none" if name == "hermes-overlay-check" else None
        ), name


def test_every_service_drops_all_capabilities_and_blocks_new_privileges(
    hermes: dict[str, object],
) -> None:
    for name, svc in _services(hermes).items():
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in list(svc["security_opt"]), name  # type: ignore[call-overload]


def test_the_gateway_container_adds_back_only_what_the_s6_entrypoint_needs(
    hermes: dict[str, object],
) -> None:
    added = set(_services(hermes)["hermes"]["cap_add"])  # type: ignore[call-overload]
    assert added == {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL"}


def test_the_proxy_and_the_signal_daemon_are_read_only_with_no_socket_and_no_extra_caps(
    hermes: dict[str, object],
) -> None:
    for name in ("hermes-proxy", "hermes-signal"):
        svc = _services(hermes)[name]
        assert svc["read_only"] is True, name
        assert "cap_add" not in svc, name


def test_only_hermes_gets_the_secrets_file_and_the_signal_daemon_gets_no_env_at_all(
    hermes: dict[str, object],
) -> None:
    """The daemon needs no account in its environment (multi-account mode), and none on its command line."""
    services = _services(hermes)
    for name, svc in services.items():
        has_env = bool(svc.get("env_file")) or bool(svc.get("environment"))
        # hermes-config holds one plain value, the uid for its chown (test below). It has no secrets file.
        # `hindsight` has its own env file (FRE-1856) and the database has plain environment values (no secret).
        expected = ("hermes", "hermes-config", "hermes-overlay-check", "hindsight", "hindsight-db")
        assert has_env is (name in expected), name
    assert not services["hermes-overlay-check"].get("env_file")
    assert set(services["hermes-overlay-check"]["environment"]) == {"HERMES_HOME"}  # type: ignore[call-overload]
    assert set(services["hermes-config"]["environment"]) == {"HERMES_UID", "HINDSIGHT_UID"}  # type: ignore[call-overload]
    command = " ".join(str(c) for c in services["hermes-signal"]["command"])  # type: ignore[attr-defined]
    assert "--account" not in command and "-a " not in command
    assert "daemon --http 0.0.0.0:8080" in command


# The directories from which Hermes v1.0.3 sends a file to signal-cli, with the reason for each. The adapter
# (plugins/platforms/signal/adapter.py `_send_file`) hands signal-cli a PATH. Hermes copies a sandbox file into
# cache/documents (gateway/media_fetch.py), downloads an image URL into cache/images (`cache_image_from_url`),
# and caches a received document, image or voice note in cache/documents, images and audio. cache/videos,
# screenshots and generated are fed only by toolsets that config.yaml disables. Received files need no
# mount: signal-cli returns the bytes in the getAttachment answer (`_fetch_attachment`).
# A registry part is required (FRE-1841): Podman stores `Config.Image` qualified, and Hermes compares strings.
_QUALIFIED_IMAGE = re.compile(
    r"localhost/[a-z0-9][a-z0-9._-]*:[A-Za-z0-9._-]+-[0-9a-f]{12}"
    r"|docker\.io/library/[a-z0-9][a-z0-9._-]*@sha256:[0-9a-f]{64}"
)
_SEND_SUBPATHS = {"cache/documents", "cache/images", "cache/audio"}
_DATA = "/opt/data"


def _command_text(service: dict[str, object]) -> str:
    command = service["command"]
    assert isinstance(command, list)
    return " ".join(str(c) for c in command)


def _signal_uid() -> str:
    match = re.search(
        r"--uid\s+(\d+)", (_HERMES / "Dockerfile.signal-cli").read_text(encoding="utf-8")
    )
    assert match, "Dockerfile.signal-cli sets no uid"
    return match.group(1)


def _data_mount_problems(volumes: list[dict[str, object]]) -> list[str]:
    """What is wrong with the data mounts of the signal daemon, read from the RENDERED volumes."""
    problems = []
    seen = set()
    for vol in volumes:
        source = str(vol.get("source", ""))
        if vol.get("type") == "bind" and (
            "hermes_hermes_data" in source or "/var/lib/docker/volumes" in source
        ):
            problems.append(f"a bind mount reaches the data volume on the host: {source}")
        if vol.get("source") != "hermes_data":
            continue
        sub = str((vol.get("volume") or {}).get("subpath") or "")  # type: ignore[attr-defined]
        if not sub:
            problems.append("the whole data volume is mounted")
            continue
        seen.add(sub)
        if sub.startswith("/") or ".." in Path(sub).parts:
            problems.append(f"the subpath leaves the volume: {sub}")
        if vol.get("target") != f"{_DATA}/{sub}":
            problems.append(f"{sub} is mounted at another path: {vol.get('target')}")
        if vol.get("read_only") is not True:
            problems.append(f"{sub} is writable")
    if seen != _SEND_SUBPATHS:
        problems.append(f"subpaths {sorted(seen)} differ from {sorted(_SEND_SUBPATHS)}")
    return problems


def test_the_signal_daemon_sees_the_send_directories_read_only_at_the_same_path(
    hermes: dict[str, object],
) -> None:
    volumes = _services(hermes)["hermes-signal"]["volumes"]
    assert _data_mount_problems(volumes) == []  # type: ignore[arg-type]


def test_the_signal_daemon_sees_nothing_else_of_the_hermes_data(hermes: dict[str, object]) -> None:
    volumes = _services(hermes)["hermes-signal"]["volumes"]
    assert isinstance(volumes, list)
    targets = {v["target"]: v for v in volumes}
    # The three cache subpaths of the data volume, and the sandbox output folder (a host bind, FRE-1848).
    assert set(targets) == {
        "/data",
        f"{_DATA}/output",
        *(f"{_DATA}/{sub}" for sub in _SEND_SUBPATHS),
    }
    assert targets["/data"]["source"] == "hermes_signal_data"
    for name in ("hermes-proxy",):
        assert "hermes_data" not in yaml.safe_dump(_services(hermes)[name].get("volumes", [])), name


def test_seeded_negative_the_mount_check_flags_a_whole_volume_a_writable_mount_and_a_missing_one() -> (
    None
):
    def vol(sub: str | None, *, ro: bool = True, target: str | None = None) -> dict[str, object]:
        v: dict[str, object] = {
            "type": "volume",
            "source": "hermes_data",
            "target": target or (f"{_DATA}/{sub}" if sub else _DATA),
            "read_only": ro,
        }
        if sub:
            v["volume"] = {"subpath": sub}
        return v

    good = [vol(sub) for sub in sorted(_SEND_SUBPATHS)]
    assert _data_mount_problems(good) == []
    assert _data_mount_problems([*good, vol(None)]) == ["the whole data volume is mounted"]
    assert any(
        "writable" in p for p in _data_mount_problems([vol("cache/documents", ro=False), *good[1:]])
    )
    assert any(
        "another path" in p
        for p in _data_mount_problems([vol("cache/images", target="/x"), *good[:1]])
    )
    assert any("differ" in p for p in _data_mount_problems(good[:2]))
    assert any("leaves the volume" in p for p in _data_mount_problems([*good, vol("../config")]))
    assert any("leaves the volume" in p for p in _data_mount_problems([*good, vol("cache/../x")]))
    for source in ("/var/lib/docker/volumes/hermes_hermes_data/_data", "hermes_hermes_data"):
        bind: dict[str, object] = {
            "type": "bind",
            "source": source,
            "target": "/x",
            "read_only": True,
        }
        assert any("bind mount" in p for p in _data_mount_problems([*good, bind]))


def test_hermes_runs_as_the_uid_of_signal_cli_so_that_it_can_read_a_0600_file(
    hermes: dict[str, object],
) -> None:
    """Hermes caches every file as mode 0600 in a 0700 directory; signal-cli has no capability.

    One value (a YAML anchor) feeds the uid of the hermes service and the chown of hermes-config, so that a
    revert of one cannot leave the directories with another owner than the process that writes them.
    """
    services = _services(hermes)
    assert services["hermes"]["environment"]["HERMES_UID"] == _signal_uid()  # type: ignore[index]
    assert services["hermes-config"]["environment"]["HERMES_UID"] == _signal_uid()  # type: ignore[index]
    assert "user" not in services["hermes-signal"]  # the image user (Dockerfile.signal-cli) applies
    command = _command_text(services["hermes-config"])
    # `compose config` prints a literal dollar as two; `up` hands the shell one.
    assert 'chown "$$HERMES_UID:$$HERMES_UID"' in command
    assert not re.search(r"chown\s+\d", command), "a literal uid in the chown"
    source = (_HERMES / "docker-compose.yml").read_text(encoding="utf-8")
    assert len(re.findall(r"HERMES_UID: \*hermes_uid", source)) == 2
    assert len(re.findall(r'&hermes_uid "\d+"', source)) == 1


def test_the_config_job_creates_the_send_directories_before_the_signal_daemon_starts(
    hermes: dict[str, object],
) -> None:
    """A subpath mount fails when the directory is missing, so the one-shot makes them first."""
    services = _services(hermes)
    command = _command_text(services["hermes-config"])
    for sub in _SEND_SUBPATHS:
        assert f"{_DATA}/{sub}" in command, sub
    assert "chmod 700" in command
    cond = services["hermes-signal"]["depends_on"]["hermes-config"]["condition"]  # type: ignore[index]
    assert cond == "service_completed_successfully"


def test_the_signal_daemon_does_not_print_received_messages_but_still_downloads_attachments(
    hermes: dict[str, object],
) -> None:
    """Without --no-receive-stdout signal-cli logs "Envelope from ... Body: ..." for every message."""
    command = [str(c) for c in _services(hermes)["hermes-signal"]["command"]]  # type: ignore[attr-defined]
    assert "--no-receive-stdout" in command[command.index("daemon") :]
    # --scrub-log is a top-level option: after `daemon` signal-cli refuses to start.
    assert "--scrub-log" in command[: command.index("daemon")]
    # Hermes fetches a received file with getAttachment: the daemon must still download it.
    assert "--ignore-attachments" not in command
    # -v / --verbose raises the log level of the daemon: it would log more, not less.
    assert not {"-v", "--verbose", "--log-file"} & set(command)


def test_the_hermes_compose_file_uses_no_required_variable_form() -> None:
    """`${VAR:?}` breaks every compose command and render test when the variable is unset."""
    lines = (_HERMES / "docker-compose.yml").read_text(encoding="utf-8").splitlines()
    code = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    assert not re.search(r"\$\{[A-Za-z_]+:?\?", code)


def test_no_seshat_compose_file_uses_a_required_variable_for_hermes() -> None:
    assert not re.search(r"\$\{HERMES[A-Z_]*:\?", _CLOUD.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- Caddyfile guard

_GUARD = "hermes_refuse"
_TUNNEL_SUBNET = "172.25.0.0/16"


def _blocks(text: str) -> dict[str, list[str]]:
    blocks: dict[str, list[str]] = {}
    address: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if address is None:
            if line and not line[0].isspace() and not line.startswith("#") and line.endswith("{"):
                address, body = line[:-1].strip(), []
        elif line == "}":
            blocks[address] = body
            address = None
        else:
            body.append(line)
    return blocks


def _code_lines(body: list[str]) -> list[str]:
    return [ln.strip() for ln in body if ln.strip() and not ln.strip().startswith("#")]


def _caddy_blocks() -> dict[str, list[str]]:
    return _blocks(_CADDYFILE.read_text(encoding="utf-8"))


def test_the_guard_snippet_matches_the_peer_address_of_the_compose_subnet(
    cloud: dict[str, object],
) -> None:
    networks = cloud["networks"]
    assert isinstance(networks, dict)
    subnet = networks[_NET]["ipam"]["config"][0]["subnet"]
    body = "\n".join(_code_lines(_caddy_blocks()[f"({_GUARD})"]))
    assert f"@hermes_peer remote_ip {subnet}" in body
    assert "respond" in body
    assert "403" in body
    assert "header" not in body.lower(), "the guard must test the TCP peer, not a header"


def _unguarded_listeners(caddyfile_text: str) -> list[str]:
    """List the site blocks that a Hermes peer can reach.

    A block counts as reachable when it is not `:8600`, not a tunnel block, and the guard is not its
    first line. Caddy listens on every network that it joins, so a new listener is reachable from Hermes
    until it imports the guard.
    """
    unguarded: list[str] = []
    for address, body in _blocks(caddyfile_text).items():
        if not address or address.startswith("(") or address == ":8600":
            continue
        code = _code_lines(body)
        text = "\n".join(code)
        is_tunnel_block = f"remote_ip {_TUNNEL_SUBNET}" in text or "import tunnel_only" in text
        guarded = bool(code) and code[0] == f"import {_GUARD}"
        if not (guarded or is_tunnel_block):
            unguarded.append(address)
    return unguarded


def test_every_listener_refuses_the_hermes_subnet_except_the_model_listener() -> None:
    unguarded = _unguarded_listeners(_CADDYFILE.read_text(encoding="utf-8"))
    assert unguarded == [], f"listener(s) that the Hermes subnet can reach: {unguarded}"


@pytest.mark.parametrize("address", ["localhost", ":80", ":8601"])
def test_the_guard_is_the_first_line_of_the_listeners_that_it_names(address: str) -> None:
    blocks = _caddy_blocks()
    assert address in blocks
    assert _code_lines(blocks[address])[0] == f"import {_GUARD}"


def test_the_model_listener_is_path_scoped_and_not_guarded() -> None:
    body = "\n".join(_code_lines(_caddy_blocks()[":8600"]))
    assert f"import {_GUARD}" not in body
    assert "v1/(chat/completions" in body


def test_the_tunnel_snippet_does_not_allow_the_hermes_subnet() -> None:
    body = "\n".join(_code_lines(_caddy_blocks()["(tunnel_only)"]))
    assert "10.209." not in body


def test_seeded_negative_the_scan_flags_an_unguarded_listener_and_a_guard_that_is_not_first() -> (
    None
):
    """The scan above must be able to fail. Run it on text that has the two faults."""
    text = (
        "(hermes_refuse) {\n\t@p remote_ip 10.209.0.0/24\n}\n"
        "localhost {\n\timport routing\n\timport hermes_refuse\n}\n"
        ':8602 {\n\trespond "x" 200\n}\n'
        ':8601 {\n\timport hermes_refuse\n\trespond "x" 200\n}\n'
        ':8600 {\n\trespond "x" 200\n}\n'
    )
    assert _unguarded_listeners(text) == ["localhost", ":8602"]


# ---------------------------------------------------------------- Egress proxy


def _squid() -> list[str]:
    lines = [ln.strip() for ln in _SQUID.read_text(encoding="utf-8").splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


_HERMES_HOSTS = (
    "api.exa.ai api.search.brave.com mcp.context7.com "
    "api.anthropic.com api.openai.com api.scaleway.ai"
)


def test_squid_allows_exactly_the_three_tool_hosts_and_the_three_model_vendors_by_name() -> None:
    """FRE-1845, FRE-2049: the three old hosts, then Anthropic, OpenAI and Scaleway. Nothing else (no OVH)."""
    acl = [ln for ln in _squid() if ln.startswith("acl hermes_hosts ")]
    assert acl == [f"acl hermes_hosts dstdomain -n {_HERMES_HOSTS}"]


def test_the_proxy_does_not_allow_linear() -> None:
    """Owner decision, 2026-12-13: no Linear for Hermes. Comments may say so; a rule may not."""
    assert not [ln for ln in _squid() if "linear" in ln.lower()]


def test_squid_access_rules_in_order_and_deny_by_default() -> None:
    rules = [ln for ln in _squid() if ln.startswith("http_access")]
    assert rules == [
        "http_access deny !CONNECT",
        "http_access deny numeric_authority",
        "http_access deny !tls_port",
        # FRE-1856: the subnet of Hindsight gets two hosts and nothing else, before the Hermes rule.
        # tests/scripts/test_hermes_hindsight.py pins the ACLs.
        "http_access allow hindsight_src hindsight_hosts",
        "http_access deny hindsight_src",
        "http_access allow hermes_hosts",
        "http_access deny all",
    ]


def test_squid_ports_and_authorities() -> None:
    lines = _squid()
    assert "acl tls_port port 443" in lines
    assert any(ln.startswith("acl numeric_authority dstdom_regex") for ln in lines)
    assert not any(ln.startswith(("http_access allow all", "acl .*src")) for ln in lines)
    assert "cache deny all" in lines


def test_the_signal_hosts_are_not_on_the_proxy_list() -> None:
    assert "signal.org" not in "\n".join(_squid())


# ---------------------------------------------------------------- Hermes configuration


@pytest.fixture(scope="module")
def config() -> dict[str, object]:
    data = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _flatten_wire(params: dict[str, object]) -> dict[str, object]:
    """The request body that litellm builds: extra_body keys land at the top level."""
    flat = dict(params)
    extra = flat.pop("extra_body")
    assert isinstance(extra, dict)
    return {**flat, **extra}


def _seshat_mode_wire(mode_name: str) -> dict[str, object]:
    models = yaml.safe_load(_MODELS.read_text(encoding="utf-8"))["models"]
    mode = ModeSpec(**models[_QWEN4]["modes"][mode_name])
    return _flatten_wire(_dialect_params(Dialect.LLAMACPP_QWEN4, mode))


def _max_tokens() -> int:
    models = yaml.safe_load(_MODELS.read_text(encoding="utf-8"))["models"]
    return int(models[_QWEN4]["max_tokens"])


def test_the_model_controls_equal_what_seshat_sends_for_its_default_mode(
    config: dict[str, object],
) -> None:
    providers = config["providers"]
    assert isinstance(providers, dict)
    assert providers["qwen4"]["extra_body"] == {
        **_seshat_mode_wire("default"),
        "max_tokens": _max_tokens(),
    }


def test_the_compression_controls_equal_what_seshat_sends_for_its_worker_mode(
    config: dict[str, object],
) -> None:
    aux = config["auxiliary"]
    assert isinstance(aux, dict)
    assert aux["compression"]["extra_body"] == {
        **_seshat_mode_wire("worker"),
        "max_tokens": _max_tokens(),
    }


def test_the_model_points_at_the_caddy_egress_listener_with_no_secret(
    config: dict[str, object],
) -> None:
    providers = config["providers"]
    assert isinstance(providers, dict)
    qwen = providers["qwen4"]
    assert qwen["api"] == "http://caddy:8600/v1"
    assert qwen["context_length"] == 98304  # FRE-1861; tests/scripts/test_hermes_window_soul.py
    assert qwen["api_key"] == "no-key-required"
    models = yaml.safe_load(_MODELS.read_text(encoding="utf-8"))["models"]
    assert config["model"]["default"] == models[_QWEN4]["id"]  # type: ignore[index]
    model = config["model"]
    assert isinstance(model, dict)
    assert "max_tokens" not in model, "Hermes v1.0.3 does not read it; the cap is in extra_body"


def test_the_reasoning_effort_that_the_template_refuses_is_stripped(
    config: dict[str, object],
) -> None:
    overrides = config["model_overrides"]
    assert isinstance(overrides, dict)
    assert overrides["custom"]["unsloth/qwen4-35b-a3b"]["unsupported_params"] == [
        "reasoning_effort"
    ]
    efforts = config["providers"]["qwen4"]["models"]["unsloth/qwen4-35b-a3b"]["reasoning_efforts"]  # type: ignore[index]
    assert set(efforts) == {"low", "high", "xhigh"}


# The auxiliary tasks of hermes_cli/config_defaults.py:745-800 in the v1.0.3 image (`DEFAULT_CONFIG["auxiliary"]`),
# and `kanban_estimator`, which the kanban dashboard plugin calls with no default block (FRE-1845).
# `web_extract`, `session_search` and `skills_hub` have no model call any more and no block.
_AUX_TASKS = (
    "vision",
    "compression",
    "approval",
    "review",
    "mcp",
    "title_generation",
    "memory_query_rewrite",
    "tts_audio_tags",
    "voice_chat",
    "triage_specifier",
    "kanban_decomposer",
    "kanban_estimator",
    "profile_describer",
    "goal_judge",
    "group_router",
    "curator",
    "monitor",
    "background_review",
    "moa_reference",
    "moa_aggregator",
)


def test_every_auxiliary_task_is_pinned_to_qwen4_and_none_is_left_on_auto(
    config: dict[str, object],
) -> None:
    """FRE-1845. A task on `auto` follows the live main model, so after a switch it would run on a paid model."""
    aux = config["auxiliary"]
    assert isinstance(aux, dict)
    for name in _AUX_TASKS:
        assert aux[name]["provider"] == "qwen4", name
        assert aux[name]["model"] == "unsloth/qwen4-35b-a3b", name
    assert aux["free_only"] is True
    blocks = {k for k, v in aux.items() if isinstance(v, dict)}
    assert blocks == set(_AUX_TASKS), (
        "a task block that this test does not know: pin it and list it"
    )
    assert not [
        k for k, v in aux.items() if isinstance(v, dict) and v.get("provider") in (None, "auto")
    ]


def test_the_title_and_curator_controls_equal_what_seshat_sends_for_its_worker_mode(
    config: dict[str, object],
) -> None:
    """`call_llm` reads `auxiliary.<task>.extra_body` (agent/auxiliary_client.py `_get_task_extra_body`)."""
    aux = config["auxiliary"]
    assert isinstance(aux, dict)
    worker = {**_seshat_mode_wire("worker"), "max_tokens": _max_tokens()}
    for name in ("compression", "title_generation", "curator"):
        assert aux[name]["extra_body"] == worker, name


def test_session_titles_are_on_and_keep_the_default_model_upgrade(
    config: dict[str, object],
) -> None:
    """FRE-1853. One title call per new session (agent/title_generator.py `maybe_auto_title`)."""
    title = config["auxiliary"]["title_generation"]  # type: ignore[index]
    assert title["enabled"] is True
    assert "model_upgrade_enabled" not in title, (
        "the default (true) applies: the one call per session"
    )


def test_background_review_is_on_and_pinned_to_qwen4_with_no_extra_body(
    config: dict[str, object],
) -> None:
    """FRE-1845 replaces the `auto` choice of FRE-1853.

    With `provider: auto` the fork takes the parent runtime (agent/background_review.py `_resolve_review_runtime`,
    the `return parent` at :352), so a session on a paid model would send the whole conversation to it. A pin that
    differs from the parent makes the fork `routed` (:353-363). That branch reads provider, model, base_url and api_key
    of the block and the request body of the provider (`providers.qwen4.extra_body`); it never reads the block's
    `extra_body`, so none is set (the thinking-off `worker` form cannot be applied here, unlike `curator`).
    """
    review = config["auxiliary"]["background_review"]  # type: ignore[index]
    assert review["enabled"] is True
    assert review["provider"] == "qwen4"
    assert review["model"] == "unsloth/qwen4-35b-a3b"
    for key in ("base_url", "api_key", "extra_body"):
        assert not review.get(key), f"{key} would be dead or would route the fork elsewhere"


# ---------------------------------------------------------------- Vendor models (FRE-1845)

# Provider key of config.yaml -> (key_env, host, the catalog keys of config/models.yaml that it serves).
_VENDORS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "vendor-anthropic": (
        "HERMES_ANTHROPIC_KEY",
        "api.anthropic.com",
        (
            "claude_sonnet",
            "claude_sonnet_5_6",
            "claude_opus_5_6",
            "claude_haiku_5_5",
        ),
    ),
    "vendor-openai": (
        "HERMES_OPENAI_KEY",
        "api.openai.com",
        ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-luna", "gpt-5.4-mini"),
    ),
    "vendor-scaleway": (
        "HERMES_SCALEWAY_KEY",
        "api.scaleway.ai",
        ("glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway"),
    ),
}

# The key variables that Hermes scans for these two vendors (PROVIDER_REGISTRY and OPTIONAL_ENV_VARS of the v1.0.3
# image, measured): any of them in a Hermes file turns on a built-in path (speech-to-text, credential pool, picker).
_BUILT_IN_KEY_NAMES = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "VOICE_TOOLS_OPENAI_KEY",
    }
)


def _names_in(text: str, names: frozenset[str]) -> set[str]:
    """The names that occur as whole words (HINDSIGHT_..._OPENAI_API_KEY is another name)."""
    return {n for n in names if re.search(rf"(?<![A-Z0-9_]){n}(?![A-Z0-9_])", text)}


def _catalog(key: str) -> dict[str, object]:
    entry = yaml.safe_load(_MODELS.read_text(encoding="utf-8"))["models"][key]
    assert isinstance(entry, dict)
    return entry


def _catalog_int(key: str, field: str) -> int:
    value = _catalog(key)[field]
    assert isinstance(value, int)
    return value


def test_the_three_vendor_providers_exist_with_their_own_key_names_and_no_discovery(
    config: dict[str, object],
) -> None:
    providers = config["providers"]
    assert isinstance(providers, dict)
    assert set(providers) == {"qwen4", *_VENDORS}
    key_envs = [providers[name]["key_env"] for name in _VENDORS]
    assert key_envs == [v[0] for v in _VENDORS.values()]
    assert len(set(key_envs)) == 3
    for name, (_, host, _) in _VENDORS.items():
        entry = providers[name]
        assert entry["discover_models"] is False, name
        assert entry["api"].split("/")[2] == host, name
        assert entry["api"].startswith("https://"), name
        assert isinstance(entry["context_length"], int) and entry["context_length"] >= 64000, name
        assert "api_key" not in entry, "a key never goes into the file"
    assert providers["vendor-anthropic"]["transport"] == "anthropic_messages"
    assert providers["vendor-anthropic"]["api"] == "https://api.anthropic.com"
    assert providers["vendor-openai"]["api"] == "https://api.openai.com/v1"
    assert "vendor-ovh" not in providers, "FRE-2049 removed the OVH provider"
    assert providers["vendor-scaleway"]["api"] == "https://api.scaleway.ai/v1"


def test_each_vendor_lists_exactly_the_ids_and_windows_of_the_seshat_catalog(
    config: dict[str, object],
) -> None:
    providers = config["providers"]
    assert isinstance(providers, dict)
    for name, (_, _, keys) in _VENDORS.items():
        wanted = {str(_catalog(k)["id"]): _catalog_int(k, "context_length") for k in keys}
        models = providers[name]["models"]
        assert {m: cfg["context_length"] for m, cfg in models.items()} == wanted, name
        assert providers[name]["default_model"] in wanted, "the default is one of the listed models"
        # The provider value backs a model with no entry of its own: the smallest window, never a larger one.
        assert providers[name]["context_length"] == min(wanted.values()), name


def test_the_output_caps_follow_the_catalog_where_hermes_can_carry_them(
    config: dict[str, object],
) -> None:
    """Hermes v1.0.3 reads `extra_body` per provider, not per model (agent/agent_init.py:181-212).

    Scaleway has two caps (16384 and 32768) and takes the lower one, because the
    provider refuses more than 16384 for glm-5.3. Anthropic gets max_tokens from Hermes' own table
    (agent/anthropic_adapter.py:126-144), which equals the catalog for the four models. OpenAI has different caps
    and no per-model place, so none is set (the project hard limit at the vendor bounds the cost).
    """
    providers = config["providers"]
    assert isinstance(providers, dict)
    scaleway_caps = [_catalog_int(k, "max_tokens") for k in _VENDORS["vendor-scaleway"][2]]
    assert providers["vendor-scaleway"]["extra_body"] == {"max_tokens": min(scaleway_caps)}
    assert "extra_body" not in providers["vendor-anthropic"]
    assert "extra_body" not in providers["vendor-openai"]


def test_the_scaleway_efforts_are_the_catalog_domains(config: dict[str, object]) -> None:
    """A level outside the domain gets a 400 from the vendor. Hermes clamps a request to the declared set."""
    providers = config["providers"]
    assert isinstance(providers, dict)
    for provider, key in (
        ("vendor-scaleway", "glm-5.3-scaleway"),
        ("vendor-scaleway", "deepseek-v4.1-flash-scaleway"),
    ):
        entry = _catalog(key)
        declared = providers[provider]["models"][entry["id"]]["reasoning_efforts"]
        domain = entry["reasoning_effort_domain"]
        assert isinstance(domain, list)
        assert set(declared) == set(domain), key


def test_the_two_scaleway_models_default_to_low_effort_through_reasoning_overrides(
    config: dict[str, object],
) -> None:
    """Review A1 of FRE-1845: the two Scaleway models default to `low`.

    An unset effort is `medium` for a custom provider. Since FRE-2044 glm-5.3 declares [low, high, max], so the clamp gives `low` for it
    (FRE-2049 measured this); the override keeps `low` explicit. FRE-1699 saw reasoning eat the 16,384 cap. `agent.reasoning_overrides` is read first on every surface
    (hermes_constants.resolve_reasoning_config). The wire level is measured by check-bump.py check 16 in the image.
    """
    agent = config["agent"]
    assert isinstance(agent, dict)
    overrides = agent["reasoning_overrides"]
    assert overrides == {"glm-5.3": "low", "deepseek-v4.1-flash-1214": "low"}
    providers = config["providers"]
    assert isinstance(providers, dict)
    scaleway = providers["vendor-scaleway"]
    assert scaleway["extra_body"] == {"max_tokens": 16384}
    for model, level in overrides.items():
        assert level in scaleway["models"][model]["reasoning_efforts"], model
    # Every other vendor model keeps the provider default: no override names it.
    others = {m for n, p in providers.items() if n.startswith("vendor-") for m in p["models"]}
    assert set(overrides) <= others


def test_the_anthropic_default_model_is_haiku_5_5_and_check_bump_measures_its_wire(
    config: dict[str, object],
) -> None:
    """FRE-2049 (owner, 2027-01-02): the default Anthropic model is Haiku 5.5, not Haiku 4.5.

    Haiku 5.5 takes adaptive thinking with an effort and no sampling field. Hermes sends the effort `medium` when none is set;
    that is also the catalog default mode. check-bump.py check 16 measures it in the image, with a Haiku before 5.5 as the control.
    """
    providers = config["providers"]
    assert isinstance(providers, dict)
    anthropic = providers["vendor-anthropic"]
    assert anthropic["default_model"] == "claude-haiku-5-5"
    assert set(anthropic["models"]) == {
        "claude-sonnet-5",
        "claude-sonnet-5-6",
        "claude-opus-5-6",
        "claude-haiku-5-5",
    }
    assert "reasoning_overrides" not in str(anthropic)
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    assert "build_anthropic_kwargs" in bump
    assert "adaptive thinking with effort medium and no sampling field" in bump


def test_fre2049_hermes_has_no_ovh_provider_no_ovh_key_and_no_ovh_host_of_its_own(
    config: dict[str, object], tmp_path: Path
) -> None:
    """FRE-2049: Hermes follows the Seshat list. The OVH host stays on the Hindsight list only."""
    providers = config["providers"]
    assert isinstance(providers, dict)
    assert "vendor-ovh" not in providers
    assert "Qwen3.8-27B" not in str(config)
    for name in ("config.yaml", "docker-compose.yml", "write-env.sh", "check-bump.py"):
        assert "HERMES_OVH_KEY" not in (_HERMES / name).read_text(encoding="utf-8"), name
    proc, out = _run_script(
        tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    )
    assert proc.returncode == 0, proc.stderr
    assert "HERMES_OVH_KEY" not in _values(out)
    hosts = [ln for ln in _squid() if ln.startswith("acl hermes_hosts ")]
    assert len(hosts) == 1 and "ovh.net" not in hosts[0]
    hindsight = [ln for ln in _squid() if ln.startswith("acl hindsight_hosts ")]
    assert len(hindsight) == 1
    assert hindsight[0].split().count("oai.endpoints.kepler.ai.cloud.ovh.net") == 1


def test_speech_to_text_is_off_and_cron_is_pinned_to_qwen4(config: dict[str, object]) -> None:
    """FRE-1845. `stt.enabled` defaults to true and detects a provider (config_defaults.py:1138-1145)."""
    assert config["stt"] == {"enabled": False}
    cron = config["cron"]
    assert isinstance(cron, dict)
    assert cron["model"] == "unsloth/qwen4-35b-a3b"
    assert cron["model_provider"] == "qwen4"
    assert cron["model"] == config["model"]["default"]  # type: ignore[index]
    assert cron["model_provider"] == config["model"]["provider"]  # type: ignore[index]


def test_no_hermes_file_and_no_rendered_env_names_a_key_variable_that_hermes_scans(
    tmp_path: Path,
) -> None:
    """AC1 of FRE-1845. The files may not name them, comments included, and the written env file may not either."""
    for name in ("config.yaml", "docker-compose.yml", "write-env.sh", "managed-config.yaml"):
        found = _names_in((_HERMES / name).read_text(encoding="utf-8"), _BUILT_IN_KEY_NAMES)
        assert not found, f"{name} names {sorted(found)}"
    proc, out = _run_script(
        tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    )
    assert proc.returncode == 0, proc.stderr
    assert not _names_in(out.read_text(encoding="utf-8"), _BUILT_IN_KEY_NAMES)


def test_seeded_negative_the_name_scan_finds_a_built_in_name_and_skips_a_longer_name() -> None:
    """The scan above must be able to fail, and must not flag a name that only contains one (Hindsight's)."""
    assert _names_in("  - ANTHROPIC_API_KEY=x\n", _BUILT_IN_KEY_NAMES) == {"ANTHROPIC_API_KEY"}
    assert _names_in("# `OPENAI_API_KEY` would turn on Whisper", _BUILT_IN_KEY_NAMES) == {
        "OPENAI_API_KEY"
    }
    assert not _names_in("HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY", _BUILT_IN_KEY_NAMES)


def test_the_key_names_of_config_yaml_are_the_names_that_the_script_writes(
    tmp_path: Path, config: dict[str, object]
) -> None:
    proc, out = _run_script(
        tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    )
    assert proc.returncode == 0, proc.stderr
    providers = config["providers"]
    assert isinstance(providers, dict)
    for name in _VENDORS:
        assert providers[name]["key_env"] in _values(out), name


def test_the_script_reads_the_three_pass_entries_by_their_exact_names() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    for entry in _VENDOR_ENTRIES:
        assert f'pass_value {entry})"' in text, entry
    for wrong in ("hermes/SCALEWAY-SECRET-KEY", "hermes/scaleway-api-key", "hermes/OVH_API_KEY"):
        assert wrong not in text, f"{wrong}: the entries keep their own mixed spelling"
    assert "pass_value hermes/OVH-API-KEY" not in text, (
        "FRE-2049: the OVH entry is no longer read here"
    )


def test_check_bump_refuses_passthrough_for_the_three_vendor_key_names() -> None:
    """AC4 of FRE-1845. The run in the image is README, "Hermes version bump"; this pins its input."""
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    block = bump[
        bump.index("FAKE_SECRET_NAMES = [") : bump.index("]", bump.index("FAKE_SECRET_NAMES = ["))
        + 1
    ]
    exec(block, ns)  # noqa: S102 - a literal list from a file of this repository
    names = ns["FAKE_SECRET_NAMES"]
    assert isinstance(names, list)
    assert {v[0] for v in _VENDORS.values()} <= set(names)
    # Review B5: a second control, a key-like name that no `key_env` names, must be accepted.
    control = re.search(r'CONTROL_KEY_LIKE_NAME = "([A-Z_]+)"', bump)
    assert control is not None
    assert control.group(1) == "HERMES_PROBE_KEY"
    assert control.group(1) not in names
    assert control.group(1) not in {v[0] for v in _VENDORS.values()}
    assert "register_env_passthrough([CONTROL_KEY_LIKE_NAME]) == []" in bump
    # Review B5: every dict under `auxiliary` must be on qwen4 after the merge, with a seeded negative.
    assert 'AUX_PIN_PROVIDER = "qwen4"' in bump
    assert 'unpinned_auxiliary(cfg.get("auxiliary"))' in bump
    assert "seeded negative: a new task block on auto is found" in bump


def test_check_bump_unpinned_auxiliary_finds_a_block_that_is_not_on_qwen4() -> None:
    """Review B5 of FRE-1845. The function runs here with plain dicts (it imports nothing from Hermes)."""
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    start = bump.index("def unpinned_auxiliary(")
    end = bump.index("\ndef main()", start)
    ns: dict[str, object] = {"AUX_PIN_PROVIDER": "qwen4"}
    exec(bump[start:end], ns)  # noqa: S102 - a function of a file of this repository
    fn = ns["unpinned_auxiliary"]
    assert callable(fn)
    pinned = {"a": {"provider": "qwen4", "model": "m"}, "free_only": True}
    assert fn(pinned) == []
    assert fn({**pinned, "new_task": {"provider": "auto"}, "other": {}}) == ["new_task", "other"]
    assert fn("auto") == ["<auxiliary is not a mapping>"]


# A small model of the http_access rules of squid.conf, to check the expectations of egress-check.py against the
# file itself. The check runs live from throwaway containers (README); this keeps the two from drifting.
def _squid_decision(source_is_hindsight: bool, host: str, port: int) -> str:
    acls: dict[str, tuple[str, list[str]]] = {"all": ("all", [])}
    rules: list[tuple[str, list[str]]] = []
    for line in _squid():
        parts = line.split()
        if parts[0] == "acl":
            args = [a for a in parts[3:] if a != "-n"]
            acls[parts[1]] = (parts[2], args)
        elif parts[0] == "http_access":
            rules.append((parts[1], parts[2:]))

    def matches(name: str) -> bool:
        negate = name.startswith("!")
        kind, args = acls[name.lstrip("!")]
        if kind == "method":
            hit = True  # the check sends CONNECT
        elif kind == "port":
            hit = port == int(args[0])
        elif kind == "dstdom_regex":
            hit = any(re.search(a, host, re.I) for a in args if not a.startswith("-"))
        elif kind == "dstdomain":
            hit = host in args
        elif kind == "src":
            hit = source_is_hindsight
        elif kind == "all":
            hit = True
        else:
            raise AssertionError(kind)
        return hit != negate

    for action, names in rules:
        if all(matches(n) for n in names):
            return action
    raise AssertionError("no rule matched")


def _egress_check_module() -> object:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "hermes_egress_check_fre1845", _HERMES / "hindsight" / "egress-check.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_egress_check_fre1845"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("source", ["hermes", "hindsight"])
def test_every_expectation_of_the_egress_check_is_what_squid_conf_decides(source: str) -> None:
    mod = _egress_check_module()
    pairs = mod.expectations(source)  # type: ignore[attr-defined]
    hosts = {p[0].rsplit(":", 1)[0] for p in pairs}
    assert set(_HERMES_HOSTS.split()) <= hosts, "every Hermes host has a CONNECT line"
    for target, expected in pairs:
        host, port = target.rsplit(":", 1)
        decision = _squid_decision(source == "hindsight", host, int(port))
        assert (decision, expected) in (("allow", "200"), ("deny", "403")), (
            source,
            target,
            decision,
            expected,
        )


def test_hermes_may_reach_the_three_vendor_hosts_and_hindsight_still_gets_its_two_and_nothing_else() -> (
    None
):
    new = (
        "api.anthropic.com",
        "api.openai.com",
        "api.scaleway.ai",
    )
    for host in new:
        assert _squid_decision(False, host, 443) == "allow", host
        assert _squid_decision(False, host, 8443) == "deny", host
    # FRE-2049: the OVH host left the Hermes list. Hindsight keeps it (its embedder).
    assert _squid_decision(False, "oai.endpoints.kepler.ai.cloud.ovh.net", 443) == "deny"
    for host in (
        "api.anthropic.com",
        "api.openai.com",
        "api.scaleway.ai",
        "api.exa.ai",
        "mcp.context7.com",
    ):
        assert _squid_decision(True, host, 443) == "deny", f"Hindsight reaches {host}"
    for host in ("oai.endpoints.kepler.ai.cloud.ovh.net", "api.voyageai.com"):
        assert _squid_decision(True, host, 443) == "allow", host
    assert _squid_decision(False, "api.voyageai.com", 443) == "deny", "Hermes gets no reranker host"
    assert _squid_decision(False, "api.openai.com.example.test", 443) == "deny"
    assert _squid_decision(False, "203.0.113.5", 443) == "deny"


def test_the_curator_runs_its_deterministic_prune_and_never_its_model_merge_pass(
    config: dict[str, object],
) -> None:
    """Both curator keys are explicit (FRE-1853).

    `curator.consolidate` (agent/curator.py `get_consolidate`) is False by default, and the default of
    `curator.enabled` is True. Both are written out, so a Hermes default change cannot move them.
    """
    curator = config["curator"]
    assert isinstance(curator, dict)
    assert curator["enabled"] is True
    assert curator["consolidate"] is False


def test_every_memory_file_write_waits_for_the_owner(config: dict[str, object]) -> None:
    """FRE-1853. `memory.write_approval` (hermes_cli/config_defaults.py, approval/write_approval.py)."""
    memory = config["memory"]
    assert isinstance(memory, dict)
    assert memory["write_approval"] is True
    assert memory["provider"] == "hindsight"  # FRE-1856: the memory trial; the overlay pins it too


def test_each_learning_loop_key_cites_the_source_file_that_reads_it() -> None:
    """AC-2: the comments name the v1.0.3 file for each key, as the older comments do."""
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    for source in (
        "agent/background_review.py",
        "agent/title_generator.py",
        "agent/auxiliary_client.py",
        "agent/curator.py",
        "approval/write_approval.py",
        "hermes_cli/config_defaults.py",
    ):
        assert source in text, source


def test_the_runbook_describes_the_learning_loops_and_the_approval_commands() -> None:
    """AC-4: what each loop does, when it calls the model, how the owner approves or rejects."""
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    assert "## Learning loops (FRE-1853)" in readme
    section = readme.split("## Learning loops (FRE-1853)")[1].split("\n## ")[0]
    for needle in (
        "Background review",
        "Session titles",
        "Curator",
        "/memory pending",
        "/memory approve",
        "/memory reject",
        "/skills pending",
        "/skills diff",
        "/skills approve",
        "/skills reject",
        "Signal",
        "Webapp",
        "memory.nudge_interval",
        "skills.creation_nudge_interval",
        "curator.consolidate",
        "host_feature_enabled",
        "safe_worker_enabled",
        'reasoning_effort: "none"',
        "pending/memory",
    ):
        assert needle in section, needle


def test_the_toolset_block_holds_no_tool_that_runs_in_the_hermes_process(
    config: dict[str, object],
) -> None:
    toolsets = set(config["platform_toolsets"]["signal"])  # type: ignore[index]
    assert toolsets == {
        "web",
        "terminal",
        "file",
        "memory",
        "session_search",
        "skills",
        "todo",
        "cronjob",
        "clarify",
    }
    for forbidden in (
        "browser",
        "code_execution",
        "delegation",
        "kanban",
        "computer_use",
        "vision",
    ):
        assert forbidden not in toolsets


# Every toolset that the v1.0.3 image registers a tool for (measured in the image with
# tools.registry, 2026-12-13). This is a constant. The test below checks config.yaml against it, so it
# catches an edit of config.yaml. It can NOT see a new Hermes version. On a version bump, run
# docker/hermes/check-bump.py in the new image (README, "Hermes version bump"): it reads the registry
# of that image. Then update this constant to the new listing.
_V103_TOOLSETS = {
    "a2a", "browser", "browser-cdp", "browser-use", "catalog", "clarify", "code_execution",
    "computer_use", "connections", "cronjob", "delegation", "desktop_ui", "discord", "discord_admin",
    "file", "image_gen", "kanban", "memory", "onboarding", "project", "session_search", "skills",
    "terminal", "todo", "tts", "video", "video_gen", "vision", "web", "x_search",
}  # fmt: skip


def test_a_scheduled_job_cannot_reach_a_tool_that_runs_in_the_hermes_process(
    config: dict[str, object],
) -> None:
    """A cron run uses the platform `cron`, and the model names its toolsets per job. Two controls hold it."""
    platforms = config["platform_toolsets"]
    assert isinstance(platforms, dict)
    cron = set(platforms["cron"])
    signal = set(platforms["signal"])
    agent = config["agent"]
    assert isinstance(agent, dict)
    disabled = set(agent["disabled_toolsets"])
    assert cron, (
        "without a cron list Hermes applies the bundle hermes-cron (browser_exec, execute_code, ...)"
    )
    assert cron <= signal, "a cron run gets nothing that the Signal platform lacks"
    assert "cronjob" not in cron and "clarify" not in cron
    allowed = signal  # the toolsets that the model may use in the sandbox or through MCP
    assert disabled.isdisjoint(allowed)
    unclassified = sorted(_V103_TOOLSETS - allowed - disabled)
    assert allowed | disabled == _V103_TOOLSETS, (
        f"toolsets that are neither allowed nor denied: {unclassified}"
    )
    for runs_in_the_process in (
        "browser",
        "browser-use",
        "code_execution",
        "delegation",
        "computer_use",
    ):
        assert runs_in_the_process in disabled


def test_every_skill_write_waits_for_the_owner(config: dict[str, object]) -> None:
    skills = config["skills"]
    assert isinstance(skills, dict)
    assert skills["write_approval"] is True
    assert skills["inline_shell"] is False


def _non_comment_lines(path: Path) -> list[str]:
    """Return the lines of a file that are not comment lines."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [ln for ln in lines if not ln.strip().startswith("#")]


def test_the_config_has_no_linear_mcp_server_and_no_linear_text(config: dict[str, object]) -> None:
    """Owner decision, 2026-12-13: "Don't give Hermes linear for now." Linear is absent."""
    servers = config["mcp_servers"]
    assert isinstance(servers, dict)
    assert "linear" not in servers
    assert "linear" not in yaml.safe_dump(config).lower()
    assert not [ln for ln in _non_comment_lines(_HERMES / "config.yaml") if "linear" in ln.lower()]


def test_nothing_in_the_hermes_files_reads_or_passes_a_linear_key() -> None:
    for name in ("write-env.sh", "docker-compose.yml", "check-bump.py", "squid.conf", "SOUL.md"):
        lines = _non_comment_lines(_HERMES / name)
        assert not [ln for ln in lines if "linear" in ln.lower()], name


def test_the_soul_file_gives_no_linear_rule() -> None:
    soul = (_HERMES / "SOUL.md").read_text(encoding="utf-8")
    assert "linear" not in soul.lower()


def test_the_sandbox_has_no_network_one_host_folder_and_a_pinned_image(
    config: dict[str, object],
) -> None:
    term = config["terminal"]
    assert isinstance(term, dict)
    assert term["backend"] == "docker"
    assert term["docker_network"] is False
    assert _QUALIFIED_IMAGE.fullmatch(term["docker_image"]), "a registry part is required"
    assert term["docker_mount_cwd_to_workspace"] is False
    assert term["docker_volumes"] == _ALLOWED_VOLUMES
    for key in ("docker_forward_env", "env_passthrough"):
        assert term[key] == [], key
    assert term["docker_env"] == {}


# The only two volumes of a sandbox (FRE-1848): the scratch volume, and the output folder, the one host path. Hermes
# translates `/output/x` through the second entry, so the Webapp and Signal can read what the model writes there.
_ALLOWED_VOLUMES = ["seshat_hermes_scratch:/workspace", "/opt/data/output:/output"]


def _volume_problems(specs: list[str]) -> list[str]:
    """What is wrong with the sandbox volume list: anything but exactly the two volumes above."""
    problems = []
    for spec in specs:
        if spec not in _ALLOWED_VOLUMES:
            source = spec.split(":", 1)[0]
            kind = "a host path" if source.startswith(("/", "~", ".")) else "a volume"
            problems.append(f"{kind} that is not allowed: {spec}")
    for allowed in _ALLOWED_VOLUMES:
        if specs.count(allowed) != 1:
            problems.append(f"{allowed} must be listed exactly once")
    return problems


def test_the_sandbox_cannot_mount_a_hermes_volume_or_a_host_path(config: dict[str, object]) -> None:
    """Exactly `/opt/data/output:/output` is allowed as a host path, and with no option: no `:rw`, no other target."""
    assert _volume_problems(config["terminal"]["docker_volumes"]) == []  # type: ignore[index]


def test_seeded_negative_the_volume_check_flags_a_second_host_path_a_hermes_volume_and_a_wider_mount() -> (
    None
):
    good = list(_ALLOWED_VOLUMES)
    assert _volume_problems(good) == []  # the control: the check passes on the good list
    for bad in (
        "/opt/data:/data",  # the Hermes data on the host
        "/opt/data/output/..:/x",
        "/var/run/docker.sock:/var/run/docker.sock",
        "/run/hermes-podman:/run/hermes-podman",
        "/opt/seshat:/repo:ro",
        "~/.ssh:/root/.ssh",
        "/opt/data/output:/output:ro",  # the exact spec only: an option changes what the sandbox can do
        "/opt/data/output:/elsewhere",
        "hermes_hermes_data:/data",  # the Hermes data volume
        "hermes_data:/data",
    ):
        problems = _volume_problems([*good, bad])
        assert len(problems) == 1 and bad in problems[0], bad
    assert _volume_problems(good[:1]) == ["/opt/data/output:/output must be listed exactly once"]
    assert _volume_problems([*good, good[1]]) == [
        "/opt/data/output:/output must be listed exactly once"
    ]


def test_a_sandbox_writes_only_to_size_limited_places(
    config: dict[str, object], hermes: dict[str, object]
) -> None:
    """Disk bound: the host disk is ext4, so Hermes' `container_disk` quota does nothing there."""
    term = config["terminal"]
    assert isinstance(term, dict)
    # No writable layer. Hermes puts the extra args last (docker.py:772).
    extra = term["docker_extra_args"]
    assert extra[0] == "--read-only"
    # The limits are repeated (FRE-1841): when Hermes' probe fails it drops its own, and ours then fail the start.
    assert extra[1:] == [
        "--cpus", str(term["container_cpu"]),
        "--memory", f"{term['container_memory']}m",
        "--pids-limit", "2048",
    ]  # fmt: skip
    # 0 also skips the probe that creates the unpinned image hello-world (docker.py:859-861).
    assert term["container_disk"] == 0
    # The cgroup limit caps the sum of every tmpfs of the sandbox at 1 GB.
    assert term["container_memory"] == 1024
    # /workspace is a tmpfs volume with a size, not a directory on the host disk.
    volumes = hermes["volumes"]
    assert isinstance(volumes, dict)
    scratch = volumes["hermes_scratch"]
    assert scratch["driver"] == "local"
    opts = scratch["driver_opts"]
    assert opts["type"] == "tmpfs" and opts["device"] == "tmpfs"
    options = dict(item.partition("=")[::2] for item in opts["o"].split(","))
    assert re.fullmatch(r"[1-9][0-9]*m", options["size"]), "a size in MB is required"
    # Below the sandbox memory limit, so a write loop gets a clean ENOSPC and not an OOM kill.
    assert int(options["size"][:-1]) < term["container_memory"]
    # Scheduled jobs run one at a time (the default is unbounded): each has its own sandbox.
    assert config["cron"]["max_parallel_jobs"] == 1  # type: ignore[index]
    assert options["mode"] == "1777"
    # Compose creates only a volume that a service mounts. If no service did, the first sandbox would
    # auto-create a plain volume by that name on the host disk, with no size.
    services = hermes["services"]
    assert isinstance(services, dict)
    mounted = [v for svc in services.values() for v in svc.get("volumes", [])]
    assert any(v.get("source") == "hermes_scratch" for v in mounted if isinstance(v, dict))


def test_the_runbook_has_a_version_bump_step_with_the_check_script() -> None:
    """The toolset list in this file is a constant: a Hermes bump needs the check in the new image."""
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    assert "## Hermes version bump" in readme
    assert "check-bump.py" in readme and "_V103_TOOLSETS" in readme
    assert (_HERMES / "check-bump.py").is_file()
    assert "## Disk bound" in readme


def test_the_scratch_volume_name_matches_the_compose_volume(hermes: dict[str, object]) -> None:
    volumes = hermes["volumes"]
    assert isinstance(volumes, dict)
    assert volumes["hermes_scratch"]["name"] == "seshat_hermes_scratch"
    # The other two volumes keep the project prefix, so a test project cannot delete their data.
    for key in ("hermes_data", "hermes_signal_data"):
        assert volumes[key]["name"] == f"hermes_{key}", key


def test_approvals_are_manual_with_the_deny_rules_in_place(config: dict[str, object]) -> None:
    approvals = config["approvals"]
    assert isinstance(approvals, dict)
    assert approvals["mode"] == "manual"
    deny = approvals["deny"]
    for needed in ("*docker.sock*", "docker *", "*mkfs*", "rm -rf /", "*| sh", "*|bash"):
        assert needed in deny, needed
    for key in ("cron_mode", "single_query_mode", "unattended_mode"):
        assert approvals[key] == "deny", key


def test_web_uses_exa_alone_with_no_keyless_fallback(config: dict[str, object]) -> None:
    web = config["web"]
    assert isinstance(web, dict)
    assert web["search_backend"] == "exa"
    assert web["extract_backend"] == "exa"
    assert web["keyless_fallback"] is False
    assert web["keyless_rescue"] is False


def test_only_context7_is_configured_as_an_mcp_server(config: dict[str, object]) -> None:
    servers = config["mcp_servers"]
    assert isinstance(servers, dict)
    assert set(servers) == {"context7"}
    hosts = {re.match(r"https://([^/]+)/", s["url"]).group(1) for s in servers.values()}  # type: ignore[union-attr]
    assert hosts == {"mcp.context7.com"}
    assert "headers" not in servers["context7"]


def test_every_host_that_the_config_names_is_on_the_proxy_list_or_internal(
    config: dict[str, object],
) -> None:
    squid = "\n".join(_squid())
    text = yaml.safe_dump(config)
    for host in re.findall(r"https?://([a-z0-9.-]+)", text):
        assert host in {"caddy"} or host in squid, host


def test_the_features_that_need_another_vendor_or_a_host_process_are_off(
    config: dict[str, object],
) -> None:
    assert config["auth"]["adopt_external_logins"] is False  # type: ignore[index]
    assert config["telemetry"]["shared_metrics"] == {"enabled": False, "send": False}  # type: ignore[index]
    assert config["updates"]["check"] is False  # type: ignore[index]
    assert config["model_catalog"]["enabled"] is False  # type: ignore[index]
    assert config["kanban"]["dispatch_in_gateway"] is False  # type: ignore[index]
    assert config["skills"]["inline_shell"] is False  # type: ignore[index]
    assert config["security"]["allow_lazy_installs"] is False  # type: ignore[index]
    assert config["security"]["allow_private_urls"] is False  # type: ignore[index]
    assert config["tools"]["connectors"]["enabled"] is False  # type: ignore[index]
    assert config["unauthorized_dm_behavior"] == "ignore"
    assert config["quick_commands"] == {}
    # FRE-1854: the only hooks are the two usage hooks of the shipper, and an unlisted hook is never accepted.
    command = "/opt/hermes/.venv/bin/python -I -S /opt/usage-hook.py"
    assert config["hooks"] == {
        "post_api_request": [{"command": command, "timeout": 2}],
        "post_auxiliary_call": [{"command": command, "timeout": 2}],
    }
    assert config["hooks_auto_accept"] is False


def test_the_images_are_pinned_by_digest_or_checksum() -> None:
    hermes = (_HERMES / "Dockerfile.hermes").read_text(encoding="utf-8")
    assert re.search(r"^FROM nousresearch/hermes-agent:v1\.0\.3@sha256:[0-9a-f]{64}$", hermes, re.M)
    assert "--require-hashes" in hermes
    exa = (_HERMES / "requirements-exa.txt").read_text(encoding="utf-8")
    assert re.search(r"^exa-py==\d+\.\d+\.\d+ \\$", exa, re.M)
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", exa)) >= 1
    signal = (_HERMES / "Dockerfile.signal-cli").read_text(encoding="utf-8")
    assert re.search(r"[0-9a-f]{64}", signal), "the signal-cli tarball needs a SHA-256 check"
    assert "sha256sum" in signal
    proxy = (_HERMES / "Dockerfile.proxy").read_text(encoding="utf-8")
    assert re.search(r"^FROM \S+@sha256:[0-9a-f]{64}$", proxy, re.M)


# ---------------------------------------------------------------- Secrets script (fake inputs only)


def _fake_pass(tmp_path: Path, entries: dict[str, str]) -> Path:
    script = tmp_path / "fake-pass"
    cases = "\n".join(f'  "{k}") printf "%s\\n" \'{v}\' ;;' for k, v in entries.items())
    script.write_text(
        f'#!/usr/bin/env bash\n[ "$1" = show ] || exit 2\ncase "$2" in\n{cases}\n  *) exit 1 ;;\nesac\n',
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


# The Webapp sign-in values that the script requires (FRE-1842). Fake. tests/scripts/test_hermes_webapp.py
# tests them in depth; here they only let the Signal tests reach their own checks.
_WEBAPP_ENTRIES = {
    "hermes/webapp-username": "owner",
    "hermes/webapp-password-hash": "scrypt$16384$8$1$c2FsdA==$ZGs=",
    "hermes/webapp-secret": "a" * 64,
}
_WEBAPP_HOST_LINE = "HERMES_WEB_HOST=hermes.scratch.test\n"


def _run_script(
    tmp_path: Path,
    *,
    source: str,
    entries: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    src = tmp_path / "seshat.env"
    src.write_text(source.rstrip("\n") + "\n" + _WEBAPP_HOST_LINE, encoding="utf-8")
    out = tmp_path / "out" / ".env.hermes"
    out.parent.mkdir()
    fake = _fake_pass(
        tmp_path,
        {
            **_WEBAPP_ENTRIES,
            **(
                entries
                if entries is not None
                else {"hermes/signal-number": _BOT, "hermes/owner-number": _OWNER}
            ),
        },
    )
    env = {
        **os.environ,
        "PASS_BIN": str(fake),
        "SESHAT_ENV_FILE": str(src),
        "HERMES_ENV_FILE": str(out),
    }
    proc = subprocess.run(
        ["bash", str(_SCRIPT)], capture_output=True, text=True, env=env, check=False
    )
    return proc, out


_GOOD_SOURCE = (
    '# comment\nAGENT_EXA_API_KEY=exa-fake-1\nexport AGENT_BRAVE_API_KEY="brave-fake-2"\n'
    "OTHER_SECRET=must-not-appear\n"
)


# The three vendor keys (FRE-1845, FRE-2049): the `pass` entries keep their own spelling, the variables do not.
_VENDOR_ENTRIES = {
    "hermes/ANTHROPIC-API-KEY": "ant-fake-1",
    "hermes/OPENAI-API-KEY": "oai-fake-2",
    "hermes/SCALEWAY_SECRET_KEY": "scw-fake-4",
}
_VENDOR_VARIABLES = {
    "HERMES_ANTHROPIC_KEY": "'ant-fake-1'",
    "HERMES_OPENAI_KEY": "'oai-fake-2'",
    "HERMES_SCALEWAY_KEY": "'scw-fake-4'",
}
_BASE_ENTRIES = {"hermes/signal-number": _BOT, "hermes/owner-number": _OWNER}


def test_the_script_writes_a_600_file_with_the_signal_search_webapp_and_vendor_variables(
    tmp_path: Path,
) -> None:
    proc, out = _run_script(
        tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    )
    assert proc.returncode == 0, proc.stderr
    assert "11 variables" in proc.stdout
    assert proc.stderr == "", "no warning when all three entries exist"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    values = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    assert values == {
        "SIGNAL_ACCOUNT": f"'{_BOT}'",
        "SIGNAL_ALLOWED_USERS": f"'{_OWNER}'",
        "EXA_API_KEY": "'exa-fake-1'",
        "BRAVE_SEARCH_API_KEY": "'brave-fake-2'",
        "HERMES_WEBAPP_PUBLIC_URL": "'https://hermes.scratch.test'",
        "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "'owner'",
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH": f"'{_WEBAPP_ENTRIES['hermes/webapp-password-hash']}'",
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET": f"'{_WEBAPP_ENTRIES['hermes/webapp-secret']}'",
        **_VENDOR_VARIABLES,
    }
    assert "must-not-appear" not in out.read_text(encoding="utf-8")


def test_the_script_never_writes_a_built_in_key_name_and_never_prints_a_vendor_value(
    tmp_path: Path,
) -> None:
    """AC1 of FRE-1845. Hermes scans ANTHROPIC_API_KEY and OPENAI_API_KEY (speech-to-text, credential pool)."""
    proc, out = _run_script(
        tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    )
    assert proc.returncode == 0, proc.stderr
    names = set(_values(out))
    assert not names & _BUILT_IN_KEY_NAMES
    shown = proc.stdout + proc.stderr
    for value in _VENDOR_ENTRIES.values():
        assert value not in shown, "a vendor value reached the terminal"


def test_a_missing_vendor_entry_gives_a_warning_by_name_and_no_line_and_the_script_goes_on(
    tmp_path: Path,
) -> None:
    entries = {**_BASE_ENTRIES, **_VENDOR_ENTRIES}
    del entries["hermes/SCALEWAY_SECRET_KEY"]
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE, entries=entries)
    assert proc.returncode == 0, proc.stderr
    assert "pass hermes/SCALEWAY_SECRET_KEY is missing or empty" in proc.stderr
    assert "HERMES_SCALEWAY_KEY is not written" in proc.stderr
    assert "ant-fake-1" not in proc.stderr
    values = _values(out)
    assert "HERMES_SCALEWAY_KEY" not in values
    assert values["HERMES_OPENAI_KEY"] == "'oai-fake-2'"
    assert "10 variables" in proc.stdout


def test_a_vendor_value_with_a_single_quote_stops_the_script_and_names_the_entry_only(
    tmp_path: Path,
) -> None:
    entries = {**_BASE_ENTRIES, **_VENDOR_ENTRIES, "hermes/OPENAI-API-KEY": "oai-fake'\\''2"}
    proc, _ = _run_script(tmp_path, source=_GOOD_SOURCE, entries=entries)
    assert proc.returncode == 1
    assert "pass hermes/OPENAI-API-KEY contains a single quote" in proc.stderr
    assert "oai-fake" not in proc.stderr


@pytest.mark.parametrize(
    "bad", ["scw fake 3", "scw\\fake", 'scw"fake', "scw$fake", "scw#fake", "scw;fake"]
)
def test_a_vendor_value_that_is_not_one_plain_token_stops_the_script_and_names_the_entry_only(
    tmp_path: Path, bad: str
) -> None:
    """Review B7 of FRE-1845. A damaged paste (space, backslash, quote, `$`) is refused, and the message holds no value."""
    entries = {**_BASE_ENTRIES, **_VENDOR_ENTRIES, "hermes/SCALEWAY_SECRET_KEY": bad}
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE, entries=entries)
    assert proc.returncode == 1
    assert "pass hermes/SCALEWAY_SECRET_KEY is not one plain token" in proc.stderr
    assert bad not in proc.stderr
    assert "fake" not in proc.stderr
    assert not out.exists() or "HERMES_SCALEWAY_KEY" not in out.read_text(encoding="utf-8")


def test_real_key_shapes_pass_the_vendor_shape_check(tmp_path: Path) -> None:
    """Review B7. Keys use letters, digits and `-`, `_`, `.`, `~`, `+`, `/`, `=` (JWT-like, base64, UUID)."""
    good = {
        "hermes/ANTHROPIC-API-KEY": "sk-ant-api03-AbC_dEf-123",
        "hermes/OPENAI-API-KEY": "sk-proj-AbC_dEf-123",
        "hermes/SCALEWAY_SECRET_KEY": "12345678-aaaa-bbbb-cccc-1234567890ab",
    }
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE, entries={**_BASE_ENTRIES, **good})
    assert proc.returncode == 0, proc.stderr
    assert "HERMES_SCALEWAY_KEY='12345678-aaaa-bbbb-cccc-1234567890ab'" in out.read_text(
        encoding="utf-8"
    )


def test_the_docs_of_fre_1845_review_say_what_the_source_says() -> None:
    """Review B3, B4, B6 and B8 of FRE-1845: the texts must agree with the source and with each other."""
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    # B3: the model cannot pin a cron job to a paid provider; only a person can.
    assert "_HANDLER_FORWARDED_ARGS" in readme
    assert "tools/cronjob_tools.py:1283-1290" in readme
    assert "takes `model` and `provider` per job" not in readme
    assert "still runs on that vendor" not in readme
    assert "_HANDLER_FORWARDED_ARGS" in (_HERMES / "config.yaml").read_text(encoding="utf-8")
    # B4 (changed by FRE-2049): the OVH key is the Hindsight key only; Hermes has none, said the same way everywhere.
    squid = (_HERMES / "squid.conf").read_text(encoding="utf-8")
    env_example = (_HERMES / "hindsight" / "env.example").read_text(encoding="utf-8")
    assert "Hermes has no OVH model provider and no OVH key" in squid
    assert "with its own key" not in squid
    assert "hermes/OVH-API-KEY" in env_example
    assert "no OVH model provider" in env_example
    assert "HERMES_OVH_KEY" not in env_example
    assert "The owner creates the OVH key and the Voyage key for Hermes" not in readme
    # B6: a count inside the container, a fixed string, the value never on a command line.
    assert "compare by hash" not in readme
    assert 'grep -cF -f <(printf "%s\\n" "${!v}")' in readme
    assert "printenv" not in readme.split("No Hermes log file holds a key value")[1][:1500]
    # B8: the probe is a file of this folder, and the README names it.
    assert (_HERMES / "picker-probe.py").is_file()
    assert "The probe is in the PR" not in readme
    assert "`picker-probe.py`" in readme


def test_the_script_writes_no_linear_variable_even_when_the_source_has_a_linear_key(
    tmp_path: Path,
) -> None:
    """Owner decision, 2026-12-13: Hermes gets no Linear key. A key in Seshat's .env is ignored."""
    source = _GOOD_SOURCE + "AGENT_LINEAR_API_KEY='linear-fake-3'\n"
    proc, out = _run_script(tmp_path, source=source)
    assert proc.returncode == 0, proc.stderr
    written = out.read_text(encoding="utf-8")
    assert "LINEAR" not in written.upper()
    assert "linear-fake-3" not in written
    assert "linear-fake-3" not in proc.stdout + proc.stderr


def test_the_script_does_not_need_a_linear_key(tmp_path: Path) -> None:
    assert "LINEAR" not in _GOOD_SOURCE.upper()
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE)
    assert proc.returncode == 0, proc.stderr
    assert out.exists()


def test_the_script_prints_no_value(tmp_path: Path) -> None:
    proc, _ = _run_script(tmp_path, source=_GOOD_SOURCE)
    shown = proc.stdout + proc.stderr
    for secret in (_BOT, _OWNER, "exa-fake-1", "brave-fake-2", "must-not-appear"):
        assert secret not in shown, "a value reached the terminal"


_UUID = "123e4567-e89b-42d3-a456-426614174000"


def _values(out: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())


def test_the_owner_uuid_is_added_to_the_allowed_users_and_never_printed(tmp_path: Path) -> None:
    entries = {
        "hermes/signal-number": _BOT,
        "hermes/owner-number": _OWNER,
        "hermes/owner-uuid": _UUID,
    }
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE, entries=entries)
    assert proc.returncode == 0, proc.stderr
    assert _values(out)["SIGNAL_ALLOWED_USERS"] == f"'{_OWNER},{_UUID}'"
    assert _UUID not in proc.stdout + proc.stderr


def test_without_an_owner_uuid_the_list_holds_the_number_alone(tmp_path: Path) -> None:
    proc, out = _run_script(tmp_path, source=_GOOD_SOURCE)
    assert proc.returncode == 0, proc.stderr
    assert _values(out)["SIGNAL_ALLOWED_USERS"] == f"'{_OWNER}'"


def test_the_last_assignment_wins_as_in_python_dotenv(tmp_path: Path) -> None:
    source = (
        "AGENT_EXA_API_KEY=exa-old\nAGENT_EXA_API_KEY=exa-new\nAGENT_BRAVE_API_KEY=brave-fake-2\n"
    )
    proc, out = _run_script(tmp_path, source=source)
    assert proc.returncode == 0, proc.stderr
    assert _values(out)["EXA_API_KEY"] == "'exa-new'"
    assert "exa-old" not in out.read_text(encoding="utf-8")


def test_an_unquoted_trailing_comment_is_cut_and_a_hash_inside_quotes_is_kept(
    tmp_path: Path,
) -> None:
    source = (
        'AGENT_EXA_API_KEY=exa-fake-1   # rotated 2026\nAGENT_BRAVE_API_KEY="brave#fake"  # note\n'
    )
    proc, out = _run_script(tmp_path, source=source)
    assert proc.returncode == 0, proc.stderr
    values = _values(out)
    assert values["EXA_API_KEY"] == "'exa-fake-1'"
    assert values["BRAVE_SEARCH_API_KEY"] == "'brave#fake'"


def test_the_script_leaves_no_temporary_file(tmp_path: Path) -> None:
    _, out = _run_script(tmp_path, source=_GOOD_SOURCE)
    assert [p.name for p in out.parent.iterdir()] == [".env.hermes"]


@pytest.mark.parametrize(
    ("source", "entries", "name"),
    [
        (_GOOD_SOURCE.replace("AGENT_EXA_API_KEY=exa-fake-1\n", ""), None, "AGENT_EXA_API_KEY"),
        (_GOOD_SOURCE.replace("brave-fake-2", ""), None, "AGENT_BRAVE_API_KEY"),
        (_GOOD_SOURCE.replace("brave-fake-2", "bad'quote"), None, "AGENT_BRAVE_API_KEY"),
        (_GOOD_SOURCE, {"hermes/owner-number": _OWNER}, "hermes/signal-number"),
        (
            _GOOD_SOURCE,
            {"hermes/signal-number": "not-a-number", "hermes/owner-number": _OWNER},
            "E.164",
        ),
        (_GOOD_SOURCE, {"hermes/signal-number": _BOT, "hermes/owner-number": _BOT}, "same"),
        (
            _GOOD_SOURCE,
            {
                "hermes/signal-number": _BOT,
                "hermes/owner-number": _OWNER,
                "hermes/owner-uuid": "nope",
            },
            "hermes/owner-uuid",
        ),
    ],
)
def test_the_script_refuses_a_bad_input_and_writes_nothing(
    tmp_path: Path, source: str, entries: dict[str, str] | None, name: str
) -> None:
    proc, out = _run_script(tmp_path, source=source, entries=entries)
    assert proc.returncode != 0
    assert name in proc.stderr
    assert not out.exists()
    for secret in (_BOT, _OWNER, "exa-fake-1", "bad'quote", "not-a-number"):
        assert secret not in proc.stdout + proc.stderr


def test_the_env_file_is_gitignored_and_never_tracked() -> None:
    probe = subprocess.run(
        ["git", "check-ignore", "-q", ".env.hermes"], cwd=_ROOT, capture_output=True, check=False
    )
    assert probe.returncode == 0, ".env.hermes must be gitignored"
    tracked = subprocess.run(
        ["git", "ls-files", ".env.hermes"], cwd=_ROOT, capture_output=True, text=True, check=True
    )
    assert tracked.stdout.strip() == ""


# ---------------------------------------------------------------- owner-uuid.py (fake daemon)


class _FakeDaemon:
    """A local JSON-RPC endpoint that answers every request with a fixed `result` and keeps the requests."""

    def __init__(self, statuses: object) -> None:
        reply = json.dumps({"jsonrpc": "2.0", "id": 1, "result": statuses}).encode()
        self.requests: list[dict[str, object]] = []
        requests = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the name is the http.server API
                requests.append(
                    json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                )
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args: object) -> None:
                return None

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeDaemon:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def _run_owner_uuid(
    statuses: object,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
    with _FakeDaemon(statuses) as daemon:
        env = {
            **os.environ,
            "SIGNAL_HTTP_URL": daemon.url,
            "SIGNAL_ACCOUNT": _BOT,
            "SIGNAL_ALLOWED_USERS": f"{_OWNER},{_UUID}",
        }
        proc = subprocess.run(
            [sys.executable, "-I", str(_HERMES / "owner-uuid.py")],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return proc, list(daemon.requests)


_OTHER_UUID = "00000000-0000-4000-8000-000000000001"


def _status(recipient: str, uuid_value: str | None, registered: bool = True) -> dict[str, object]:
    """One entry as signal-cli v0.14.11 `getUserStatus` answers it (JsonUserStatus)."""
    entry: dict[str, object] = {
        "recipient": recipient,
        "number": recipient,
        "isRegistered": registered,
    }
    entry["uuid"] = uuid_value
    return entry


def test_owner_uuid_resolves_the_owner_number_through_the_daemon() -> None:
    proc, requests = _run_owner_uuid([_status(_OWNER, _UUID)])
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == _UUID
    assert proc.stderr == ""
    assert len(requests) == 1
    assert requests[0]["method"] == "getUserStatus"
    assert requests[0]["params"] == {"account": _BOT, "recipient": [_OWNER]}


def test_owner_uuid_never_takes_a_stranger_from_the_answer() -> None:
    """An entry for another number must not count, even when it is the only one (the old fallback)."""
    other = "+" + "1555" + "0100009"
    for statuses in ([_status(other, _OTHER_UUID)], [{"uuid": _OTHER_UUID}]):
        proc, _ = _run_owner_uuid(statuses)
        assert proc.returncode == 1
        assert proc.stdout == ""
        assert _OTHER_UUID not in proc.stderr
        assert _OWNER not in proc.stderr


def test_owner_uuid_refuses_when_the_number_is_not_registered_and_prints_nothing() -> None:
    proc, _ = _run_owner_uuid([_status(_OWNER, None, registered=False)])
    assert proc.returncode == 1
    assert proc.stdout == ""
    # A uuid on an entry that is not registered does not count either.
    proc, _ = _run_owner_uuid([_status(_OWNER, _UUID, registered=False)])
    assert proc.returncode == 1
    assert proc.stdout == ""


def test_owner_uuid_refuses_two_answers_for_the_owner_number() -> None:
    proc, _ = _run_owner_uuid([_status(_OWNER, _UUID), _status(_OWNER, _OTHER_UUID)])
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert _UUID not in proc.stderr and _OTHER_UUID not in proc.stderr


def test_owner_uuid_refuses_an_empty_list_and_a_non_list() -> None:
    bad_answers: list[object] = [[], {"uuid": _UUID}, None]
    for statuses in bad_answers:
        proc, _ = _run_owner_uuid(statuses)
        assert proc.returncode == 1
        assert proc.stdout == ""


def test_owner_uuid_refuses_an_id_that_is_not_a_uuid() -> None:
    proc, _ = _run_owner_uuid([_status(_OWNER, "not-a-uuid")])
    assert proc.returncode == 1
    assert proc.stdout == ""


# ---------------------------------------------------------------- No phone number in the repo files


def _owned_files() -> list[Path]:
    files = [p for p in _HERMES.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    files += [
        _ROOT / "docs" / "superpowers" / "specs" / "2026-12-13-hermes-signal-qwen-design.md",
        _CADDYFILE,
        _CLOUD,
        Path(__file__),
    ]
    return files


def test_the_files_of_this_change_hold_no_phone_number() -> None:
    hits = []
    for path in _owned_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _PHONE.search(line):
                hits.append(f"{path.relative_to(_ROOT)}:{number}")
    assert hits == []


def test_seeded_negative_the_phone_pattern_matches_a_real_looking_number() -> None:
    assert _PHONE.search("x " + _BOT)
    assert not _PHONE.search("version 1.0.3 and port 8600")


# ---------------------------------------------------------------- Podman sandbox runtime (FRE-1841)

_PODMAN = _HERMES / "podman"
_SOCKET_DIR = "/run/hermes-podman"
_SUBUID_START, _SUBUID_COUNT, _SB_UID = 300000, 65536, 48500


def _unit(name: str) -> dict[str, list[str]]:
    """A systemd unit file as `Section/Key -> [values]` (comments and blank lines dropped)."""
    out: dict[str, list[str]] = {}
    section = ""
    for raw in (_PODMAN / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, _, value = line.partition("=")
        out.setdefault(f"{section}/{key}", []).append(value)
    return out


def _hermes_mounts(hermes: dict[str, object]) -> list[dict[str, object]]:
    mounts = _services(hermes)["hermes"]["volumes"]
    assert isinstance(mounts, list)
    return mounts


def test_hermes_mounts_the_podman_socket_directory_read_only_and_fails_when_it_is_missing(
    hermes: dict[str, object],
) -> None:
    binds = [m for m in _hermes_mounts(hermes) if m.get("source") == _SOCKET_DIR]
    assert len(binds) == 1
    bind = binds[0]
    assert bind["target"] == _SOCKET_DIR and bind["read_only"] is True
    # The directory, not the socket file: a restart of the socket unit replaces the file.
    # `create_host_path: false` is read from the source file: some Compose versions (CI) drop a false
    # value from the rendered model (`bind: {}`), while the engine still receives it from the file.
    raw = yaml.safe_load(Path("docker/hermes/docker-compose.yml").read_text(encoding="utf-8"))
    raw_binds = [
        m
        for m in raw["services"]["hermes"]["volumes"]
        if isinstance(m, dict) and m.get("source") == _SOCKET_DIR
    ]
    assert len(raw_binds) == 1 and raw_binds[0]["bind"] == {"create_host_path": False}
    assert bind.get("bind", {}) in ({"create_host_path": False}, {})
    env = _services(hermes)["hermes"]["environment"]
    assert env["DOCKER_HOST"] == f"unix://{_SOCKET_DIR}/podman.sock"  # type: ignore[index]


def test_only_hermes_sees_the_podman_socket(hermes: dict[str, object]) -> None:
    """hermes-signal runs as the same uid: the directory that is not mounted is the barrier."""
    for name, svc in _services(hermes).items():
        text = yaml.safe_dump(svc.get("volumes", [])) + yaml.safe_dump(svc.get("environment", {}))
        assert ("hermes-podman" in text) is (name == "hermes"), name


def test_the_socket_unit_gives_the_socket_to_the_hermes_uid_alone() -> None:
    unit = _unit("hermes-podman.socket")
    assert unit["Socket/ListenStream"] == [f"{_SOCKET_DIR}/podman.sock"]
    assert unit["Socket/SocketMode"] == ["0600"]
    uid = _signal_uid()
    assert unit["Socket/ExecStartPost"] == [f"/usr/bin/chown {uid}:{uid} {_SOCKET_DIR}/podman.sock"]
    assert unit["Unit/Before"] == ["docker.service"], (
        "hermes restarts after docker: the directory must exist"
    )
    assert unit["Unit/Requires"] == ["hermes-podman-netblock.service"]
    assert unit["Unit/After"] == ["hermes-podman-netblock.service"]
    assert unit["Install/WantedBy"] == ["sockets.target"]


def test_the_service_unit_runs_as_the_sandbox_user_with_every_limit_set() -> None:
    unit = _unit("hermes-podman.service")
    assert unit["Service/User"] == ["hermes-sandbox"]
    assert unit["Service/Delegate"] == ["cpu memory pids"]
    # The wrapper puts the process in a leaf cgroup: without it Podman silently ignores --memory.
    assert unit["Service/ExecStart"][0].startswith("/usr/local/libexec/hermes-podman-start ")
    assert not unit.get("Service/ExecStartPre"), "a podman process there makes the wrapper fail"
    assert not unit.get("Service/ExecStop"), "none: see the netblock unit"
    assert unit["Service/MemoryMax"] == ["2560M"], "2.5 GB (master, 2026-12-13): two full sandboxes"
    assert unit["Service/MemorySwapMax"] == ["1G"]
    assert unit["Service/TasksMax"] == ["6144"]
    assert unit["Service/OOMScoreAdjust"] == ["500"]
    assert unit["Service/ProtectProc"] == ["invisible"], (
        "else --pid host shows the argv of every process"
    )
    assert unit["Service/ProtectSystem"] == ["strict"]
    # The store and the sandbox output folder (FRE-1848) must both be mounted: a missing mount is a plain directory.
    assert unit["Unit/AssertPathIsMountPoint"] == [
        "/var/lib/hermes-sandbox/data",
        "/opt/data/output",
    ]
    assert unit["Unit/RequiresMountsFor"] == ["/var/lib/hermes-sandbox/data", "/opt/data/output"]
    assert unit["Unit/Requires"] == ["hermes-podman-netblock.service"]
    assert unit["Unit/After"] == ["hermes-podman-netblock.service"]
    hidden = " ".join(unit["Service/InaccessiblePaths"])
    for path in ("/run/dbus", "/run/systemd/resolve", "/run/docker.sock", "/run/containerd"):
        assert path in hidden, path
    tmpfs = " ".join(unit["Service/TemporaryFileSystem"])
    for path in (
        "/opt:ro",
        "/home:ro",
        "/root:ro",
        "/tmp:",
        "/var/tmp:",
        "/dev/shm:",
        "/run/hermes-podman-rt:",
    ):
        assert path in tmpfs, path
    for key in ("Service/ProcSubset", "Service/NoNewPrivileges", "Service/ProtectHome"):
        assert key not in unit, f"{key} breaks rootless Podman"
    # The one place of /opt/data that the sandbox writes: /opt/data itself stays a read-only bind.
    assert unit["Service/ReadWritePaths"] == ["/var/lib/hermes-sandbox/data", "/opt/data/output"]
    assert unit["Service/BindReadOnlyPaths"] == ["-/opt/data"]


def test_the_netblock_unit_is_enabled_ordered_first_and_never_removes_the_rule() -> None:
    unit = _unit("hermes-podman-netblock.service")
    assert unit["Install/WantedBy"] == ["multi-user.target"]
    before = unit["Unit/Before"][0].split()
    assert {"hermes-podman.socket", "hermes-podman.service", "network-pre.target"} <= set(before)
    assert unit["Service/RemainAfterExit"] == ["yes"]
    assert not unit.get("Service/ExecStop") and not unit.get("Service/ExecStopPost")
    assert unit["Service/ExecStart"] == ["/usr/sbin/nft -f /etc/hermes-podman/net-block.nft"]


def test_the_check_timer_runs_every_minute_and_the_canary_every_hour() -> None:
    assert _unit("hermes-podman-check.timer")["Timer/OnUnitActiveSec"] == ["1min"]
    assert _unit("hermes-podman-canary.timer")["Timer/OnUnitActiveSec"] == ["1h"]
    check = _unit("hermes-podman-check.service")["Service/ExecStart"]
    assert check == ["/usr/local/libexec/hermes-podman-check fast"]
    canary = _unit("hermes-podman-canary.service")["Service/ExecStart"]
    assert canary == ["/usr/local/libexec/hermes-podman-check full"]


_WRAPPER_STEPS = ("mkdir -p", "cgroup.procs", '"+cpu +memory +pids"', "grep -qw", 'exec "$@"')


def _wrapper_problems(text: str) -> list[str]:
    problems = [f"missing {step}" for step in _WRAPPER_STEPS if step not in text]
    if not re.search(r"^set -eu$", text, re.M):
        problems.append("not fail closed (no `set -eu`)")
    return problems


def test_the_wrapper_fails_closed_and_has_the_four_steps() -> None:
    wrapper = _PODMAN / "hermes-podman-start"
    text = wrapper.read_text(encoding="utf-8")
    assert _wrapper_problems(text) == []
    assert wrapper.stat().st_mode & stat.S_IXUSR
    # The wrapper must not run podman itself: a process in the unit cgroup would stop the controllers.
    code = "\n".join(ln for ln in text.splitlines() if not ln.startswith("#"))
    assert "podman" not in code


def test_seeded_negative_the_wrapper_check_flags_a_copy_that_does_not_fail_closed() -> None:
    text = (_PODMAN / "hermes-podman-start").read_text(encoding="utf-8")
    assert _wrapper_problems(text.replace("set -eu", "set -u"))
    assert _wrapper_problems(text.replace('echo "+cpu +memory +pids"', "true"))


def test_containers_conf_has_no_network_and_cgroupfs_and_storage_is_overlay() -> None:
    conf = (_PODMAN / "containers.conf").read_text(encoding="utf-8")
    assert 'netns = "none"' in conf, "the default network (pasta) fails inside the unit"
    assert 'cgroup_manager = "cgroupfs"' in conf
    assert 'driver = "overlay"' in (_PODMAN / "storage.conf").read_text(encoding="utf-8")


def _nft_problems(text: str) -> list[str]:
    rules = [ln for ln in text.splitlines() if "skuid" in ln and not ln.lstrip().startswith("#")]
    if len(rules) != 1:
        return ["one skuid rule is required"]
    rule = rules[0]
    problems = []
    members = re.search(r"skuid \{([^}]*)\}", rule)
    items = [i.strip() for i in members.group(1).split(",")] if members else []
    if str(_SB_UID) not in items:
        problems.append("the user uid is not matched")
    if f"{_SUBUID_START}-{_SUBUID_START + _SUBUID_COUNT - 1}" not in items:
        problems.append("the subuid range is not matched (a container with --user N escapes)")
    if "reject" not in rule or "drop" in rule:
        problems.append(
            "reject is required: drop makes every blocked connect wait for its time out"
        )
    return problems


def test_the_nft_file_blocks_the_user_and_its_subuid_range_with_reject() -> None:
    text = (_PODMAN / "net-block.nft").read_text(encoding="utf-8")
    assert _nft_problems(text) == []
    assert "flush ruleset" not in text.replace("`flush ruleset`", ""), (
        "it would delete Docker's tables"
    )
    assert "delete table inet hermes_sandbox_block" in text, "a second load must work"
    assert "hook output" in text


def test_seeded_negative_the_nft_check_flags_a_uid_only_rule_and_a_drop() -> None:
    text = (_PODMAN / "net-block.nft").read_text(encoding="utf-8")
    uid_only = text.replace("{ 48500, 300000-365535 }", "{ 48500 }")
    assert any("subuid" in p for p in _nft_problems(uid_only))
    dropped = text.replace("reject with icmpx type admin-prohibited", "drop")
    assert any("reject" in p for p in _nft_problems(dropped))


def _script_value(script: str, name: str) -> str:
    match = re.search(rf"^{name}=(\S+)", script, re.M)
    assert match, name
    return match.group(1).split("#")[0]


def test_the_install_script_and_the_unit_files_agree_on_every_shared_number() -> None:
    script = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    assert int(_script_value(script, "SB_UID")) == _SB_UID
    assert int(_script_value(script, "SUBID_START")) == _SUBUID_START
    assert int(_script_value(script, "SUBID_COUNT")) == _SUBUID_COUNT
    assert int(_script_value(script, "HERMES_UID")) == int(_signal_uid())
    service = (_PODMAN / "hermes-podman.service").read_text(encoding="utf-8")
    assert f"uid={_SB_UID},gid={_SB_UID}" in service
    data = _script_value(script, "SB_HOME") + "/data"
    assert _unit("hermes-podman.service")["Unit/AssertPathIsMountPoint"][0] == data


def test_the_scratch_volume_options_of_the_install_script_equal_the_compose_file(
    hermes: dict[str, object],
) -> None:
    """Two sources, one value: the Docker volume (rollback) and the Podman volume (install script)."""
    script = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    opts = re.search(r'^SCRATCH_OPTS="([^"]+)"', script, re.M)
    assert opts
    compose = hermes["volumes"]["hermes_scratch"]["driver_opts"]["o"]  # type: ignore[index]
    assert opts.group(1) == compose
    assert _script_value(script, "SCRATCH_VOLUME") == "seshat_hermes_scratch"


def _run_podman_script(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_PODMAN / name), *args],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
    )


def test_the_install_script_dry_run_needs_no_root_and_prints_the_steps_in_order(
    tmp_path: Path,
) -> None:
    result = _run_podman_script(
        "install-podman.sh",
        "--dry-run",
        "--repo-root",
        str(tmp_path),
        "--admin-home",
        str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    # The gates, the order (rule before socket), the image hand-off and the scratch volume through the socket.
    assert f"chmod o-rx {tmp_path}" in out and f"chmod 700 {tmp_path}" in out
    assert out.index("enable --now hermes-podman-netblock.service") < out.index(
        "enable --now hermes-podman.socket"
    )
    assert "docker save" in out and "podman --remote" in out
    assert "seshat_hermes_scratch" in out and "remove all sandboxes when it changed" in out
    assert "record GATE_" in out, "the old mode is recorded before the change"
    # S1: a system user (no subuid range of its own from useradd), then the one range of the design.
    script = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    assert 'useradd --system --uid "$SB_UID"' in script
    # B1: the one write below the store root is made as the sandbox user.
    assert f"setpriv --reuid {_SB_UID} --regid {_SB_UID} --clear-groups mkdir -p -m 700" in out


def test_the_install_script_changes_nothing_in_dry_run(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    target.chmod(0o755)
    result = _run_podman_script(
        "install-podman.sh", "--dry-run", "--repo-root", str(target), "--admin-home", str(target)
    )
    assert result.returncode == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_the_install_script_refuses_an_image_without_a_registry_part(tmp_path: Path) -> None:
    hermes_dir = tmp_path / "hermes"
    (hermes_dir / "podman").mkdir(parents=True)
    script = hermes_dir / "podman" / "install-podman.sh"
    script.write_text((_PODMAN / "install-podman.sh").read_text(encoding="utf-8"), encoding="utf-8")
    (hermes_dir / "config.yaml").write_text(
        "terminal:\n  docker_image: python:3.13-slim\n", encoding="utf-8"
    )
    result = subprocess.run(
        ["bash", str(script), "--dry-run", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "localhost/" in result.stderr


def test_the_uninstall_script_dry_run_restores_the_recorded_values_and_leaves_docker_alone() -> (
    None
):
    result = _run_podman_script("uninstall-podman.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    for needle in (
        "nft delete table inet hermes_sandbox_block",
        "umount",
        "disable --now hermes-podman.socket",
    ):
        assert needle in result.stdout, needle
    script = (_PODMAN / "uninstall-podman.sh").read_text(encoding="utf-8")
    assert "GATE_" in script and "SEARXNG" in script, "it reads the old values"
    code = "\n".join(ln for ln in script.splitlines() if not ln.startswith("#"))
    assert "flush ruleset" not in code and "docker.service" not in code


def test_the_podman_files_hold_no_secret_assignment() -> None:
    # Personal paths are refused for every tracked file by the pre-commit hook check-no-personal-paths.
    for path in _PODMAN.iterdir():
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(?i)(password|api_key|token)\s*=\s*\S", text), path.name


def test_the_image_name_in_the_config_is_the_one_the_install_script_loads() -> None:
    term = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))["terminal"]
    image = term["docker_image"]
    assert image.startswith("localhost/"), "the loaded copy, not the digest pin"
    # The 12 hex digits at the end are the hash of the sandbox build inputs (FRE-1843): tests/scripts/test_hermes_sandbox_image.py.
    assert re.search(r"-[0-9a-f]{12}$", image)
    script = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    assert "sed -n 's/^  docker_image: *//p'" in script


def test_seeded_negative_the_image_pattern_refuses_a_short_name_and_a_floating_tag() -> None:
    assert _QUALIFIED_IMAGE.fullmatch(
        "localhost/seshat-hermes-sandbox:python-3.13-slim-trixie-168d3a5d10f2"
    )
    for bad in (
        "python:3.13-slim",
        "python@sha256:" + "a" * 64,
        "localhost/x:latest",
        "docker.io/library/python:3",
    ):
        assert not _QUALIFIED_IMAGE.fullmatch(bad), bad


def test_check_bump_pins_the_runtime_checks_and_the_runbook_names_the_install() -> None:
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    for needle in ("RO_BIND_SOURCES", "find_docker()", "SANDBOX_FLAGS", "Docker version 26."):
        assert needle in bump, needle
    names = bump.split("RO_BIND_SOURCES = {")[1].split("}")[0]
    assert len(re.findall(r'^\s+"[a-z/-]+",$', names, re.M)) == 14
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    for needle in (
        "## Podman sandbox runtime",
        "install-podman.sh",
        "uninstall-podman.sh",
        "## Rollback",
    ):
        assert needle in readme, needle


# ---------------------------------------------------------------- Podman scripts, by behaviour (FRE-1841 review)

_SCRATCH_OPTS = "size=768m,mode=1777"
_IMAGE = "localhost/seshat-hermes-sandbox:python-3.13-slim-trixie-168d3a5d10f2"

# Fake commands: each logs its arguments to $FAKE_LOG and answers from environment variables.
_FAKE_NFT = """#!/bin/bash
echo "nft $*" >> "$FAKE_LOG"
if [ "$1" = list ] && [ -f "$FAKE_NFT_TABLE" ]; then cat "$FAKE_NFT_TABLE"; fi
exit 0
"""
_FAKE_LOGGER = '#!/bin/bash\necho "logger $*" >> "$FAKE_LOG"\n'
_FAKE_SYSTEMCTL = '#!/bin/bash\necho "systemctl $*" >> "$FAKE_LOG"\n'
_FAKE_PODMAN = """#!/bin/bash
# podman --remote --url URL SUB ...
shift 3
echo "podman $*" >> "$FAKE_LOG"
case "$1" in
  version) exit 0 ;;
  volume)
    if [ "$2" = inspect ]; then echo "${FAKE_VOLUME_OPTS-size=768m,mode=1777 tmpfs tmpfs}"; exit 0; fi ;;
  run)
    if [[ " $* " == *" -i "* ]]; then
      if [ -n "${FAKE_PROBE_STDOUT-}" ]; then printf '%b' "$FAKE_PROBE_STDOUT"; fi
      exit "${FAKE_PROBE_EXIT:-0}"
    fi
    echo "${FAKE_CANARY-mem=67108864 pids=32 cpu=50000 100000 net=lo,}"; exit 0 ;;
  ps) if [ -n "${FAKE_PS_IDS-}" ]; then printf '%b\n' "$FAKE_PS_IDS"; fi; exit 0 ;;
  image)
    case "$2" in
      inspect) echo "sha256:${FAKE_IMAGE_ID:-aaaa}"; exit 0 ;;
      ls) printf '%b' "${FAKE_IMAGE_LS-}"; exit 0 ;;
    esac ;;
esac
exit 0
"""
# What a good probe prints: no readable path, and the end marker.
_GOOD_PROBE_OUT = "DONE\n"


# `docker inspect -f ... NAME` answers "true" unless FAKE_DOCKER_RUNNING says otherwise. `docker exec NAME stat -c %d PATH`
# answers FAKE_CONTAINER_DEV, or (unset) the real device of PATH: the same file system as the host sees.
_FAKE_DOCKER = """#!/bin/bash
echo "docker $*" >> "$FAKE_LOG"
case "$1" in
  inspect) echo "${FAKE_DOCKER_RUNNING:-true}" ;;
  exec)
    if [ -n "${FAKE_CONTAINER_DEV+x}" ]; then echo "$FAKE_CONTAINER_DEV"; else stat -c %d "${@: -1}"; fi
    ;;
esac
exit 0
"""


def _fake_bin(tmp_path: Path) -> Path:
    """A directory of fake commands, first on PATH; no real nft, podman, systemctl or logger runs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (
        ("nft", _FAKE_NFT),
        ("logger", _FAKE_LOGGER),
        ("systemctl", _FAKE_SYSTEMCTL),
        ("podman", _FAKE_PODMAN),
        ("umount", '#!/bin/bash\necho "umount $*" >> "$FAKE_LOG"\nexit "${FAKE_UMOUNT_EXIT:-0}"\n'),
        ("mountpoint", '#!/bin/bash\nexit "${FAKE_MOUNTPOINT_EXIT:-0}"\n'),
        ("docker", _FAKE_DOCKER),
    ):
        path = bin_dir / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    return bin_dir


def _user() -> str:
    return os.environ.get("USER") or "tester"


def _seed_check_tree(tmp_path: Path) -> None:
    """A seeded /etc tree for hermes-podman-check in the good state (the control)."""
    etc = tmp_path / "etc"
    etc.mkdir(exist_ok=True)
    (etc / "check.env").write_text(
        f"IMAGE='{_IMAGE}'\nSB_USER='{_user()}'\nSB_UID='{os.getuid()}'\n"
        f"SUBID_START='{_SUBUID_START}'\nSUBID_COUNT='{_SUBUID_COUNT}'\n"
        f"SCRATCH_VOLUME='seshat_hermes_scratch'\nSCRATCH_OPTS='{_SCRATCH_OPTS}'\n"
        f"OUTPUT_DIR='{tmp_path / 'out'}'\nOUTPUT_CONTAINERS='fake-hermes fake-signal'\n",
        encoding="utf-8",
    )
    (tmp_path / "out").mkdir(exist_ok=True)
    nft_text = (_PODMAN / "net-block.nft").read_text(encoding="utf-8")
    nft_text = nft_text.replace(f"meta skuid {{ {_SB_UID},", f"meta skuid {{ {os.getuid()},")
    (etc / "net-block.nft").write_text(nft_text, encoding="utf-8")
    table = "table inet hermes_sandbox_block {\n  chain output {\n    counter\n  }\n}\n"
    (etc / "net-block.expected").write_text(table, encoding="utf-8")
    (tmp_path / "live-table").write_text(table, encoding="utf-8")
    for name in ("subuid", "subgid"):
        (tmp_path / name).write_text(
            f"other:100000:65536\n{_user()}:{_SUBUID_START}:{_SUBUID_COUNT}\n", encoding="utf-8"
        )
    existing = tmp_path / "secret-file"
    existing.write_text("x", encoding="utf-8")
    (etc / "unreadable-paths").write_text(f"# list\n{existing}\n", encoding="utf-8")


def _run_check(
    tmp_path: Path, mode: str = "fast", **extra: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{_fake_bin(tmp_path)}:{os.environ['PATH']}",
        "HOME": "/nonexistent",
        "HERMES_PODMAN_ETC": str(tmp_path / "etc"),
        "HERMES_PODMAN_SOCK": str(tmp_path / "sock"),
        "HERMES_PODMAN_STATE": str(tmp_path / "state"),
        "HERMES_PODMAN_SUBUID": str(tmp_path / "subuid"),
        "HERMES_PODMAN_SUBGID": str(tmp_path / "subgid"),
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_NFT_TABLE": str(tmp_path / "live-table"),
        "FAKE_PROBE_STDOUT": _GOOD_PROBE_OUT,
    }
    env.update(extra)
    return subprocess.run(
        ["bash", str(_PODMAN / "hermes-podman-check"), mode],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_the_check_passes_on_the_good_state_fast_and_full(tmp_path: Path) -> None:
    """The control for every negative below: the fixtures are good, so a failure comes from the seed."""
    _seed_check_tree(tmp_path)
    fast = _run_check(tmp_path)
    assert fast.returncode == 0, fast.stderr
    full = _run_check(tmp_path, "full")
    assert full.returncode == 0, full.stderr
    assert "readable-file probe" in full.stdout


def test_the_check_names_the_output_folder_when_it_is_a_mount_point(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "ok   output folder is a mount point" in result.stdout


def test_the_check_exits_1_when_the_output_folder_is_not_a_mount_point(tmp_path: Path) -> None:
    """A sandbox would then write to the root disk, and the 128 MB bound would be gone without a message."""
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, FAKE_MOUNTPOINT_EXIT="1")
    assert result.returncode == 1
    assert f"{tmp_path / 'out'} is not a mount point" in result.stderr
    assert "logger -p daemon.crit" in (tmp_path / "calls.log").read_text(encoding="utf-8")
    full = _run_check(tmp_path, "full", FAKE_MOUNTPOINT_EXIT="1")
    assert full.returncode == 1, "the hourly canary reports it too"


def test_the_check_passes_when_each_container_sees_the_same_file_system_as_the_host(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "ok   fake-hermes sees the output file system" in result.stdout
    assert "ok   fake-signal sees the output file system" in result.stdout


def test_the_check_exits_1_when_a_container_started_before_the_mount_and_sees_another_device(
    tmp_path: Path,
) -> None:
    """The case of a reboot where Docker starts `hermes` first: the host mount is right, the container holds the plain directory."""
    _seed_check_tree(tmp_path)
    result = _run_check(
        tmp_path, FAKE_CONTAINER_DEV="1"
    )  # the device of the root disk, not the loop file system
    assert result.returncode == 1
    assert "the container fake-hermes sees another file system" in result.stderr
    assert "recreate it" in result.stderr
    assert "logger -p daemon.crit" in (tmp_path / "calls.log").read_text(encoding="utf-8")


def test_the_check_skips_a_container_that_is_not_running_and_warns_when_it_cannot_read_the_device(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    stopped = _run_check(tmp_path, FAKE_DOCKER_RUNNING="false", FAKE_CONTAINER_DEV="1")
    assert stopped.returncode == 0, "a stopped container binds nothing: nothing to compare"
    unreadable = _run_check(tmp_path, FAKE_CONTAINER_DEV="")
    assert unreadable.returncode == 0
    assert "could not read the device" in unreadable.stderr


def test_the_check_uses_the_default_folder_for_a_check_env_from_before_this_change(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    env = tmp_path / "etc" / "check.env"
    env.write_text(
        "".join(
            line
            for line in env.read_text(encoding="utf-8").splitlines(keepends=True)
            if not line.startswith("OUTPUT_")
        ),
        encoding="utf-8",
    )
    assert "OUTPUT_DIR" not in env.read_text(encoding="utf-8")
    assert _run_check(tmp_path).returncode == 0
    assert _run_check(tmp_path, FAKE_MOUNTPOINT_EXIT="1").returncode == 1


def test_the_check_exits_1_and_loads_the_rule_when_the_nft_table_is_missing(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, FAKE_NFT_TABLE=str(tmp_path / "no-such-table"))
    assert result.returncode == 1
    assert "hermes_sandbox_block is missing" in result.stderr
    assert "nft -f" in (tmp_path / "calls.log").read_text(encoding="utf-8")


def test_the_check_exits_1_when_the_live_table_differs_from_the_expected_rule(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    (tmp_path / "live-table").write_text("table inet hermes_sandbox_block {\n}\n", encoding="utf-8")
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "differs from the expected rule" in result.stderr


def test_the_check_exits_1_when_the_sandbox_user_has_a_second_subuid_range(tmp_path: Path) -> None:
    """S1: a range that useradd adds is not in the nft set, so a container could use ids outside the rule."""
    _seed_check_tree(tmp_path)
    with (tmp_path / "subuid").open("a", encoding="utf-8") as fh:
        fh.write(f"{_user()}:165536:65536\n")
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "exactly one range" in result.stderr


def test_the_check_exits_1_when_another_user_holds_ids_inside_the_blocked_range(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    with (tmp_path / "subgid").open("a", encoding="utf-8") as fh:
        fh.write(f"intruder:{_SUBUID_START + 10}:100\n")
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "another user holds ids" in result.stderr


def test_the_check_exits_1_when_the_range_differs_from_the_one_in_the_nft_file(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    nft_file = tmp_path / "etc" / "net-block.nft"
    nft_file.write_text(
        nft_file.read_text(encoding="utf-8").replace("300000-365535", "300000-365534"),
        encoding="utf-8",
    )
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "does not name uid" in result.stderr


def test_the_check_exits_1_when_the_uid_is_not_the_expected_one(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    check_env = tmp_path / "etc" / "check.env"
    check_env.write_text(
        check_env.read_text(encoding="utf-8").replace(f"SB_UID='{os.getuid()}'", "SB_UID='48500'"),
        encoding="utf-8",
    )
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "does not have uid" in result.stderr


def test_the_check_refuses_an_image_that_is_not_a_qualified_local_name(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    check_env = tmp_path / "etc" / "check.env"
    check_env.write_text(
        check_env.read_text(encoding="utf-8").replace(_IMAGE, "python:3.13-slim"), encoding="utf-8"
    )
    result = _run_check(tmp_path)
    assert result.returncode == 1
    assert "qualified localhost/NAME:TAG" in result.stderr


def test_the_full_check_warns_about_a_missing_listed_path_and_still_passes(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    with (tmp_path / "etc" / "unreadable-paths").open("a", encoding="utf-8") as fh:
        fh.write("/no/such/listed/path\n")
    result = _run_check(tmp_path, "full")
    assert result.returncode == 0, result.stderr
    assert "WARN the listed path /no/such/listed/path does not exist" in result.stderr


def test_the_full_check_fails_when_the_container_probe_fails_to_run(tmp_path: Path) -> None:
    """S4: a probe that dies must not read as 'nothing is readable'."""
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, "full", FAKE_PROBE_EXIT="125", FAKE_PROBE_STDOUT="")
    assert result.returncode == 1
    assert "did not run to its end" in result.stderr


def test_the_full_check_fails_when_the_container_probe_prints_no_end_marker(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, "full", FAKE_PROBE_EXIT="0", FAKE_PROBE_STDOUT="")
    assert result.returncode == 1
    assert "did not run to its end" in result.stderr


def test_the_full_check_fails_when_the_container_probe_reads_a_listed_path(tmp_path: Path) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, "full", FAKE_PROBE_STDOUT="READABLE /some/path\nDONE\n")
    assert result.returncode == 1
    assert "can read 1 listed path" in result.stderr


def test_the_full_check_fails_when_the_canary_reads_a_limit_that_was_not_applied(
    tmp_path: Path,
) -> None:
    _seed_check_tree(tmp_path)
    result = _run_check(tmp_path, "full", FAKE_CANARY="mem=max pids=max cpu=max 100000 net=lo,")
    assert result.returncode == 1
    assert "canary: expected" in result.stderr


# The uninstall script, against a seeded rollback.env in a temporary tree (HERMES_PODMAN_ROOT).


def _seed_uninstall_tree(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "root"
    paths = {
        "etc": root / "etc" / "hermes-podman",
        "sb_home": root / "var" / "lib" / "hermes-sandbox",
        "gate": tmp_path / "repo",
        "searxng": tmp_path / "settings.yml",
    }
    paths["etc"].mkdir(parents=True)
    (paths["sb_home"] / "data").mkdir(parents=True)
    paths["gate"].mkdir()
    paths["searxng"].write_text("x", encoding="utf-8")
    paths["gate"].chmod(0o750)  # the install changed it from 755
    paths["searxng"].chmod(0o660)  # the install changed it from 644
    paths["sb_home"].chmod(0o700)  # the install changed it from 755
    owner = f"{os.getuid()}:{os.getgid()}"
    (paths["etc"] / "rollback.env").write_text(
        f"GATE_repo=755 {owner} {paths['gate']}\nSEARXNG=644 {owner} {paths['searxng']}\n"
        f"SB_HOME_OWNER=755 {owner}\nNEW_cron_deny=yes\nNETAVARK_1=netavark-dhcp-proxy.socket\n"
        "FSTAB_LINE_ADDED=yes\nOUTPUT_DIR_CREATED=yes\nOUTPUT_IMG_CREATED=yes\nOUTPUT_FSTAB_LINE_ADDED=yes\n",
        encoding="utf-8",
    )
    (root / "opt" / "data" / "output").mkdir(
        parents=True
    )  # the mount point that the install created (FRE-1848)
    (root / "var" / "lib" / "hermes-output.img").write_text("img", encoding="utf-8")
    (paths["etc"] / "unreadable-paths").write_text("/a/listed/path\n", encoding="utf-8")
    (paths["etc"] / "check.env").write_text("IMAGE='x'\n", encoding="utf-8")
    (root / "etc" / "cron.deny").write_text("hermes-sandbox\n", encoding="utf-8")
    store = root / "var" / "lib" / "hermes-sandbox-store.img"
    (root / "etc" / "fstab").write_text(
        f"/dev/sda1 / ext4 defaults 0 1\n{store} {paths['sb_home']}/data ext4 loop 0 2\n"
        f"{root}/var/lib/hermes-output.img {root}/opt/data/output ext4 loop 0 2\n",
        encoding="utf-8",
    )
    return paths


def _run_uninstall(tmp_path: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{_fake_bin(tmp_path)}:{os.environ['PATH']}",
        "HOME": "/nonexistent",
        "HERMES_PODMAN_ROOT": str(tmp_path / "root"),
        "FAKE_LOG": str(tmp_path / "calls.log"),
    }
    env.update(extra)
    return subprocess.run(
        ["bash", str(_PODMAN / "uninstall-podman.sh"), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_the_uninstall_script_restores_the_recorded_modes_and_keeps_the_unreadable_list(
    tmp_path: Path,
) -> None:
    paths = _seed_uninstall_tree(tmp_path)
    result = _run_uninstall(tmp_path)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(paths["gate"].stat().st_mode) == 0o755
    assert stat.S_IMODE(paths["searxng"].stat().st_mode) == 0o644
    assert stat.S_IMODE(paths["sb_home"].stat().st_mode) == 0o755
    root = tmp_path / "root"
    assert not (root / "etc" / "cron.deny").exists(), "a file that the install created is removed"
    fstab = (root / "etc" / "fstab").read_text(encoding="utf-8")
    assert "hermes-sandbox-store.img" not in fstab and "/dev/sda1" in fstab
    assert "hermes-output.img" not in fstab, (
        "the fstab line of the output folder goes too (FRE-1848)"
    )
    assert (
        not (paths["etc"] / "rollback.env").exists() and not (paths["etc"] / "check.env").exists()
    )
    kept = (paths["etc"] / "unreadable-paths").read_text(encoding="utf-8")
    assert kept == "/a/listed/path\n"
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "nft delete table inet hermes_sandbox_block" in calls
    assert "systemctl enable netavark-dhcp-proxy.socket" in calls
    assert f"umount {root}/opt/data/output" in calls
    assert "systemctl disable --now hermes-output-prune.timer" in calls
    assert (root / "var" / "lib" / "hermes-output.img").exists(), (
        "the file system stays without --purge"
    )
    assert (root / "opt" / "data" / "output").exists(), (
        "still mounted (the fake says so): never removed"
    )


def test_the_uninstall_script_purges_the_output_file_system_and_removes_the_directory_that_it_made(
    tmp_path: Path,
) -> None:
    _seed_uninstall_tree(tmp_path)
    # The fake `mountpoint` now answers "not mounted": nothing to unmount, so the created directory can go.
    result = _run_uninstall(tmp_path, "--purge", FAKE_MOUNTPOINT_EXIT="1")
    assert result.returncode == 0, result.stderr
    root = tmp_path / "root"
    assert not (root / "var" / "lib" / "hermes-output.img").exists()
    assert not (root / "opt" / "data" / "output").exists(), (
        "the install created it, and it is empty"
    )
    assert "umount" not in (tmp_path / "calls.log").read_text(encoding="utf-8")


def test_the_uninstall_script_keeps_a_mount_point_directory_that_the_install_did_not_make(
    tmp_path: Path,
) -> None:
    _seed_uninstall_tree(tmp_path)
    state = tmp_path / "root" / "etc" / "hermes-podman" / "rollback.env"
    state.write_text(
        state.read_text(encoding="utf-8").replace("OUTPUT_DIR_CREATED=yes\n", ""), encoding="utf-8"
    )
    result = _run_uninstall(tmp_path, FAKE_MOUNTPOINT_EXIT="1")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "root" / "opt" / "data" / "output").exists(), "it existed before the install"


def test_a_busy_output_folder_does_not_stop_the_restore_and_the_script_exits_1(
    tmp_path: Path,
) -> None:
    paths = _seed_uninstall_tree(tmp_path)
    result = _run_uninstall(tmp_path, FAKE_UMOUNT_EXIT="1")
    assert result.returncode == 1
    assert "hermes-output.img" not in (tmp_path / "root" / "etc" / "fstab").read_text(
        encoding="utf-8"
    )
    assert "stop hermes and hermes-signal" in result.stderr
    assert stat.S_IMODE(paths["gate"].stat().st_mode) == 0o755


def test_purge_keeps_the_output_image_when_the_unmount_failed_and_says_so(tmp_path: Path) -> None:
    _seed_uninstall_tree(tmp_path)
    result = _run_uninstall(tmp_path, "--purge", FAKE_UMOUNT_EXIT="1")
    assert result.returncode == 1
    assert (tmp_path / "root" / "var" / "lib" / "hermes-output.img").exists()
    assert "hermes-output.img: " in result.stderr and "still mounted" in result.stderr


def test_purge_deletes_the_output_image_when_the_unmount_worked(tmp_path: Path) -> None:
    _seed_uninstall_tree(tmp_path)
    result = _run_uninstall(tmp_path, "--purge")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "root" / "var" / "lib" / "hermes-output.img").exists()


def test_a_failed_unmount_does_not_stop_the_restore_and_the_script_exits_1(tmp_path: Path) -> None:
    paths = _seed_uninstall_tree(tmp_path)
    result = _run_uninstall(tmp_path, FAKE_UMOUNT_EXIT="1")
    assert result.returncode == 1
    assert "could not unmount" in result.stderr
    assert stat.S_IMODE(paths["gate"].stat().st_mode) == 0o755, "the old modes are restored anyway"
    assert stat.S_IMODE(paths["searxng"].stat().st_mode) == 0o644


# The part of the install script that decides about sandboxes, volume and images, run against a fake podman.


def _install_fragment() -> str:
    text = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    start = text.index("# Hermes reuses a sandbox by label")
    end = text.index("# --- 8. Settings of the recurring check")
    return text[start:end]


def _run_fragment(tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    etc = tmp_path / "etc"
    etc.mkdir(exist_ok=True)
    hermes_dir = tmp_path / "hermes"
    hermes_dir.mkdir(exist_ok=True)
    if not (hermes_dir / "config.yaml").exists():
        (hermes_dir / "config.yaml").write_text(
            f'terminal:\n  docker_image: {_IMAGE}\n  docker_extra_args: ["--read-only"]\n',
            encoding="utf-8",
        )
    script = tmp_path / "fragment.sh"
    script.write_text(
        "set -euo pipefail\nDRY=0\n"
        f"ETC={etc}\nHERMES_DIR={hermes_dir}\nIMAGE={_IMAGE}\nSCRATCH_VOLUME=seshat_hermes_scratch\n"
        f'SCRATCH_OPTS="{_SCRATCH_OPTS}"\nPM=(podman --remote --url unix://x)\n'
        + _install_fragment(),
        encoding="utf-8",
    )
    env = {
        "PATH": f"{_fake_bin(tmp_path)}:{os.environ['PATH']}",
        "HOME": "/nonexistent",
        "FAKE_LOG": str(tmp_path / "calls.log"),
        **extra,
    }
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=False, env=env
    )


def _calls(tmp_path: Path) -> str:
    log = tmp_path / "calls.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def test_the_fingerprint_removes_every_sandbox_once_and_again_only_when_a_setting_changes(
    tmp_path: Path,
) -> None:
    first = _run_fragment(tmp_path, FAKE_PS_IDS="abc123\\ndef456")
    assert first.returncode == 0, first.stderr
    assert "fingerprint changed" in first.stdout
    assert "podman rm -f abc123 def456" in _calls(tmp_path)
    (tmp_path / "calls.log").write_text("", encoding="utf-8")
    second = _run_fragment(tmp_path, FAKE_PS_IDS="abc123")
    assert second.returncode == 0, second.stderr
    assert "fingerprint changed" not in second.stdout
    assert "podman rm" not in _calls(tmp_path), "nothing changed: the sandboxes stay"
    # A sandbox setting changes: the fingerprint changes and the sandboxes go again.
    config = tmp_path / "hermes" / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            '["--read-only"]', '["--read-only", "--memory", "1g"]'
        ),
        encoding="utf-8",
    )
    third = _run_fragment(tmp_path, FAKE_PS_IDS="abc123")
    assert "fingerprint changed" in third.stdout
    assert "podman rm -f abc123" in _calls(tmp_path)


def test_the_install_never_removes_a_volume_that_a_sandbox_mounts(tmp_path: Path) -> None:
    """The volume differs and a container mounts it: stop with an error, remove nothing."""
    first = _run_fragment(tmp_path)  # writes the fingerprint
    assert first.returncode == 0, first.stderr
    (tmp_path / "calls.log").write_text("", encoding="utf-8")
    result = _run_fragment(tmp_path, FAKE_VOLUME_OPTS="size=1m tmpfs tmpfs", FAKE_PS_IDS="abc123")
    assert result.returncode == 1
    assert "a sandbox mounts it" in result.stderr
    assert "volume rm" not in _calls(tmp_path)
    (tmp_path / "calls.log").write_text("", encoding="utf-8")
    free = _run_fragment(tmp_path, FAKE_VOLUME_OPTS="size=1m tmpfs tmpfs")
    assert free.returncode == 0, free.stderr
    assert "volume rm seshat_hermes_scratch" in _calls(tmp_path), (
        "no sandbox uses it: it is replaced"
    )
    assert "volume create" in _calls(tmp_path)


def test_the_install_removes_older_images_of_the_sandbox_repository_only(tmp_path: Path) -> None:
    old = "localhost/seshat-hermes-sandbox:python-3.12-old"
    other = "docker.io/library/other:1"
    result = _run_fragment(tmp_path, FAKE_IMAGE_LS=f"{_IMAGE}\\n{old}\\n{other}\\n")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert f"image rm {old}" in calls
    assert f"image rm {_IMAGE}" not in calls and "image rm docker.io" not in calls


# B1: root writes nothing below the store root, which the sandbox user owns.


def _root_writes_below_the_store(text: str) -> list[str]:
    """Lines that name a path below $DATA and do not run as the sandbox user."""
    bad = []
    for line in text.splitlines():
        code = line.split("#")[0]
        if re.search(r"\$DATA/|\$\{DATA\}/|data/tmp", code) and "setpriv" not in code:
            bad.append(line.strip())
    return bad


def test_root_writes_nothing_below_the_store_root_in_any_podman_script() -> None:
    for name in (
        "install-podman.sh",
        "uninstall-podman.sh",
        "hermes-podman-check",
        "hermes-podman-start",
    ):
        text = (_PODMAN / name).read_text(encoding="utf-8")
        # The mount point itself (`$DATA` alone, `"$DATA"`) is not below the root; "$SB_HOME/data" is allowed.
        assert _root_writes_below_the_store(text) == [], name
    install = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    assert re.search(r'setpriv --reuid "\$SB_UID".*mkdir -p -m 700 "\$DATA/tmp"', install)
    # A re-run must not flip the owner of a mounted store with `install -d`.
    assert 'mountpoint -q "$DATA" 2>/dev/null || run install -d' in install


def test_seeded_negative_the_store_write_check_flags_the_old_root_install() -> None:
    old = 'run install -d -o "$SB_USER" -g "$SB_USER" -m 700 "$DATA/tmp"'
    assert _root_writes_below_the_store(old) == [old]


def test_the_netblock_unit_wants_the_target_that_it_is_ordered_before() -> None:
    unit = _unit("hermes-podman-netblock.service")
    assert "network-pre.target" in unit["Unit/Wants"][0].split()
