# ruff: noqa: D103
"""Guards for the dev-agent network and its egress proxy (ADR-0159 D4.1, D4.2, D4.5; FRE-1682).

The dev-agent network has no route out. Its only exit is one proxy that forwards to one host.
These checks read the compose file and the Squid config as text and fail when a change opens a
second exit. The live proof is `make dev-agent-verify`. Static, no Docker needed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_COMPOSE = _ROOT / "docker-compose.cloud.yml"
_SQUID = _ROOT / "docker" / "dev-agent" / "squid.conf"
_PROXY = "dev-agent-proxy"
_BROKER = "seshat-dev-broker"


@pytest.fixture(scope="module")
def compose() -> dict[str, object]:
    data = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _networks_of(service: dict[str, object]) -> set[str]:
    networks = service.get("networks", {})
    if isinstance(networks, dict):
        return set(networks)
    assert isinstance(networks, list)
    return {str(n) for n in networks}


def test_dev_agent_network_is_internal(compose: dict[str, object]) -> None:
    networks = compose["networks"]
    assert isinstance(networks, dict)
    assert networks["dev-agent"]["internal"] is True


def test_the_egress_network_is_not_internal(compose: dict[str, object]) -> None:
    networks = compose["networks"]
    assert isinstance(networks, dict)
    assert not networks["dev-agent-egress"].get("internal", False)


def test_only_the_proxy_and_the_broker_join_dev_agent(compose: dict[str, object]) -> None:
    """ADR-0159 D4.2: two containers join dev-agent from compose. Agent containers are per job."""
    services = compose["services"]
    assert isinstance(services, dict)
    members = {name for name, svc in services.items() if "dev-agent" in _networks_of(svc)}
    assert members == {_PROXY, _BROKER}


def test_only_the_proxy_joins_the_egress_network(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    members = {name for name, svc in services.items() if "dev-agent-egress" in _networks_of(svc)}
    assert members == {_PROXY}


def test_the_proxy_is_on_those_two_networks_only(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    assert _networks_of(services[_PROXY]) == {"dev-agent", "dev-agent-egress"}


def test_the_proxy_has_the_dev_agent_alias(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    assert _PROXY in services[_PROXY]["networks"]["dev-agent"]["aliases"]


def test_the_proxy_is_hardened_and_holds_nothing(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    proxy = services[_PROXY]
    assert proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"]
    assert any(str(o).startswith("no-new-privileges") for o in proxy["security_opt"])
    for forbidden in ("ports", "volumes", "env_file", "privileged", "cap_add", "depends_on"):
        assert forbidden not in proxy, forbidden
    assert "docker.sock" not in yaml.safe_dump(proxy)
    assert not proxy.get("environment")


def test_the_proxy_sets_no_static_address_and_no_container_name(
    compose: dict[str, object],
) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    proxy_text = yaml.safe_dump(services[_PROXY])
    assert "ipv4_address" not in proxy_text
    assert "container_name" not in services[_PROXY]


def _squid_lines(path: Path = _SQUID) -> list[str]:
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


_PYPI_ACL = "acl pypi_hosts dstdomain -n pypi.org files.pythonhosted.org"
# ADR-0159 Amendment 2, B4.1 (FRE-1964, FRE-1967): the crate files and the Go module proxy are on both
# proxies. The sparse index and the Go checksum database are on the agent's proxy only.
_CRATE_FILES_ACL = "acl crate_files dstdomain -n static.crates.io"
_CRATE_INDEX_ACL = "acl crate_index dstdomain -n index.crates.io"
_GO_MODULES_ACL = "acl go_modules dstdomain -n proxy.golang.org"
_GO_CHECKSUMS_ACL = "acl go_checksums dstdomain -n sum.golang.org"


def test_squid_access_rules_in_order() -> None:
    rules = [ln for ln in _squid_lines() if ln.startswith("http_access")]
    assert rules == [
        "http_access deny !CONNECT",
        "http_access deny numeric_authority",
        "http_access deny !tls_port",
        "http_access allow npm_registry",
        "http_access allow crate_index",
        "http_access allow pypi_hosts",
        "http_access allow crate_files",
        "http_access allow go_modules",
        "http_access allow go_checksums",
        "http_access deny all",
    ]


def test_squid_allows_the_npm_host_the_pypi_hosts_the_crate_hosts_and_the_go_hosts_without_a_reverse_lookup() -> (
    None
):
    """ADR-0159 A4.1, B4.1: seven host names, by name only, and no wildcard or subdomain."""
    acls = [ln for ln in _squid_lines() if ln.startswith("acl ")]
    registry = [ln for ln in acls if ln.startswith("acl npm_registry ")]
    assert registry == ["acl npm_registry dstdomain -n registry.npmjs.org"]
    assert [ln for ln in acls if ln.startswith("acl pypi_hosts ")] == [_PYPI_ACL]
    assert [ln for ln in acls if ln.startswith("acl crate_index ")] == [_CRATE_INDEX_ACL]
    assert [ln for ln in acls if ln.startswith("acl crate_files ")] == [_CRATE_FILES_ACL]
    assert [ln for ln in acls if ln.startswith("acl go_modules ")] == [_GO_MODULES_ACL]
    assert [ln for ln in acls if ln.startswith("acl go_checksums ")] == [_GO_CHECKSUMS_ACL]
    numeric = [ln for ln in acls if ln.startswith("acl numeric_authority ")]
    assert len(numeric) == 1 and " -n " in numeric[0]
    assert [ln for ln in acls if ln.startswith("acl tls_port ")] == ["acl tls_port port 443"]
    assert len([ln for ln in acls if "dstdomain" in ln]) == 6


def test_squid_keeps_no_cache_and_no_second_listener() -> None:
    lines = _squid_lines()
    assert lines.count("cache deny all") == 1
    assert [ln for ln in lines if ln.startswith("http_port")] == ["http_port 3128"]
    assert not [ln for ln in lines if ln.startswith(("https_port", "tcp_outgoing", "cache_peer"))]


# ── The fetch network and its proxy (ADR-0159 A4.2; FRE-1825) ─────────────────────────────────

_FETCH_SQUID = _ROOT / "docker" / "dev-agent" / "squid-fetch.conf"
_FETCH_PROXY = "dev-fetch-proxy"


def test_the_fetch_squid_allows_only_the_pypi_hosts_the_crate_files_host_and_the_go_module_proxy() -> (
    None
):
    """ADR-0159 B4.1: the fetch network has no npm host, no crate index and no Go checksum database."""
    lines = _squid_lines(_FETCH_SQUID)
    assert [ln for ln in lines if ln.startswith("http_access")] == [
        "http_access deny !CONNECT",
        "http_access deny numeric_authority",
        "http_access deny !tls_port",
        "http_access allow pypi_hosts",
        "http_access allow crate_files",
        "http_access allow go_modules",
        "http_access deny all",
    ]
    acls = [ln for ln in lines if ln.startswith("acl ")]
    assert [ln for ln in acls if "dstdomain" in ln] == [
        _PYPI_ACL,
        _CRATE_FILES_ACL,
        _GO_MODULES_ACL,
    ]
    assert "npmjs" not in "\n".join(lines)
    assert "index.crates.io" not in "\n".join(lines)
    assert "sum.golang.org" not in {word for ln in lines for word in ln.split()}
    assert [ln for ln in acls if ln.startswith("acl tls_port ")] == ["acl tls_port port 443"]
    assert lines.count("cache deny all") == 1
    assert [ln for ln in lines if ln.startswith("http_port")] == ["http_port 3128"]
    assert not [ln for ln in lines if ln.startswith(("https_port", "tcp_outgoing", "cache_peer"))]


def test_the_two_squid_configs_differ_only_in_the_allow_list() -> None:
    agent = [
        ln
        for ln in _squid_lines()
        if "npm_registry" not in ln and "crate_index" not in ln and "go_checksums" not in ln
    ]
    assert agent == _squid_lines(_FETCH_SQUID)


def test_the_fetch_network_is_internal_and_its_egress_is_not(compose: dict[str, object]) -> None:
    networks = compose["networks"]
    assert isinstance(networks, dict)
    assert networks["dev-fetch"]["internal"] is True
    assert not networks["dev-fetch-egress"].get("internal", False)


def test_only_the_fetch_proxy_joins_the_fetch_networks(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    for network in ("dev-fetch", "dev-fetch-egress"):
        members = {name for name, svc in services.items() if network in _networks_of(svc)}
        assert members == {_FETCH_PROXY}, network
    assert _networks_of(services[_FETCH_PROXY]) == {"dev-fetch", "dev-fetch-egress"}
    assert _FETCH_PROXY in services[_FETCH_PROXY]["networks"]["dev-fetch"]["aliases"]


def test_the_fetch_proxy_does_not_join_dev_agent_or_its_egress(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    nets = _networks_of(services[_FETCH_PROXY])
    assert not nets & {"dev-agent", "dev-agent-egress", "cloud-sim"}
    assert not {n for n in _networks_of(services[_PROXY])} & {"dev-fetch", "dev-fetch-egress"}


def test_the_fetch_proxy_is_hardened_and_holds_nothing(compose: dict[str, object]) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    proxy = services[_FETCH_PROXY]
    assert proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"]
    assert any(str(o).startswith("no-new-privileges") for o in proxy["security_opt"])
    for forbidden in ("ports", "volumes", "env_file", "privileged", "cap_add", "depends_on"):
        assert forbidden not in proxy, forbidden
    assert "docker.sock" not in yaml.safe_dump(proxy)
    assert not proxy.get("environment")
    assert "container_name" not in proxy
    assert "ipv4_address" not in yaml.safe_dump(proxy)


def test_the_fetch_proxy_builds_the_fetch_config_into_its_own_image(
    compose: dict[str, object],
) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    proxy, agent_proxy = services[_FETCH_PROXY], services[_PROXY]
    assert proxy["build"]["args"] == {"SQUID_CONF": "squid-fetch.conf"}
    assert proxy["image"] != agent_proxy["image"]
    assert "args" not in agent_proxy["build"]


def test_the_proxy_dockerfile_takes_the_config_name_as_an_argument() -> None:
    text = (_ROOT / "docker" / "dev-agent" / "Dockerfile.proxy").read_text(encoding="utf-8")
    assert "ARG SQUID_CONF=squid.conf" in text
    assert "COPY ${SQUID_CONF} /etc/squid/squid.conf" in text


def test_the_fetch_services_use_no_required_variable() -> None:
    """A `${VAR:?}` in one service breaks every compose command (the cloud file has other uses)."""
    services = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]
    assert ":?" not in yaml.safe_dump(services[_FETCH_PROXY])


# ── The broker (ADR-0159 D4.3, D4.4; FRE-1683) ────────────────────────────────────────────────


@pytest.fixture(scope="module")
def broker(compose: dict[str, object]) -> dict[str, object]:
    services = compose["services"]
    assert isinstance(services, dict)
    service = services[_BROKER]
    assert isinstance(service, dict)
    return service


def test_the_broker_environment_is_an_explicit_allowlist(broker: dict[str, object]) -> None:
    """D4.4: the three credentials and fixed non-secret values. No env_file imports the rest."""
    assert "env_file" not in broker
    environment = broker["environment"]
    assert isinstance(environment, dict)
    assert set(environment) == {
        "APP_ENV",
        "AGENT_DATABASE_URL",
        "AGENT_SCALEWAY_SECRET_KEY",
        "AGENT_ANTHROPIC_API_KEY",
        "AGENT_OPENAI_API_KEY",
        "AGENT_DEV_BROKER_CONTROL_SECRET",
        "AGENT_URL_GUARD_MODE",
        "AGENT_URL_GUARD_ALLOWLIST",
        "AGENT_SLM_BASE_URL",  # FRE-1864: the model server, through the Caddy model listener
        "AGENT_OTEL_EXPORTER_ENDPOINT",
        "AGENT_ELASTICSEARCH_URL",
        "AGENT_ELASTICSEARCH_USERNAME",  # FRE-361: its own Elasticsearch user, create_doc only
        "AGENT_ELASTICSEARCH_PASSWORD",
        "LITELLM_LOCAL_MODEL_COST_MAP",  # FRE-1985: prices from the pinned package, no download
    }
    assert environment["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_dev_broker"
    assert str(environment["AGENT_ELASTICSEARCH_PASSWORD"]) == "${ES_DEV_BROKER_PASSWORD:-}"
    assert str(environment["AGENT_DATABASE_URL"]).startswith(
        "postgresql+asyncpg://seshat_dev_broker:"
    )
    assert environment["AGENT_URL_GUARD_MODE"] == "allowlist"
    # FRE-1808: the hosts of the three providers of the owner's build models. FRE-1864: and the
    # host of the model server (Caddy, which holds the Cloudflare credential). No other host.
    assert sorted(yaml.safe_load(str(environment["AGENT_URL_GUARD_ALLOWLIST"]))) == [
        "api.anthropic.com",
        "api.openai.com",
        "api.scaleway.ai",
        "caddy",
    ]
    # The same value as the gateway (an origin, no /v1): the broker holds no Cloudflare token.
    assert environment["AGENT_SLM_BASE_URL"] == "http://caddy:8600"
    # A missing credential must not break a compose command for another service (the `:-` form).
    for container_name, broker_name in _BROKER_KEYS.items():
        assert str(environment[container_name]) == f"${{{broker_name}:-}}", container_name


def test_the_broker_shares_a_network_with_the_caddy_that_serves_the_model(
    compose: dict[str, object], broker: dict[str, object]
) -> None:
    """FRE-1864: `http://caddy:8600` resolves for the broker only on a network that Caddy joins."""
    services = compose["services"]
    assert isinstance(services, dict)
    caddy = services["caddy"]
    assert isinstance(caddy, dict)
    shared = set(broker["networks"]) & set(caddy["networks"])  # type: ignore[call-overload]
    assert shared == {"cloud-sim"}


def test_the_broker_has_a_fixed_cloud_sim_address_that_caddy_refuses(
    broker: dict[str, object],
) -> None:
    """FRE-1864 review: `broker_refuse` in the Caddyfile names this address.

    tests/scripts/test_caddy_broker_refuse.py pins the two together.
    """
    cloud_sim = broker["networks"]["cloud-sim"]  # type: ignore[index]
    assert cloud_sim["ipv4_address"] == "172.25.0.200"


# FRE-1811: the broker's keys are its own, apart from the gateway's. Container name -> `.env` name.
_BROKER_KEYS = {
    "AGENT_ANTHROPIC_API_KEY": "DEV_BROKER_ANTHROPIC_API_KEY",
    "AGENT_OPENAI_API_KEY": "DEV_BROKER_OPENAI_API_KEY",
    "AGENT_SCALEWAY_SECRET_KEY": "DEV_BROKER_SCALEWAY_SECRET_KEY",
}
_INTERPOLATION = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def _render(value: object, env: dict[str, str]) -> str:
    """Interpolate `${NAME:-default}` the way compose does, from `env` only."""
    return _INTERPOLATION.sub(lambda m: env.get(m[1]) or m[2] or "", str(value))


def test_the_broker_keys_come_only_from_its_own_variables(broker: dict[str, object]) -> None:
    """AC-1: the gateway's `AGENT_*` keys in `.env` never reach the broker."""
    environment = broker["environment"]
    assert isinstance(environment, dict)
    gateway_keys = {name: f"gateway-{name}" for name in _BROKER_KEYS}
    broker_keys = {broker_name: f"broker-{broker_name}" for broker_name in _BROKER_KEYS.values()}

    # Only the gateway's keys are set: the broker holds empty keys (it then refuses to start).
    for name in _BROKER_KEYS:
        assert _render(environment[name], gateway_keys) == "", name
    # Only the broker's keys are set: each container name holds the value of its own variable.
    for name, broker_name in _BROKER_KEYS.items():
        assert _render(environment[name], broker_keys) == f"broker-{broker_name}", name
    # Both sets are present: the broker still takes its own.
    both = {**gateway_keys, **broker_keys}
    for name, broker_name in _BROKER_KEYS.items():
        assert _render(environment[name], both) == f"broker-{broker_name}", name

    # No value in the block refers to a gateway key, in any form.
    for name, value in environment.items():
        referred = {m[1] for m in _INTERPOLATION.finditer(str(value))}
        assert not referred & set(_BROKER_KEYS), name


def test_the_broker_has_no_socket_volume_or_port(broker: dict[str, object]) -> None:
    assert "volumes" not in broker
    assert "ports" not in broker
    assert "privileged" not in broker
    assert "docker.sock" not in str(broker)


def test_the_broker_is_locked_down(broker: dict[str, object]) -> None:
    assert broker["read_only"] is True
    assert broker["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in broker["security_opt"]  # type: ignore[operator]
    user = str(broker["user"])
    assert not user.startswith("0") and user != "root"
    assert broker["mem_limit"]
    assert broker["pids_limit"]


def test_the_broker_is_on_cloud_sim_and_dev_agent_only(broker: dict[str, object]) -> None:
    assert _networks_of(broker) == {"cloud-sim", "dev-agent"}
