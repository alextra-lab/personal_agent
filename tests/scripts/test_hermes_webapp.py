# ruff: noqa: D103
"""Static tests of the Hermes Webapp change (FRE-1842). No container runs here.

Design: docs/superpowers/specs/2026-12-13-hermes-webapp-design.md. The route and the Origin behaviour run in
tests/scripts/test_hermes_webapp_caddy.py (scratch containers). This file pins the files together: the two
pinned addresses, the sign-in settings, the managed overlay, the Caddy block, the secrets script and the
runbook, so that one cannot drift from the others.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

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


def _yaml(path: Path) -> dict[str, Any]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


_CONFIG = _yaml(_HERMES / "config.yaml")
_OVERLAY = _yaml(_HERMES / "managed-config.yaml")
_CLOUD_DOC = _yaml(_CLOUD)
_HERMES_DOC = _yaml(_HERMES / "docker-compose.yml")


# ---------------------------------------------------------------- the addresses and the pool


def test_the_two_pins_are_in_the_subnet_and_outside_the_pool() -> None:
    net = _CLOUD_DOC["networks"]["hermes-net"]
    assert net["name"] == "seshat_hermes_net"
    (pool,) = net["ipam"]["config"]
    assert pool["subnet"] == _SUBNET
    assert pool["ip_range"] == _RANGE
    for pin in (_CADDY_PIN, _HERMES_PIN):
        assert ipaddress.ip_address(pin) in ipaddress.ip_network(pool["subnet"])
        assert ipaddress.ip_address(pin) not in ipaddress.ip_network(pool["ip_range"])
    assert ipaddress.ip_address("10.209.0.1") not in ipaddress.ip_network(pool["ip_range"])


def test_caddy_is_pinned_on_the_hermes_network_and_hermes_is_pinned_next_to_it() -> None:
    caddy = _CLOUD_DOC["services"]["caddy"]["networks"]
    assert caddy["hermes-net"]["ipv4_address"] == _CADDY_PIN
    hermes = _HERMES_DOC["services"]["hermes"]["networks"]
    assert hermes["hermes-net"]["ipv4_address"] == _HERMES_PIN
    assert set(hermes) == {"hermes-net", "hermes-private"}, (
        "no new network for Hermes (the guard names one subnet)"
    )
    assert "cloud-sim" in caddy, "Caddy keeps its tunnel network"


def test_only_caddy_and_hermes_are_pinned_on_the_hermes_network() -> None:
    pinned = {
        name
        for doc in (_CLOUD_DOC, _HERMES_DOC)
        for name, svc in doc["services"].items()
        if isinstance(svc.get("networks"), dict)
        and any(isinstance(cfg, dict) and "ipv4_address" in cfg for cfg in svc["networks"].values())
    }
    assert pinned == {"caddy", "hermes"}


# ---------------------------------------------------------------- Hermes settings


def test_the_webapp_binds_hermes_own_pinned_address_and_not_all_addresses() -> None:
    webapp = _CONFIG["webapp"]
    assert webapp["enabled"] is True
    assert webapp["host"] == _HERMES_PIN
    assert webapp["host"] not in ("0.0.0.0", "::", "")
    assert webapp["port"] == 9120


def test_the_public_url_comes_from_the_environment_and_no_host_is_in_git() -> None:
    assert _CONFIG["webapp"]["public_url"] == "${HERMES_WEBAPP_PUBLIC_URL}"
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert not re.search(
        r"https?://[^\s\"']*\.(com|net|org|io|dev)\b", text.split("# 7. WEBAPP")[1]
    )


def test_the_trusted_proxy_is_exactly_the_pinned_caddy_address() -> None:
    proxies = _CONFIG["dashboard"]["trusted_proxies"]
    assert proxies == [_CADDY_PIN]
    for entry in proxies:
        assert "/" not in entry and entry not in ("*", "0.0.0.0")


def test_the_shared_session_token_is_off_and_no_password_is_in_the_config() -> None:
    assert _CONFIG["dashboard"]["session_token_auth"] == {"enabled": False}
    assert "basic_auth" not in _CONFIG["dashboard"]
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert "scrypt$" not in text
    assert "SESSION_TOKEN" not in text


def test_the_webapp_chat_gets_the_signal_toolset_list_and_nothing_wider() -> None:
    platforms = _CONFIG["platform_toolsets"]
    assert platforms["cli"] == platforms["signal"]
    disabled = set(_CONFIG["agent"]["disabled_toolsets"])
    assert disabled.isdisjoint(platforms["cli"])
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
    assert set(_OVERLAY) == {"terminal", "platform_toolsets", "agent"}
    assert _OVERLAY["terminal"]["backend"] == _CONFIG["terminal"]["backend"] == "docker"
    assert _OVERLAY["platform_toolsets"] == _CONFIG["platform_toolsets"]
    assert _OVERLAY["agent"] == {"disabled_toolsets": _CONFIG["agent"]["disabled_toolsets"]}


def test_the_overlay_does_not_pin_the_sandbox_settings_that_the_podman_change_edits() -> None:
    """FRE-1841 changes the other `terminal.*` keys in config.yaml. The overlay must not shadow them."""
    assert set(_OVERLAY["terminal"]) == {"backend"}


def test_the_overlay_is_mounted_read_only_where_hermes_reads_it_and_managed_mode_is_on() -> None:
    hermes = _HERMES_DOC["services"]["hermes"]
    assert "./managed-config.yaml:/etc/hermes/config.yaml:ro" in hermes["volumes"]
    assert hermes["environment"]["HERMES_MANAGED"] == "true"
    other_mounts = [
        v
        for name, s in _HERMES_DOC["services"].items()
        if name != "hermes"
        for v in s.get("volumes", [])
    ]
    assert not any("managed-config" in str(v) for v in other_mounts)


def test_no_port_is_published_for_the_webapp() -> None:
    for name, svc in _HERMES_DOC["services"].items():
        assert "ports" not in svc, name


# ---------------------------------------------------------------- the bump check


def test_the_bump_check_covers_the_webapp_list_and_the_overlay() -> None:
    text = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    assert '["platform_toolsets"]["cli"]' in text
    assert "apply_managed_overlay" in text and "pinned_terminal_backend" in text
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
        "\timport hermes_refuse\n\timport tunnel_only\n\t@cross_origin_socket",
        "\timport tunnel_only\n\timport hermes_refuse\n\t@cross_origin_socket",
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
    env = _CLOUD_DOC["services"]["caddy"]["environment"]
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
    assert "8 variables" in proc.stdout


def test_the_script_prints_no_webapp_value(tmp_path: Path) -> None:
    proc, _ = _run(tmp_path)
    shown = proc.stdout + proc.stderr
    for secret in (_HASH, _SECRET, "scrypt", "hermes.scratch.test"):
        assert secret not in shown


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
        env={**os.environ, "HERMES_ENV_FILE": str(out)},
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


def test_the_runbook_has_the_hard_gate_on_the_podman_change_before_the_deploy_steps() -> None:
    assert "## Webapp: deploy" in _README
    deploy = _README.split("## Webapp: deploy")[1]
    gate = deploy.find("FRE-1841")
    assert 0 <= gate < deploy.find("1.")
    assert "Do not deploy" in deploy[:600] or "DO NOT deploy" in deploy[:600]
    for condition in ("docker` group", "uid-based", "memory"):
        assert condition in deploy[:2500], condition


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
    assert "read -rs" in pw and "pass insert" in pw and "--network none" in pw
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
