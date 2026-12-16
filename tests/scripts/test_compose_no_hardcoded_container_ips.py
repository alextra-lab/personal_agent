# ruff: noqa: D103
"""Guards against a container claiming a fixed address on the cloud-sim network.

Live-incident regression (FRE-1244): docker-compose.cloud.yml pinned seshat-pwa (172.25.0.11) and
caddy (172.25.0.12) to static addresses while every other service free-floats to the lowest free
address in the same subnet. Recreating a free-floating service while a static-holder is stopped lets
the free-floater squat the vacated static address; the static-holder then cannot start at all
("Address already in use"), and no retry fixes it because the squatter never yields. This already took
external ingress down for the duration of manual recovery.

Separately, a hardcoded IP address in the Caddyfile (`http://172.25.0.10`, a leftover from before
commit 4bc0ee0c moved Caddy's static address to .12 without updating the Caddyfile) is the same class
of bug one layer over: an address baked into config that the actual container may not hold.

This is the general form, not specific to Caddy or the PWA: no service in any compose file should
declare a fixed network address, and no Caddyfile site block should hardcode one. Static, no
docker/live-stack dependency — runs under plain `make test`.

Deliberately narrow in scope, matching FRE-1244's own AC-1 "how checked" column (grep `config/` and
`docker-compose*.yml`) rather than an unbounded repo-wide literal-IP scan: a CIDR used as an ACL
matcher (`remote_ip 172.25.0.0/16`) or the network's own `ipam.config.subnet` declaration are legitimate
and must not be flagged — those describe the network's address space or a matcher, not a container's
claimed address.
"""

from __future__ import annotations

import ipaddress
import re

import yaml

from personal_agent.config.config_guard import repo_root

_COMPOSE_FILES = [
    "docker-compose.yml",
    "docker-compose.cloud.yml",
    "docker-compose.eval.yml",
    "docker-compose.study.yml",
    "docker-compose.test.yml",
]

# A Caddy site-block header naming a raw IPv4 literal as the address, e.g. `http://172.25.0.10 {`
# or `172.25.0.10:80 {`. Anchored to line start (a block header), not any line mentioning an IP —
# an ACL matcher like `remote_ip 172.25.0.0/16` must not match.
_CADDY_IP_SITE_BLOCK = re.compile(r"^(https?://)?(\d{1,3}\.){3}\d{1,3}(:\d+)?\s*\{")


# A pin that Caddy REFUSES is not the FRE-1244 squat vector (FRE-1864). That vector is a container that
# takes an address that someone TRUSTS. The development broker's address is refused on every Caddy
# listener except the model one (`broker_refuse`), so a squatter gains nothing, and the broker then
# fails to start, which is visible. The pin cannot be excused by an `ip_range`: cloud-sim has none, and
# a new one would recreate the network. Docker hands out the lowest free address, so a dynamic container
# reaches .200 only after about 190 others (about 15 run today).
# The exception holds only while the Caddyfile refuses the same address: `test_a_refused_pin_...` checks.
_REFUSED_PINS: dict[tuple[str, str], str] = {
    ("docker-compose.cloud.yml", "seshat-dev-broker"): "172.25.0.200",
}


def _caddy_refused_addresses() -> set[str]:
    """The addresses that `broker_refuse` in the Caddyfile answers 403 to."""
    text = (repo_root() / "config" / "cloud-sim" / "Caddyfile").read_text()
    snippet = re.search(r"\(broker_refuse\) \{(.*?)\n\}", text, re.S)
    return set(re.findall(r"remote_ip (\S+)/32", snippet.group(1))) if snippet else set()


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _excused(doc: dict[str, object], network: str, address: str) -> bool:
    """True when the pin cannot be squatted (FRE-1842).

    Its network has an `ip_range`, and the address is in the network's subnet but outside that range.
    The FRE-1244 squat needs a dynamic container to take the pinned address while the holder is stopped.
    Docker hands dynamic addresses out of `ip_range` only, so a pin outside the range is never taken.
    """
    net = _mapping(doc.get("networks")).get(network)
    if not isinstance(net, dict):
        return False
    pools = _mapping(net.get("ipam")).get("config")
    for raw_pool in pools if isinstance(pools, list) else []:
        pool = _mapping(raw_pool)
        subnet, ip_range = pool.get("subnet"), pool.get("ip_range")
        if not (isinstance(subnet, str) and isinstance(ip_range, str)):
            continue
        ip = ipaddress.ip_address(address)
        if ip in ipaddress.ip_network(subnet) and ip not in ipaddress.ip_network(ip_range):
            return True
    return False


def _unexcused_pins(doc: dict[str, object]) -> dict[str, list[str]]:
    """Maps service name -> fixed-address keys that no ip_range excuses (ipv4_address/ipv6_address)."""
    pinned: dict[str, list[str]] = {}
    for service_name, service in _mapping(doc.get("services")).items():
        networks = _mapping(service).get("networks")
        if not isinstance(networks, dict):
            continue
        for network, net_config in networks.items():
            if not isinstance(net_config, dict):
                continue
            for key in ("ipv4_address", "ipv6_address"):
                if key in net_config and not (
                    key == "ipv4_address" and _excused(doc, network, str(net_config[key]))
                ):
                    pinned.setdefault(service_name, []).append(key)
    return pinned


def _pinned_addresses(compose_file: str) -> dict[str, list[str]]:
    path = repo_root() / compose_file
    return _unexcused_pins(yaml.safe_load(path.read_text()))


def test_no_service_declares_a_fixed_network_address() -> None:
    offenders = {}
    for compose_file in _COMPOSE_FILES:
        path = repo_root() / compose_file
        if not path.exists():
            continue
        pinned = {
            name: keys
            for name, keys in _pinned_addresses(compose_file).items()
            if (compose_file, name) not in _REFUSED_PINS
        }
        if pinned:
            offenders[compose_file] = pinned
    assert not offenders, (
        f"service(s) declare a fixed network address — this is exactly the FRE-1244 squat vector: "
        f"{offenders}"
    )


def test_a_refused_pin_is_the_address_that_the_caddyfile_refuses() -> None:
    """The exception above holds only for the address that Caddy refuses (FRE-1864)."""
    refused = _caddy_refused_addresses()
    for (compose_file, service), address in _REFUSED_PINS.items():
        doc = yaml.safe_load((repo_root() / compose_file).read_text())
        networks = _mapping(_mapping(_mapping(doc["services"])[service])["networks"])
        pins = {
            str(_mapping(cfg)["ipv4_address"])
            for cfg in networks.values()
            if "ipv4_address" in _mapping(cfg)
        }
        assert pins == {address}, service
        assert address in refused, f"{address} is pinned but the Caddyfile does not refuse it"
    # Any other pin is still an offender: the exception is by name and address, not by file.
    assert ("docker-compose.cloud.yml", "caddy") not in _REFUSED_PINS


def test_caddyfile_has_no_hardcoded_ip_site_block() -> None:
    path = repo_root() / "config" / "cloud-sim" / "Caddyfile"
    offenders = [
        line.strip()
        for line in path.read_text().splitlines()
        if _CADDY_IP_SITE_BLOCK.match(line.strip())
    ]
    assert not offenders, (
        f"Caddyfile site block addressed by raw IP instead of hostname/service routing: {offenders}"
    )


def test_the_ip_range_exception_excuses_a_pin_outside_the_pool_and_nothing_else() -> None:
    """The exception is computed, not a list of names (FRE-1842).

    The address must be in the subnet and outside the network's ip_range. Four seeded negatives, one positive.
    """
    net: dict[str, object] = {
        "ipam": {"config": [{"subnet": "10.0.0.0/24", "ip_range": "10.0.0.128/25"}]}
    }

    def doc(address: str, network: dict[str, object] | None = net) -> dict[str, object]:
        return {
            "networks": {"n": network} if network is not None else {},
            "services": {"s": {"networks": {"n": {"ipv4_address": address}}}},
        }

    assert _unexcused_pins(doc("10.0.0.2")) == {}, "a pin below the pool is excused"
    assert _unexcused_pins(doc("10.0.0.200")) == {"s": ["ipv4_address"]}, (
        "a pin inside the pool is not"
    )
    assert _unexcused_pins(doc("10.0.1.2")) == {"s": ["ipv4_address"]}, (
        "a pin outside the subnet is not"
    )
    no_range: dict[str, object] = {"ipam": {"config": [{"subnet": "10.0.0.0/24"}]}}
    assert _unexcused_pins(doc("10.0.0.2", no_range)) == {"s": ["ipv4_address"]}, (
        "no ip_range, no excuse"
    )
    assert _unexcused_pins(doc("10.0.0.2", None)) == {"s": ["ipv4_address"]}, (
        "unknown network, no excuse"
    )
