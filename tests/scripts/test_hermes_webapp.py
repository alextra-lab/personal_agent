# ruff: noqa: D103
"""Static tests of the Hermes Webapp change (FRE-1842). No container runs here.

Design: docs/superpowers/specs/2026-12-13-hermes-webapp-design.md. The route and the Origin behaviour run in
tests/scripts/test_hermes_webapp_caddy.py (scratch containers). This file pins the files together: the two
pinned addresses, the sign-in settings, the managed overlay, the Caddy block, the secrets script and the
runbook, so that one cannot drift from the others.
"""

from __future__ import annotations

import ast
import ipaddress
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_CADDYFILE = _ROOT / "config" / "cloud-sim" / "Caddyfile"
_CLOUD = _ROOT / "docker-compose.cloud.yml"
_README = (_HERMES / "README.md").read_text(encoding="utf-8")

_CADDY_PIN = "10.209.0.2"
_HERMES_PIN = "10.209.0.3"
_SUBNET = "10.209.0.0/24"
_RANGE = "10.209.0.128/25"
_SOCKET_PATHS = {"/api/ws", "/api/host-terminal", "/api/pty", "/api/console"}


def _d(value: object) -> dict[str, object]:
    """Narrow a parsed YAML value to a mapping."""
    assert isinstance(value, dict), type(value)
    return value


def _l(value: object) -> list[object]:
    """Narrow a parsed YAML value to a list."""
    assert isinstance(value, list), type(value)
    return value


def _yaml(path: Path) -> dict[str, object]:
    return _d(yaml.safe_load(path.read_text(encoding="utf-8")))


_CONFIG = _yaml(_HERMES / "config.yaml")
_OVERLAY = _yaml(_HERMES / "managed-config.yaml")
_CLOUD_DOC = _yaml(_CLOUD)
_HERMES_DOC = _yaml(_HERMES / "docker-compose.yml")


# ---------------------------------------------------------------- the addresses and the pool


def test_the_two_pins_are_in_the_subnet_and_outside_the_pool() -> None:
    net = _d(_d(_CLOUD_DOC["networks"])["hermes-net"])
    assert net["name"] == "seshat_hermes_net"
    (raw_pool,) = _l(_d(net["ipam"])["config"])
    pool = _d(raw_pool)
    assert pool["subnet"] == _SUBNET
    assert pool["ip_range"] == _RANGE
    for pin in (_CADDY_PIN, _HERMES_PIN):
        assert ipaddress.ip_address(pin) in ipaddress.ip_network(str(pool["subnet"]))
        assert ipaddress.ip_address(pin) not in ipaddress.ip_network(str(pool["ip_range"]))
    assert ipaddress.ip_address("10.209.0.1") not in ipaddress.ip_network(str(pool["ip_range"]))


def test_caddy_is_pinned_on_the_hermes_network_and_hermes_is_pinned_next_to_it() -> None:
    caddy = _d(_d(_d(_CLOUD_DOC["services"])["caddy"])["networks"])
    assert _d(caddy["hermes-net"])["ipv4_address"] == _CADDY_PIN
    hermes = _d(_d(_d(_HERMES_DOC["services"])["hermes"])["networks"])
    assert _d(hermes["hermes-net"])["ipv4_address"] == _HERMES_PIN
    # `hindsight-link` (FRE-1856) is shared with Hindsight only. Caddy is not on it, so the guard needs no name for it.
    assert set(hermes) == {"hermes-net", "hermes-private", "hindsight-link"}, (
        "no other network for Hermes (the guard names the Caddy-facing subnets)"
    )
    assert "cloud-sim" in caddy, "Caddy keeps its tunnel network"


def test_only_caddy_and_hermes_are_pinned_on_the_hermes_network() -> None:
    pinned: set[str] = set()
    for doc in (_CLOUD_DOC, _HERMES_DOC):
        for name, raw in _d(doc["services"]).items():
            networks = _d(raw).get("networks")
            if isinstance(networks, dict) and any(
                isinstance(cfg, dict) and "ipv4_address" in cfg for cfg in networks.values()
            ):
                pinned.add(name)
    # `seshat-dev-broker` (FRE-1864) is pinned on cloud-sim for a different reason: Caddy REFUSES its
    # address (`broker_refuse`) and trusts nothing there. FRE-1244's risk is a container that takes
    # an address that someone trusts. A squatter on this address gains nothing (it is refused), and
    # the broker then fails to start, which is visible. See test_compose_no_hardcoded_container_ips.py.
    assert pinned == {"caddy", "hermes", "seshat-dev-broker"}


# ---------------------------------------------------------------- Hermes settings


def test_the_webapp_binds_hermes_own_pinned_address_and_not_all_addresses() -> None:
    webapp = _d(_CONFIG["webapp"])
    assert webapp["enabled"] is True
    assert webapp["host"] == _HERMES_PIN
    assert webapp["host"] not in ("0.0.0.0", "::", "")
    assert webapp["port"] == 9120


def test_the_public_url_comes_from_the_environment_and_no_host_is_in_git() -> None:
    assert _d(_CONFIG["webapp"])["public_url"] == "${HERMES_WEBAPP_PUBLIC_URL}"
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert not re.search(
        r"https?://[^\s\"']*\.(com|net|org|io|dev)\b", text.split("# 7. WEBAPP")[1]
    )


def test_the_trusted_proxy_is_exactly_the_pinned_caddy_address() -> None:
    proxies = _l(_d(_CONFIG["dashboard"])["trusted_proxies"])
    assert proxies == [_CADDY_PIN]
    for entry in proxies:
        assert isinstance(entry, str) and "/" not in entry and entry not in ("*", "0.0.0.0")


def test_the_shared_session_token_is_off_and_no_password_is_in_the_config() -> None:
    dashboard = _d(_CONFIG["dashboard"])
    assert dashboard["session_token_auth"] == {"enabled": False}
    assert "basic_auth" not in dashboard
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert "scrypt$" not in text
    assert "SESSION_TOKEN" not in text


def test_the_webapp_chat_gets_the_signal_toolset_list_and_nothing_wider() -> None:
    platforms = _d(_CONFIG["platform_toolsets"])
    assert platforms["cli"] == platforms["signal"]
    disabled = set(_l(_d(_CONFIG["agent"])["disabled_toolsets"]))
    assert disabled.isdisjoint(_l(platforms["cli"]))
    assert {"browser", "code_execution", "delegation", "computer_use"} <= disabled


def test_the_config_has_one_platform_toolsets_key() -> None:
    """PyYAML keeps the last of two equal keys without an error, so a second block would hide `signal`."""
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert len(re.findall(r"^platform_toolsets:", text, re.M)) == 1
    for key in ("webapp", "dashboard", "agent", "terminal"):
        assert len(re.findall(rf"^{key}:", text, re.M)) == 1, key


def test_no_session_cap_is_set_because_it_cannot_be_shown_to_bound_the_webapp() -> None:
    """`session.create` over the chat socket claims no slot (measured), so the cap would be a claim without proof."""
    assert "max_concurrent_sessions" not in _CONFIG


# ---------------------------------------------------------------- the managed overlay


def test_the_overlay_pins_the_backend_and_the_toolset_lists_and_equals_the_config() -> None:
    assert set(_OVERLAY) == {
        "terminal",
        "platform_toolsets",
        "agent",
        "memory",
        "skills",
        "hooks_auto_accept",
        "logging",
    }
    assert _d(_OVERLAY["terminal"])["backend"] == _d(_CONFIG["terminal"])["backend"] == "docker"
    assert _OVERLAY["platform_toolsets"] == _CONFIG["platform_toolsets"]
    assert _OVERLAY["agent"] == {"disabled_toolsets": _d(_CONFIG["agent"])["disabled_toolsets"]}


def test_the_overlay_pins_both_write_approvals_on_and_nothing_else_of_memory_and_skills() -> None:
    """FRE-1853: a Webapp `PUT /api/config` or `/memory approval off` must not turn an approval off."""
    # FRE-1856 added `memory.provider` to the overlay; tests/scripts/test_hermes_hindsight.py pins its value.
    assert _OVERLAY["memory"] == {"write_approval": True, "provider": "hindsight"}
    assert _OVERLAY["skills"] == {"write_approval": True}
    for section in ("memory", "skills"):
        assert _d(_CONFIG[section])["write_approval"] is True, section


def _pinned_keys_of_the_check() -> tuple[str, ...]:
    """Read PINNED_KEYS from check-overlay.py without running it (the script calls main() at import)."""
    tree = ast.parse((_HERMES / "check-overlay.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and [
            t.id for t in node.targets if isinstance(t, ast.Name)
        ] == ["PINNED_KEYS"]:
            value = ast.literal_eval(node.value)
            assert isinstance(value, tuple)
            return value
    raise AssertionError("PINNED_KEYS not found")


def test_the_overlay_check_pins_every_key_that_the_overlay_holds() -> None:
    keys = _pinned_keys_of_the_check()
    assert "memory.write_approval" in keys
    assert "skills.write_approval" in keys
    held = {
        f"{section}.{key}" if isinstance(body, dict) else section
        for section, body in _OVERLAY.items()
        for key in (_d(body) if isinstance(body, dict) else [section])
    }
    assert held == set(keys)


def test_the_overlay_pins_the_hook_consent_and_the_log_level_and_not_the_hooks_themselves() -> None:
    """FRE-1854: pin the hook consent and the log level, not `hooks.*`.

    hermes-config overwrites config.yaml before the overlay check runs, so a pinned `hooks.*`
    would make a rollback of config.yaml fail closed and stop Hermes.
    """
    assert _OVERLAY["hooks_auto_accept"] is False
    assert _CONFIG["hooks_auto_accept"] is False
    assert _OVERLAY["logging"] == {"level": "INFO"}
    assert _d(_CONFIG["logging"])["level"] == "INFO"
    assert "hooks" not in _OVERLAY
    keys = _pinned_keys_of_the_check()
    assert "hooks_auto_accept" in keys and "logging.level" in keys
    assert not [key for key in keys if key.startswith("hooks.")]


def test_the_overlay_does_not_pin_the_sandbox_settings_that_the_podman_change_edits() -> None:
    """FRE-1841 changes the other `terminal.*` keys in config.yaml. The overlay must not shadow them."""
    assert set(_d(_OVERLAY["terminal"])) == {"backend"}


def _services() -> dict[str, dict[str, object]]:
    return {name: _d(svc) for name, svc in _d(_HERMES_DOC["services"]).items()}


def _overlay_mount_ok(volumes: object) -> bool:
    """The long-form read-only bind that stops the start when the host file is missing.

    The short form `./file:/target:ro` makes Docker create a DIRECTORY for a missing source, and Hermes
    ignores an overlay that it cannot read, with only a warning.
    """
    for v in _l(volumes):
        if isinstance(v, dict) and v.get("target") == "/etc/hermes/config.yaml":
            return (
                v.get("type") == "bind"
                and v.get("source") == "./managed-config.yaml"
                and v.get("read_only") is True
                and _d(v["bind"]).get("create_host_path") is False
            )
    return False


def test_the_overlay_is_mounted_read_only_where_hermes_reads_it_and_the_lock_is_off() -> None:
    """FRE-1860: the overlay is the control. `HERMES_MANAGED` made the Webapp refuse every save."""
    services = _services()
    assert _overlay_mount_ok(services["hermes"]["volumes"])
    for name, svc in services.items():
        assert "HERMES_MANAGED" not in _d(svc.get("environment", {})), name
    for name, svc in services.items():
        mounts = [str(v) for v in _l(svc.get("volumes", []))]
        has = any("managed-config" in m for m in mounts)
        assert has is (name in ("hermes", "hermes-overlay-check")), name


def test_the_seeded_negative_of_the_mount_helper_refuses_the_short_form() -> None:
    short = ["./managed-config.yaml:/etc/hermes/config.yaml:ro"]
    assert not _overlay_mount_ok(short)
    long_but_creating = [
        {
            "type": "bind",
            "source": "./managed-config.yaml",
            "target": "/etc/hermes/config.yaml",
            "read_only": True,
            "bind": {"create_host_path": True},
        }
    ]
    assert not _overlay_mount_ok(long_but_creating)


def test_hermes_waits_for_the_overlay_check_and_a_running_hermes_is_checked_again() -> None:
    services = _services()
    gate = _d(_d(services["hermes"]["depends_on"])["hermes-overlay-check"])
    assert gate["condition"] == "service_completed_successfully"
    check = services["hermes-overlay-check"]
    assert _overlay_mount_ok(check["volumes"])
    assert check["user"] == "10001:10001", "the check must run as the user that runs Hermes"
    assert check["network_mode"] == "none" and check["restart"] == "no"
    assert "/opt/check-overlay.py" in " ".join(str(c) for c in _l(check["command"]))
    test = " ".join(str(t) for t in _l(_d(services["hermes"]["healthcheck"])["test"]))
    assert "check-overlay.py" in test and "setpriv --reuid=10001" in test
    for name in ("hermes", "hermes-overlay-check"):
        assert "./check-overlay.py:/opt/check-overlay.py:ro" in _l(services[name]["volumes"]), name


def _git_mode(path: Path) -> str:
    out = subprocess.run(
        ["git", "ls-files", "-s", "--", str(path.relative_to(_ROOT))],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.split()[0] if out.strip() else ""


@pytest.mark.parametrize("name", ["managed-config.yaml", "check-overlay.py"])
def test_the_overlay_files_can_be_read_by_uid_10001(name: str) -> None:
    """Hermes runs as uid 10001, which owns neither file. A mode of 600 would turn the overlay off silently."""
    path = _HERMES / name
    assert path.is_file()
    assert _git_mode(path) in ("100644", "100755"), "git stores a world-readable mode"
    assert stat.S_IMODE(path.stat().st_mode) & 0o044 == 0o044, "group and others can read it"


def test_no_service_mounts_a_container_runtime_socket_while_the_webapp_is_on() -> None:
    """FRE-1841: a signed-in Webapp user has a shell in `hermes`. With the Docker socket that is root on the host."""
    if _d(_CONFIG["webapp"])["enabled"] is not True:
        return
    for name, svc in _services().items():
        assert not _mounts_a_docker_socket(svc.get("volumes", [])), name
        assert "docker.sock" not in str(svc.get("environment", {})), name


def _mounts_a_docker_socket(volumes: object) -> bool:
    return "docker.sock" in yaml.safe_dump(volumes) or "/var/run/docker" in yaml.safe_dump(volumes)


def test_the_seeded_negative_of_the_socket_check_sees_the_docker_socket() -> None:
    assert _mounts_a_docker_socket(["/var/run/docker.sock:/var/run/docker.sock"])
    assert _mounts_a_docker_socket([{"type": "bind", "source": "/var/run/docker.sock"}])
    assert not _mounts_a_docker_socket([{"type": "bind", "source": "/run/hermes-podman"}])


def test_no_port_is_published_for_the_webapp() -> None:
    for name, svc in _services().items():
        assert "ports" not in svc, name


# ---------------------------------------------------------------- the overlay check, run for real (scratch)

_HERMES_IMAGE = "seshat-hermes:1.0.3"


def _have_hermes_image() -> bool:
    try:
        return (
            subprocess.run(
                ["docker", "image", "inspect", _HERMES_IMAGE],
                capture_output=True,
                check=False,
                timeout=60,
            ).returncode
            == 0
        )
    except OSError, subprocess.TimeoutExpired:
        return False


needs_image = pytest.mark.skipif(
    not _have_hermes_image(), reason="needs Docker and the Hermes image locally (no pull)"
)


def _run_overlay_check(overlay: Path) -> subprocess.CompletedProcess[str]:
    """Run docker/hermes/check-overlay.py as uid 10001 with `overlay` mounted where Hermes reads it."""
    return subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "10001:10001", "--cap-drop", "ALL",
            "--tmpfs", "/h:rw,mode=700,uid=10001,gid=10001",
            "-e", "HERMES_HOME=/h", "-e", "HERMES_MANAGED=true",
            "-v", f"{_HERMES / 'config.yaml'}:/seed/config.yaml:ro",
            "-v", f"{overlay}:/etc/hermes/config.yaml:ro",
            "-v", f"{_HERMES / 'check-overlay.py'}:/opt/check-overlay.py:ro",
            "--entrypoint", "/bin/sh", _HERMES_IMAGE,
            "-c", "cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && exec /opt/hermes/.venv/bin/python /opt/check-overlay.py",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )  # fmt: skip


def _overlay_file(tmp_path: Path, name: str, text: str, mode: int) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _without_section(text: str, section: str) -> str:
    """Drop one top-level section (its header and the indented lines below it) from a YAML text."""
    out: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.startswith(f"{section}:"):
            skipping = True
            continue
        if skipping and (line.startswith(" ") or not line.strip()):
            continue
        skipping = False
        out.append(line)
    return "\n".join(out) + "\n"


@needs_image
def test_the_overlay_check_passes_for_the_real_overlay_as_uid_10001(tmp_path: Path) -> None:
    good = _overlay_file(
        tmp_path, "good.yaml", (_HERMES / "managed-config.yaml").read_text(), 0o644
    )
    result = _run_overlay_check(good)
    assert result.returncode == 0, result.stdout + result.stderr[-300:]
    assert "ok the managed overlay is in force" in result.stdout


@needs_image
@pytest.mark.parametrize(
    ("case", "expect"),
    [
        ("bad_yaml", "cannot be loaded"),
        ("mode_600", "not readable by uid 10001"),
        ("directory", "not a regular file"),
        ("local_backend", "not docker"),
        ("no_toolset_pin", "does not pin platform_toolsets.cli"),
        ("no_memory_pin", "does not pin memory.write_approval"),
        ("no_skills_pin", "does not pin skills.write_approval"),
        ("memory_approval_off", "effective memory.write_approval is not true"),
        ("skills_approval_off", "effective skills.write_approval is not true"),
        # FRE-1856: the overlay pins the memory provider of the Hindsight trial.
        ("no_provider_pin", "does not pin memory.provider"),
        ("other_provider", "effective memory.provider is not hindsight"),
    ],
)
def test_seeded_negative_the_overlay_check_fails_closed_on_each_fault(
    tmp_path: Path, case: str, expect: str
) -> None:
    real = (_HERMES / "managed-config.yaml").read_text(encoding="utf-8")
    if case == "bad_yaml":
        overlay = _overlay_file(
            tmp_path, "o.yaml", "terminal: [unclosed\n  backend: docker\n", 0o644
        )
    elif case == "mode_600":
        overlay = _overlay_file(tmp_path, "o.yaml", real, 0o600)
    elif case == "directory":
        overlay = tmp_path / "o.yaml"
        overlay.mkdir()
        overlay.chmod(0o755)
    elif case == "local_backend":
        overlay = _overlay_file(
            tmp_path, "o.yaml", real.replace("backend: docker", "backend: local"), 0o644
        )
    elif case in ("no_memory_pin", "no_skills_pin"):
        section = "memory" if case == "no_memory_pin" else "skills"
        overlay = _overlay_file(tmp_path, "o.yaml", _without_section(real, section), 0o644)
    elif case in ("no_provider_pin", "other_provider"):
        pinned = "  provider: hindsight\n"
        assert pinned in real
        text = real.replace(
            pinned, "" if case == "no_provider_pin" else "  provider: holographic\n"
        )
        overlay = _overlay_file(tmp_path, "o.yaml", text, 0o644)
    elif case in ("memory_approval_off", "skills_approval_off"):
        section = "memory" if case == "memory_approval_off" else "skills"
        text = real.replace(
            f"{section}:\n  write_approval: true", f"{section}:\n  write_approval: false"
        )
        assert text != real
        overlay = _overlay_file(tmp_path, "o.yaml", text, 0o644)
    else:
        lines = [ln for ln in real.splitlines() if not ln.startswith("  cli:")]
        overlay = _overlay_file(tmp_path, "o.yaml", "\n".join(lines) + "\n", 0o644)
    result = _run_overlay_check(overlay)
    assert result.returncode == 1, (case, result.stdout, result.stderr[-300:])
    assert expect in result.stdout, (case, result.stdout)


# ---------------------------------------------------------------- the bump check


def test_the_bump_check_covers_the_webapp_list_and_the_overlay() -> None:
    text = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    assert '["platform_toolsets"]["cli"]' in text
    # the overlay is tried through the paths that Hermes reads at a start, not on a dict
    for name in (
        "load_hermes_dotenv",
        "apply_terminal_config_to_env",
        "load_config",
        "TERMINAL_ENV=local",
        "pinned_terminal_backend",
    ):
        assert name in text, name
    assert "apply_managed_overlay(" not in text
    assert "managed-config.yaml" in _README and "HERMES_MANAGED_DIR" in _README


# ---------------------------------------------------------------- the Caddy block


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


def _code(body: list[str]) -> list[str]:
    return [ln.strip() for ln in body if ln.strip() and not ln.strip().startswith("#")]


_HOST_KEY = "{$HERMES_WEB_HOST:hermes.example.com}:80"


def _web_block(text: str | None = None) -> list[str]:
    blocks = _blocks(text if text is not None else _CADDYFILE.read_text(encoding="utf-8"))
    assert _HOST_KEY in blocks, "the Hermes Webapp site block is missing"
    return _code(blocks[_HOST_KEY])


def test_the_hermes_guard_is_the_first_line_and_the_tunnel_guard_the_second() -> None:
    code = _web_block()
    assert code[0] == "import hermes_refuse"
    assert code[1] == "import tunnel_only"


def test_the_block_proxies_to_the_one_webapp_port_and_nowhere_else() -> None:
    code = _web_block()
    proxies = [ln for ln in code if ln.startswith("reverse_proxy")]
    assert proxies == ["reverse_proxy hermes:9120 {"]
    text = "\n".join(code)
    assert not re.search(r"hermes:(?!9120\b)\d+", text)
    assert "respond" in text and "redir" not in text


def test_the_proxy_handle_comes_after_every_refusal() -> None:
    code = _web_block()
    last_refusal = max(i for i, ln in enumerate(code) if ln.startswith("handle @cross_origin"))
    proxy = next(i for i, ln in enumerate(code) if ln.startswith("reverse_proxy"))
    assert last_refusal < proxy
    assert code.count("handle {") == 1


def test_the_proxy_sets_the_forwarded_headers_from_the_edge_and_cuts_no_stream() -> None:
    text = "\n".join(_web_block())
    assert "header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}" in text
    assert "header_up X-Forwarded-Proto https" in text
    assert "response_header_timeout" not in text and "flush_interval" not in text


def test_the_origin_refusals_cover_the_four_sockets_every_upgrade_and_every_unsafe_method() -> None:
    text = "\n".join(_web_block())
    for name in (
        "cross_origin_socket",
        "cross_origin_upgrade",
        "null_origin_socket",
        "null_origin_upgrade",
        "same_site_socket",
        "same_site_upgrade",
        "foreign_origin_write",
        "foreign_site_write",
    ):
        assert re.search(rf"handle @{name} \{{\s*respond \"Forbidden\" 403", text), name
    for name in ("cross_origin_socket", "null_origin_socket", "same_site_socket"):
        matcher = re.search(rf"@{name} \{{\n(.*?)\n\}}", text, re.S)
        assert matcher, name
        paths = re.search(r"path ([^\n]+)", matcher.group(1))
        assert paths and _SOCKET_PATHS <= set(paths.group(1).split()), name
    assert text.count("header Upgrade *") == 3
    for name in ("foreign_origin_write", "foreign_site_write"):
        matcher = re.search(rf"@{name} \{{\n(.*?)\n\}}", text, re.S)
        assert matcher, name
        methods = re.search(r"method ([A-Z ]+)\n", matcher.group(1))
        assert methods and {"POST", "PUT", "PATCH", "DELETE"} <= set(methods.group(1).split()), name
    assert text.count("not header Origin https://{http.request.host}") == 3
    assert text.count("Origin ^https?://") == 2
    # an unsafe method refuses any other Origin, `null` too: the match is on a present Origin, not on a scheme
    foreign = re.search(r"@foreign_origin_write \{\n(.*?)\n\}", text, re.S)
    assert foreign and "header Origin *" in foreign.group(1)
    assert "header Origin null" in text and "Sec-Fetch-Site same-site" in text


_LOG_DELETES = [
    "request>headers>Cf-Access-Client-Id delete",
    "request>headers>Cf-Access-Client-Secret delete",
    "request>headers>Cf-Access-Jwt-Assertion delete",
    "request>headers>Cookie delete",
    "request>headers>Authorization delete",
    "request>headers>Sec-Websocket-Protocol delete",
    "request>headers>X-Hermes-Window-Ticket delete",
    "resp_headers>Set-Cookie delete",
    "resp_headers>Sec-Websocket-Protocol delete",
]


def test_the_log_filter_removes_every_credential_and_the_ticket_query_values() -> None:
    text = "\n".join(_web_block())
    for line in _LOG_DELETES:
        assert line in text, line
    query = re.search(r"request>uri query \{(.*?)\}", text, re.S)
    assert "response>headers" not in text, "Caddy logs `resp_headers`, not `response>headers`"
    assert query and {
        "delete ticket",
        "delete token",
        "delete relay_ticket",
        "delete display_ticket",
    } <= {ln.strip() for ln in query.group(1).splitlines()}
    assert "wrap json" in text


def test_the_listener_scan_still_finds_no_unguarded_listener_with_the_new_block() -> None:
    """Every listener but :8600 refuses the Hermes subnet: the new block does it with its own first line."""
    blocks = _blocks(_CADDYFILE.read_text(encoding="utf-8"))
    for address, body in blocks.items():
        if not address or address.startswith("(") or address == ":8600":
            continue  # the global options block, a snippet, and the model listener
        code = _code(body)
        refuses = (
            code[0] == "import hermes_refuse"
            or "import tunnel_only" in code
            or any("remote_ip 172.25.0.0/16" in ln for ln in code)
        )
        assert refuses, address


def test_seeded_negative_the_block_checks_fail_on_a_block_with_the_faults() -> None:
    """Each fault that the tests above look for, put into a copy: the helpers must see it."""
    good = _CADDYFILE.read_text(encoding="utf-8")
    swapped = good.replace(
        "\timport hermes_refuse\n\timport tunnel_only\n\timport broker_refuse\n\t@cross_origin_socket",
        "\timport tunnel_only\n\timport hermes_refuse\n\timport broker_refuse\n\t@cross_origin_socket",
    )
    assert swapped != good and _web_block(swapped)[0] != "import hermes_refuse"
    wide = good.replace("reverse_proxy hermes:9120 {", "reverse_proxy hermes:9121 {")
    assert wide != good and _web_block(wide).count("reverse_proxy hermes:9120 {") == 0
    site = "\n" + _HOST_KEY + " {"
    head, tail = good.split(site)
    line = "\t\t\trequest>headers>Cf-Access-Client-Secret delete\n"
    unfiltered = head + site + tail.replace(line, "", 1)
    assert "request>headers>Cf-Access-Client-Secret delete" not in "\n".join(_web_block(unfiltered))


def test_the_cloud_compose_names_the_host_variable_with_a_placeholder_default() -> None:
    env = _d(_d(_d(_CLOUD_DOC["services"])["caddy"])["environment"])
    assert env["HERMES_WEB_HOST"] == "${HERMES_WEB_HOST:-hermes.example.com}"
    assert "HERMES_WEB_HOST" in (_ROOT / ".env.example").read_text(encoding="utf-8")


# ---------------------------------------------------------------- the secrets script

_SCRIPT = _HERMES / "write-env.sh"
_BOT = "+" + "1555" + "0100001"
_OWNER = "+" + "1555" + "0100002"
# A real-shaped scrypt hash of a throw-away password, with the `$` separators and base64 padding.
_HASH = "scrypt$16384$8$1$" + "c2FsdHNhbHRzYWx0c2FsdA==" + "$" + "a" * 43 + "="
_SECRET = "0123456789abcdef" * 4


def _fake_pass(tmp_path: Path, entries: dict[str, str]) -> Path:
    script = tmp_path / "fake-pass"
    cases = "\n".join(f"  \"{k}\") printf '%s\\n' '{v}' ;;" for k, v in entries.items())
    script.write_text(
        f'#!/usr/bin/env bash\n[ "$1" = show ] || exit 2\ncase "$2" in\n{cases}\n  *) exit 1 ;;\nesac\n',
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


def _run(
    tmp_path: Path, *, entries: dict[str, str] | None = None, source: str | None = None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    base = {
        "hermes/signal-number": _BOT,
        "hermes/owner-number": _OWNER,
        "hermes/webapp-username": "owner",
        "hermes/webapp-password-hash": _HASH,
        "hermes/webapp-secret": _SECRET,
        # The three vendor keys (FRE-1845, FRE-2049); tests/scripts/test_hermes_signal.py tests them in depth.
        "hermes/ANTHROPIC-API-KEY": "ant-fake",
        "hermes/OPENAI-API-KEY": "oai-fake",
        "hermes/SCALEWAY_SECRET_KEY": "scw-fake",
    }
    src = tmp_path / "seshat.env"
    src.write_text(
        source
        if source is not None
        else "AGENT_EXA_API_KEY=exa-fake\nAGENT_BRAVE_API_KEY=brave-fake\nHERMES_WEB_HOST=hermes.scratch.test\n",
        encoding="utf-8",
    )
    out = tmp_path / "out" / ".env.hermes"
    out.parent.mkdir()
    env = {
        **os.environ,
        "PASS_BIN": str(_fake_pass(tmp_path, {**base, **(entries or {})})),
        "SESHAT_ENV_FILE": str(src),
        "HERMES_ENV_FILE": str(out),
    }
    proc = subprocess.run(
        ["bash", str(_SCRIPT)], capture_output=True, text=True, env=env, check=False
    )
    return proc, out


def _values(out: Path) -> dict[str, str]:
    return dict(ln.split("=", 1) for ln in out.read_text(encoding="utf-8").splitlines())


def test_the_script_writes_the_webapp_values_and_the_public_url_from_the_one_host_variable(
    tmp_path: Path,
) -> None:
    proc, out = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    values = _values(out)
    assert values["HERMES_WEBAPP_PUBLIC_URL"] == "'https://hermes.scratch.test'"
    assert values["HERMES_DASHBOARD_BASIC_AUTH_USERNAME"] == "'owner'"
    assert values["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH"] == f"'{_HASH}'"
    assert values["HERMES_DASHBOARD_BASIC_AUTH_SECRET"] == f"'{_SECRET}'"
    assert "11 variables" in proc.stdout


def test_the_script_prints_no_webapp_value(tmp_path: Path) -> None:
    proc, _ = _run(tmp_path)
    shown = proc.stdout + proc.stderr
    for secret in (_HASH, _SECRET, "scrypt", "hermes.scratch.test"):
        assert secret not in shown


@pytest.mark.skipif(
    shutil.which("docker") is None, reason="needs the docker CLI (compose renders the file)"
)
def test_compose_reads_the_hash_dollar_signs_literally(tmp_path: Path) -> None:
    """The env file holds `$` characters. The single quotes keep compose from expanding them (measured)."""
    proc, out = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    render = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker/hermes/docker-compose.yml",
            "config",
            "--format",
            "json",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "HERMES_ENV_FILE": str(out), "HINDSIGHT_ENV_FILE": str(out)},
        check=False,
    )
    assert render.returncode == 0, render.stderr[-300:]
    import json

    env = json.loads(render.stdout)["services"]["hermes"]["environment"]
    # `compose config` prints a literal `$` as `$$` (its own escape). An expanded `$16384` would be empty.
    assert env["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH"] == _HASH.replace("$", "$$")


@pytest.mark.parametrize(
    ("entries", "source", "name"),
    [
        ({"hermes/webapp-username": ""}, None, "hermes/webapp-username"),
        ({"hermes/webapp-username": "bad name"}, None, "hermes/webapp-username"),
        ({"hermes/webapp-password-hash": ""}, None, "hermes/webapp-password-hash"),
        ({"hermes/webapp-password-hash": "plaintext-password"}, None, "scrypt hash"),
        ({"hermes/webapp-password-hash": "scrypt$1$2$3$x"}, None, "scrypt hash"),
        ({"hermes/webapp-secret": "short"}, None, "hermes/webapp-secret"),
        ({"hermes/webapp-secret": "g" * 31}, None, "hermes/webapp-secret"),
        ({}, "AGENT_EXA_API_KEY=e\nAGENT_BRAVE_API_KEY=b\n", "HERMES_WEB_HOST"),
        (
            {},
            "AGENT_EXA_API_KEY=e\nAGENT_BRAVE_API_KEY=b\nHERMES_WEB_HOST=hermes.example.com\n",
            "placeholder",
        ),
        (
            {},
            "AGENT_EXA_API_KEY=e\nAGENT_BRAVE_API_KEY=b\nHERMES_WEB_HOST=https://x.scratch.test\n",
            "host name",
        ),
        ({}, "AGENT_EXA_API_KEY=e\nAGENT_BRAVE_API_KEY=b\nHERMES_WEB_HOST=nodot\n", "host name"),
    ],
)
def test_the_script_refuses_a_missing_or_malformed_webapp_value_and_writes_nothing(
    tmp_path: Path, entries: dict[str, str], source: str | None, name: str
) -> None:
    proc, out = _run(tmp_path, entries=entries, source=source)
    assert proc.returncode != 0
    assert name in proc.stderr
    assert not out.exists()
    for secret in (_HASH, _SECRET, "plaintext-password"):
        assert secret not in proc.stdout + proc.stderr


# ---------------------------------------------------------------- the runbook


def _deploy_section() -> str:
    assert "## Webapp: deploy" in _README
    return _README.split("## Webapp: deploy", 1)[1].split("\n## ", 1)[0]


def test_the_runbook_states_the_podman_gate_and_the_five_conditions_before_the_steps() -> None:
    deploy = _deploy_section()
    gate, steps = deploy.find("FRE-1841"), deploy.find("\n0. ")
    assert 0 <= gate < steps
    assert "docker.sock" in deploy[:steps]
    row = next(r for r in _README.splitlines() if r.startswith("| AC-6a"))
    for condition in ("dedicated user", "docker` group", "no read access", "no network", "limits"):
        assert condition in row, condition


def test_the_first_deploy_step_is_to_merge_only_inside_the_deploy_window() -> None:
    steps = _deploy_section().split("Order (master). Never print a secret.", 1)[1]
    first = steps.lstrip().split("\n1. ", 1)[0]
    assert first.startswith("0. ") and "only inside the deploy window" in first


def test_step_five_validates_the_caddyfile_on_the_pinned_image_before_it_removes_anything() -> None:
    step5 = _deploy_section().split("\n5. ", 1)[1].split("\n6. ", 1)[0]
    assert step5.index("caddy validate") < step5.index("docker network rm")
    assert step5.index("caddy validate") < step5.index("docker stop cloud-sim-caddy")
    assert "--network none" in step5 and "STOP" in step5
    assert 'HERMES_WEB_HOST="$HOST"' in step5 and "example.com" not in step5.split("docker stop")[0]
    assert "Valid configuration" in step5


def test_step_five_has_an_exact_rollback_to_the_old_files_and_the_old_network() -> None:
    deploy = _deploy_section()
    rollback = deploy.split("Rollback of this step", 1)[1].split("\n6. ", 1)[0]
    # Each step runs in its own shell: the old commit is computed again inside the rollback block
    assert "OLD=" in rollback and "mergeCommit" in rollback and "^1" in rollback
    assert rollback.index("OLD=") < rollback.index('git checkout "$OLD"')
    assert 'git checkout "$OLD" -- docker-compose.cloud.yml config/cloud-sim/Caddyfile' in rollback
    assert "docker network rm seshat_hermes_net" in rollback
    assert rollback.index("docker network rm") < rollback.index("git checkout")
    assert "up -d --no-deps caddy" in rollback


def test_the_live_checks_name_the_podman_probes_the_overlay_check_and_the_spoofed_address() -> None:
    checks = _README.split("## Webapp: live checks", 1)[1].split("\n## ", 1)[0]
    row = next(r for r in checks.splitlines() if r.startswith("| AC-6a"))
    for probe in ("AC-1", "AC-2", "AC-3", "AC-4", "canary", "AC-10 to AC-12", "net-block"):
        assert probe in row, probe
    assert "AC-6e" in checks and "AC-7b" in checks and "hermes-overlay-check" in checks
    assert "| AC-9 | With the token headers" not in checks
    assert "CF-Connecting-IP" in checks


def test_the_public_docs_state_no_env_mode_and_no_free_memory_figure() -> None:
    design = (_ROOT / "docs/superpowers/specs/2026-12-13-hermes-webapp-design.md").read_text(
        "utf-8"
    )
    for text in (_README.split("# Webapp (FRE-1842)", 1)[1], design):
        assert "mode 664" not in text and "-rw-rw-r--" not in text
        assert not re.search(r"\d+ MB free|\d+(\.\d+)? GB available", text)


def test_the_docs_say_eleven_variables_and_no_doc_says_eight_or_four() -> None:
    """FRE-1845 added the four vendor keys to the eight of FRE-1842; FRE-2049 took the OVH key out again."""
    config = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    compose = (_HERMES / "docker-compose.yml").read_text(encoding="utf-8")
    script = (_HERMES / "write-env.sh").read_text(encoding="utf-8")
    assert (
        "eleven variables" in config
        and "eleven variables" in compose
        and "eleven variables" in script
    )
    assert "eight variables" not in config + compose + script + _README
    assert "8 variables" not in script + _README
    assert "writes four variables" not in _README and "with four variables" not in _README
    assert _README.count("eleven variables") >= 3


def test_an_empty_public_url_is_documented_as_leaving_the_listener_up() -> None:
    config = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert "keeps the Webapp off" not in config
    assert "Only `webapp.enabled: false` turns it off" in config


def test_the_runbook_lists_the_cloudflare_objects_with_placeholders_only() -> None:
    assert "## Webapp: Cloudflare objects" in _README
    section = _README.split("## Webapp: Cloudflare objects")[1].split("\n## ")[0]
    assert "<hermes-hostname>" in section and "<tunnel-id>" in section
    for needed in (
        "CNAME",
        "http://caddy:80",
        "Service Auth",
        "session duration",
        "Rocket Loader",
        "Bypass cache",
    ):
        assert needed.lower() in section.lower(), needed
    assert not re.search(r"https?://(?!caddy)[a-z0-9.-]+\.(com|net|org|io|dev)\b", section)
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", section), "no email address"


def test_the_runbook_sets_the_password_without_printing_it_and_checks_the_live_acs() -> None:
    assert "## Webapp: the password" in _README
    pw = _README.split("## Webapp: the password")[1].split("\n## ")[0]
    assert "IFS= read -rs" in pw and "pass insert" in pw and "--network none" in pw
    assert 'echo "$PW"' not in pw
    assert "## Webapp: live checks" in _README
    checks = _README.split("## Webapp: live checks")[1].split("\n## ")[0]
    for ac in range(1, 9):
        assert f"AC-{ac}" in checks, ac
    assert "## Webapp: rollback" in _README


def test_the_runbook_stores_a_hash_only_when_it_has_the_scrypt_shape() -> None:
    """A failed hash container must never overwrite a good hash in `pass` with an empty one."""
    section = _README.split("## Webapp: the password", 1)[1].split("## Webapp:", 1)[0]
    assert "H=$(printf" in section and 'case "$H" in scrypt' in section
    assert (
        "docker run --rm -i --network none" in section.split("case", 1)[0]
    )  # the hash is captured first


def test_the_deploy_steps_warn_that_a_routine_deploy_after_the_merge_stops_caddy() -> None:
    """Measured with scratch objects: a changed ip_range with a peer attached stops the service and fails."""
    section = _README.split("## Webapp: deploy", 1)[1].split("## Webapp:", 1)[0]
    assert "steps 3 to 8 in one window" in section
    assert "active endpoints" in section and "make deploy" in section


# --- FRE-1860: hermes-config seeds config.yaml once; the Webapp saves into the live file ---


def _run_config_job(
    tmp_path: Path, *, live: str | None, reseed: str | None
) -> tuple[Path, list[str]]:
    """Run the real `hermes-config` command string in a shell, on a scratch data and seed directory.

    `/opt/data` and `/seed` are rewritten to scratch paths and `$$` (the compose escape) to `$`. `chown` is a
    stub that logs its arguments (the test user is not root). Returns the data directory and the chown log.
    """
    data, seed, bin_dir = tmp_path / "data", tmp_path / "seed", tmp_path / "bin"
    for d in (data, seed / "hindsight", bin_dir):
        d.mkdir(parents=True)
    (seed / "config.yaml").write_text("repo: config\n", encoding="utf-8")
    (seed / "SOUL.md").write_text("repo: soul\n", encoding="utf-8")
    (seed / "shell-hooks-allowlist.json").write_text("{}\n", encoding="utf-8")
    (seed / "hindsight" / "config.json").write_text("{}\n", encoding="utf-8")
    if live is not None:
        (data / "config.yaml").write_text(live, encoding="utf-8")
    # The three persona and consent seeds may hold an older copy: they must be replaced at every run.
    (data / "SOUL.md").write_text("old soul\n", encoding="utf-8")
    log = tmp_path / "chown.log"
    stub = bin_dir / "chown"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n', encoding="utf-8")
    stub.chmod(0o755)
    command = _command_text_of("hermes-config").replace("$$", "$")
    command = re.sub(
        r"/opt/data|/seed", lambda m: str(data if m.group() == "/opt/data" else seed), command
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HERMES_UID": "10001",
        "HINDSIGHT_UID": "1000",
    }
    if reseed is not None:
        env["HERMES_CONFIG_RESEED"] = reseed
    result = subprocess.run(
        ["/bin/sh", "-c", command], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return data, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _command_text_of(service: str) -> str:
    command = _d(_services()[service])["command"]
    return " ".join(str(c) for c in _l(command))


def _assert_other_seeds_copied(data: Path) -> None:
    assert (data / "SOUL.md").read_text(encoding="utf-8") == "repo: soul\n"
    assert (data / "shell-hooks-allowlist.json").read_text(encoding="utf-8") == "{}\n"
    assert (data / "hindsight" / "config.json").read_text(encoding="utf-8") == "{}\n"
    assert stat.S_IMODE((data / "shell-hooks-allowlist.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((data / "hindsight" / "config.json").stat().st_mode) == 0o600


def test_hermes_config_copies_config_yaml_when_the_volume_has_none(tmp_path: Path) -> None:
    data, chowns = _run_config_job(tmp_path, live=None, reseed=None)
    assert (data / "config.yaml").read_text(encoding="utf-8") == "repo: config\n"
    # Hermes (uid 10001) must be able to write it: owner and mode are set, as for the other seeds.
    assert f"10001:10001 {data}/config.yaml" in chowns
    assert stat.S_IMODE((data / "config.yaml").stat().st_mode) == 0o640
    assert not (data / "config.yaml.before-reseed").exists()
    _assert_other_seeds_copied(data)


def test_hermes_config_keeps_a_saved_config_yaml_at_a_plain_up_and_still_copies_the_other_seeds(
    tmp_path: Path,
) -> None:
    """The seeded negative of the old behaviour: `cp` at every `up` would give "repo: config" here."""
    data, chowns = _run_config_job(tmp_path, live="saved: in the webapp\n", reseed=None)
    assert (data / "config.yaml").read_text(encoding="utf-8") == "saved: in the webapp\n"
    assert not (data / "config.yaml.before-reseed").exists()
    assert not [c for c in chowns if c.endswith("/config.yaml")]
    _assert_other_seeds_copied(data)


@pytest.mark.parametrize("value", ["", "0", "true", "yes", "11"])
def test_hermes_config_reseed_switch_needs_exactly_one(tmp_path: Path, value: str) -> None:
    data, _ = _run_config_job(tmp_path, live="saved: in the webapp\n", reseed=value)
    assert (data / "config.yaml").read_text(encoding="utf-8") == "saved: in the webapp\n"


def test_hermes_config_reseed_switch_copies_the_repo_file_again_and_keeps_the_old_one(
    tmp_path: Path,
) -> None:
    data, chowns = _run_config_job(tmp_path, live="saved: in the webapp\n", reseed="1")
    assert (data / "config.yaml").read_text(encoding="utf-8") == "repo: config\n"
    assert (data / "config.yaml.before-reseed").read_text(
        encoding="utf-8"
    ) == "saved: in the webapp\n"
    assert f"10001:10001 {data}/config.yaml" in chowns
    _assert_other_seeds_copied(data)


def test_the_reseed_switch_is_not_set_anywhere_in_the_compose_file() -> None:
    """A plain `up` must never see it: only `run -e` on the command line sets it."""
    for name, svc in _services().items():
        assert "HERMES_CONFIG_RESEED" not in _d(svc.get("environment", {})), name
    source = (_HERMES / "docker-compose.yml").read_text(encoding="utf-8")
    assert not re.search(r"^\s*HERMES_CONFIG_RESEED\s*:", source, re.M)
    assert "HERMES_CONFIG_RESEED=1 hermes-config" in _README
