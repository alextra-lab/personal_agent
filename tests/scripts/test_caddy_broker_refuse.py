# ruff: noqa: D103
"""FRE-1864 review: Caddy refuses the development broker on every listener except `:8600`.

The broker reaches the model server at `http://caddy:8600`. Its egress guard matches a host and not a
port, so `caddy` on its allowlist also opens `:8601` (the artifact egress, which adds the Cloudflare
credential), the tunnel blocks (`tunnel_only` lets any cloud-sim peer through, and the broker is one) and
the `localhost` and `:80` sites. The Caddyfile closes them: the broker has a pinned cloud-sim address, and
`broker_refuse` answers 403 to it. Every site except `:8600` imports it before any routing.

Two layers:

- Structural, always on: the snippet names the address that compose pins, and every site but `:8600`
  imports the snippet before any routing. A new site that forgets it fails here.
- Scratch Caddy (the same method as `test_hermes_webapp_caddy.py`): the pinned Caddy image runs the
  repository Caddyfile on a scratch network, and a client with the broker's address asks every listener.
  It skips when Docker or one of the two images is missing locally, and it never pulls.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_CADDYFILE = _ROOT / "config" / "cloud-sim" / "Caddyfile"
_CLOUD = _ROOT / "docker-compose.cloud.yml"
_BROKER = "seshat-dev-broker"
_CLIENT_IMAGE = "python:3.13-slim-trixie"
_PYTHON = "python"
_MODEL_SITE = ":8600"
_OTHER_GUARDS = {"import hermes_refuse", "import tunnel_only"}


# ── the Caddyfile, read as text ───────────────────────────────────────────────────────────────────


def _sites(text: str) -> dict[str, list[str]]:
    """Return each top-level site block of the Caddyfile: its label, and its body lines.

    A snippet `(name) {`, the global block `{` and a comment are not sites. A placeholder such as
    `{$AGENT_HOST:x}` and a matcher such as `{http.request.host}` hold braces that close on their own
    line, so they are removed before the depth is counted.
    """
    sites: dict[str, list[str]] = {}
    current: str | None = None
    depth = 0
    for line in text.splitlines():
        stripped = line.strip()
        counted = re.sub(r"\{[$a-zA-Z_][^{}]*\}", "", line) if not stripped.startswith("#") else ""
        is_site = (
            counted.rstrip().endswith("{") and stripped != "{" and not stripped.startswith("(")
        )
        if depth == 0 and is_site:
            current = stripped.removesuffix("{").strip()
            sites[current] = []
        elif current is not None and depth >= 1:
            sites[current].append(stripped)
        depth += counted.count("{") - counted.count("}")
        if depth == 0:
            current = None
    return sites


def _compose_broker() -> dict[str, object]:
    services = yaml.safe_load(_CLOUD.read_text(encoding="utf-8"))["services"]
    broker = services[_BROKER]
    assert isinstance(broker, dict)
    return broker


def _pinned_address() -> str:
    networks = _compose_broker()["networks"]
    assert isinstance(networks, dict)
    return str(networks["cloud-sim"]["ipv4_address"])


def _pinned_caddy_image() -> str:
    doc = yaml.safe_load(_CLOUD.read_text(encoding="utf-8"))
    return str(doc["services"]["caddy"]["image"])


def test_the_broker_has_a_pinned_address_inside_cloud_sim() -> None:
    doc = yaml.safe_load(_CLOUD.read_text(encoding="utf-8"))
    subnet = IPv4Network(doc["networks"]["cloud-sim"]["ipam"]["config"][0]["subnet"])
    address = IPv4Address(_pinned_address())
    assert address in subnet
    assert address != subnet.network_address + 1  # the bridge gateway


def test_the_snippet_refuses_exactly_the_pinned_address() -> None:
    text = _CADDYFILE.read_text(encoding="utf-8")
    snippet = re.search(r"\(broker_refuse\) \{(.*?)\n\}", text, re.S)
    assert snippet is not None
    body = snippet.group(1)
    assert re.findall(r"remote_ip (\S+)", body) == [f"{_pinned_address()}/32"]
    assert re.search(r'respond "Forbidden" 403', body)


def test_every_site_but_the_model_listener_imports_the_guard_before_any_routing() -> None:
    sites = _sites(_CADDYFILE.read_text(encoding="utf-8"))
    # The ten listeners and sites of the Caddyfile. A new one must decide: import the guard, or be
    # named here as a deliberate exception (only the model listener is).
    assert len(sites) == 10, sorted(sites)
    assert _MODEL_SITE in sites
    for label, body in sites.items():
        directives = [line for line in body if line and not line.startswith("#")]
        if label == _MODEL_SITE:
            assert "import broker_refuse" not in directives
            continue
        # The guard comes before any routing. The other guards may stand before it: each answers 403
        # to its own peers only, so their order does not change who the broker is refused by.
        assert "import broker_refuse" in directives, label
        before = directives[: directives.index("import broker_refuse")]
        assert set(before) <= _OTHER_GUARDS, (label, before)


def test_the_model_listener_is_the_one_that_the_broker_dials() -> None:
    environment = _compose_broker()["environment"]
    assert isinstance(environment, dict)
    assert environment["AGENT_SLM_BASE_URL"] == f"http://caddy{_MODEL_SITE}"


# ── a scratch Caddy ───────────────────────────────────────────────────────────────────────────────


def _docker(
    *args: str, stdin: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, check=check, timeout=120
    )


def _have_image(image: str) -> bool:
    try:
        return (
            _docker("image", "inspect", image, "--format", "{{.Id}}", check=False).returncode == 0
        )
    except OSError, subprocess.TimeoutExpired:
        return False


_needs_docker = pytest.mark.skipif(
    not (_have_image(_CLIENT_IMAGE) and _have_image(_pinned_caddy_image())),
    reason="needs Docker, the pinned Caddy image and a Python image locally (no pull)",
)

# The real cloud-sim subnet is in use on the host, so the scratch network uses another one, and the
# test rewrites the prefix in its copy of the Caddyfile. The second octet is random for each run.
_A = random.randint(100, 200)
_SCRATCH = f"10.{_A}."
_CADDY_IP = f"{_SCRATCH}0.5"
_OTHER_IP = f"{_SCRATCH}0.20"

_CLIENT = r"""
import http.client, json, os, ssl
out = []
for r in json.loads(os.environ["REQS"]):
    row = {"name": r["name"]}
    try:
        c = http.client.HTTPConnection("caddy", r["port"], timeout=20)
        if r.get("tls"):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            c.connect()
            c.sock = ctx.wrap_socket(c.sock, server_hostname=r["host"])
        c.putrequest(r.get("method", "GET"), r["path"], skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", r["host"])
        body = r.get("body")
        if body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body.encode() if body is not None else None)
        resp = c.getresponse()
        row.update(status=resp.status, body=resp.read(200).decode("utf-8", "replace"))
    except (OSError, http.client.HTTPException) as exc:
        row.update(status=None, error=type(exc).__name__)
    out.append(row)
print(json.dumps(out))
"""

# Every listener of the Caddyfile, as a request. `ok_for_others` is False where a request from
# another cloud-sim peer is refused too (the es-read listener answers only its own network).
_REQUESTS: list[dict[str, object]] = [
    {"name": "localhost", "port": 443, "tls": True, "host": "localhost", "path": "/"},
    {"name": ":80", "port": 80, "host": "caddy", "path": "/"},
    {"name": "agent", "port": 80, "host": "agent.example.com", "path": "/"},
    {"name": "graph", "port": 80, "host": "graph.example.com", "path": "/"},
    {"name": "api", "port": 80, "host": "api.example.com", "path": "/"},
    {
        "name": "otlp",
        "port": 80,
        "host": "otlp.example.com",
        "path": "/v1/traces",
        "method": "POST",
        "body": "{}",
    },
    {"name": "hermes-web", "port": 80, "host": "hermes.example.com", "path": "/"},
    {"name": ":8601", "port": 8601, "host": "caddy", "path": "/lib/a.js"},
    {"name": ":9200", "port": 9200, "host": "es-read", "path": "/"},
    {"name": ":8600", "port": 8600, "host": "caddy", "path": "/v1/models"},
]
_NOT_REFUSED_FOR_OTHERS = {r["name"] for r in _REQUESTS} - {":9200"}


@dataclass
class _Scratch:
    caddy: str
    net: str

    def ask(self, ip: str, requests: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        proc = _docker(
            "run", "--rm", "-i", "--network", self.net, "--ip", ip, "--entrypoint", _PYTHON,
            "-e", f"REQS={json.dumps(requests)}", _CLIENT_IMAGE, "-I", "-",
            stdin=_CLIENT,
        )  # fmt: skip
        rows = json.loads(proc.stdout.strip().splitlines()[-1])
        return {row["name"]: row for row in rows}


def _wait_for_caddy(name: str) -> None:
    for _ in range(60):
        probe = _docker(
            "exec", name, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:2019/config/",
            check=False,
        )  # fmt: skip
        if probe.returncode == 0:
            return
        time.sleep(1)
    raise AssertionError(
        "scratch Caddy did not start: " + _docker("logs", name, check=False).stderr[-600:]
    )


@pytest.fixture(scope="module")
def scratch(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Scratch]:
    suffix = uuid.uuid4().hex[:8]
    s = _Scratch(caddy=f"fre1864-caddy-{suffix}", net=f"fre1864-net-{suffix}")
    text = _CADDYFILE.read_text(encoding="utf-8")
    mapped = text.replace("172.25.", _SCRATCH)
    assert mapped != text
    caddyfile = tmp_path_factory.mktemp("caddy") / "Caddyfile"
    caddyfile.write_text(mapped, encoding="utf-8")
    try:
        _docker("network", "create", "--internal", "--subnet", f"{_SCRATCH}0.0/16", s.net)
        _docker(
            "run", "-d", "--name", s.caddy, "--network", s.net, "--ip", _CADDY_IP,
            "--network-alias", "caddy",
            "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro", _pinned_caddy_image(),
        )  # fmt: skip
        _wait_for_caddy(s.caddy)
        yield s
    finally:
        _docker("rm", "-f", s.caddy, check=False)
        _docker("network", "rm", s.net, check=False)


@_needs_docker
def test_the_broker_address_is_refused_on_every_listener_but_the_model_one(
    scratch: _Scratch,
) -> None:
    broker_ip = _pinned_address().replace("172.25.", _SCRATCH)

    answers = scratch.ask(broker_ip, _REQUESTS)

    refused = {name for name, row in answers.items() if row.get("status") == 403}
    assert refused == {str(r["name"]) for r in _REQUESTS} - {_MODEL_SITE}, answers
    # The model listener is not refused: its upstream does not exist here, so it answers 502 or
    # 504, never 403 from this guard.
    assert answers[_MODEL_SITE]["status"] != 403, answers[_MODEL_SITE]
    assert answers[_MODEL_SITE].get("status") is not None


@_needs_docker
def test_another_cloud_sim_peer_is_not_refused_by_the_guard(scratch: _Scratch) -> None:
    """The guard is for the broker only: the gateway and cloudflared still use these listeners."""
    answers = scratch.ask(_OTHER_IP, _REQUESTS)

    refused = {name for name, row in answers.items() if row.get("status") == 403}
    # `:9200` answers only its own network; the tunnel blocks answer 403 to a forged Host that the
    # Caddyfile does not name, which is not the case here.
    assert refused <= {":9200"}, answers
    assert _NOT_REFUSED_FOR_OTHERS.isdisjoint(refused)
