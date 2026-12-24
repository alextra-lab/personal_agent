# ruff: noqa: D103
"""Scratch-container tests of the Hermes Webapp route in Caddy (FRE-1842). Offline, no secret, no paid call.

What runs: the pinned Caddy image (the tag of docker-compose.cloud.yml) with the repository Caddyfile, a
stub upstream in place of Hermes, and small client containers, all on scratch networks with their own
names. The two real subnets (the Hermes network 10.209.0.0/24 and the cloud-sim network 172.25.0.0/16) exist
on the production host, so the scratch networks use other subnets, and the test rewrites the two prefixes in
its copy of the Caddyfile. Nothing here touches a running Seshat or Hermes container, a volume, or a port.

The tests skip when Docker or one of the two images is missing locally (a CI runner), and they never pull.
Run them on a host that has the images:

    flock /tmp/seshat-pytest.lock make test-file FILE=tests/scripts/test_hermes_webapp_caddy.py
"""

from __future__ import annotations

import json
import random
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_CADDYFILE = _ROOT / "config" / "cloud-sim" / "Caddyfile"
_CLOUD = _ROOT / "docker-compose.cloud.yml"

_HERMES_IMAGE = "seshat-hermes:1.0.3"  # python in its venv runs the stub and the clients
_PYTHON = "/opt/hermes/.venv/bin/python"

# Scratch subnets, mapped from the two real ones (the real ones are in use on the host).
# The second octets are random per run, so that a parallel scratch run (another builder) rarely collides.
_A = random.randint(100, 200)
_H, _P, _T = f"10.{_A}.0.", f"10.{_A + 1}.0.", f"10.{_A + 2}."
_M = f"10.{_A + 3}.0."  # the network of the Hindsight server (FRE-1856)
_REAL_HERMES = "10.209.0.", _H
_REAL_MODEL = "10.214.0.", _M
_REAL_TUNNEL = "172.25.", _T
_HERMES_SUBNET, _HERMES_RANGE = f"{_H}0/24", f"{_H}128/25"
_PRIVATE_SUBNET = f"{_P}0/24"
_TUNNEL_SUBNET = f"{_T}0.0/16"
_CADDY_HERMES_IP, _STUB_HERMES_IP = f"{_H}2", f"{_H}3"
_STUB_PRIVATE_IP = f"{_P}3"
_MODEL_SUBNET = f"{_M}0/24"
_CADDY_MODEL_IP, _MODEL_CLIENT_IP = f"{_M}2", f"{_M}50"
_CADDY_TUNNEL_IP = f"{_T}0.5"
_TUNNEL_CLIENT_IP = f"{_T}0.20"
_HERMES_CLIENT_IP = f"{_H}50"
_HOST = "hermes.scratch.test"
_SIBLING = "https://pwa.scratch.test"

# Values that must never reach the log. Built from pieces so that this file holds no such literal.
_SECRETS = {
    "access_id": "ZZid" + "-1842-" + "aaaa",
    "access_secret": "ZZsec" + "-1842-" + "bbbb",
    "cookie": "ZZsess" + "-1842-" + "cccc",
    "authorization": "ZZbearer" + "-1842-" + "dddd",
    "ticket": "ZZticket" + "-1842-" + "eeee",
    "token": "ZZtoken" + "-1842-" + "ffff",
    "protocol": "ZZproto" + "-1842-" + "gggg",
    "set_cookie": "ZZsetck" + "-1842-" + "hhhh",
    "relay_ticket": "ZZrelay" + "-1842-" + "iiii",
    "display_ticket": "ZZdisp" + "-1842-" + "jjjj",
    "window_ticket": "ZZwindow" + "-1842-" + "kkkk",
    "resp_protocol": "ZZrproto" + "-1842-" + "llll",
}

_STUB = r"""
import http.server, json, socketserver, sys
HITS = "/tmp/hits.jsonl"
class H(http.server.BaseHTTPRequestHandler):
    def _any(self):
        body = json.dumps({"method": self.command, "path": self.path,
                           "headers": {k.lower(): v for k, v in self.headers.items()}}).encode()
        with open(HITS, "a") as fh:
            fh.write(json.dumps({"method": self.command, "path": self.path,
                                 "port": self.server.server_address[1]}) + "\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/set-cookie"):
            self.send_header("Set-Cookie", "sess=" + sys.argv[1] + "; HttpOnly")
            self.send_header("Sec-WebSocket-Protocol", "hermes-plugin-ticket." + sys.argv[3])
        self.end_headers()
        self.wfile.write(body)
    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _any
    def log_message(self, *a): pass
class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
host = sys.argv[2]
S((host, 9120), H).serve_forever()
"""

_CLIENT = r"""
import http.client, json, os, socket
out = []
for r in json.loads(os.environ["REQS"]):
    row = {"name": r["name"]}
    try:
        c = http.client.HTTPConnection(r["target"], r.get("port", 80), timeout=8)
        if r.get("tls"):
            import ssl
            ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
            c.connect()
            c.sock = ctx.wrap_socket(c.sock, server_hostname=r["host"])
        c.putrequest(r.get("method", "GET"), r["path"], skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", r.get("host", ""))
        for k, v in r.get("headers", {}).items():
            c.putheader(k, v)
        body = r.get("body")
        if body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body.encode() if body is not None else None)
        resp = c.getresponse()
        data = resp.read(4000).decode("utf-8", "replace")
        row.update(status=resp.status, location=resp.getheader("Location"), body=data)
    except (OSError, http.client.HTTPException) as exc:
        row.update(status=None, error=type(exc).__name__)
    out.append(row)
print(json.dumps(out))
"""


def _docker(
    *args: str, stdin: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, check=check, timeout=120
    )


def _pinned_caddy_image() -> str:
    doc = yaml.safe_load(_CLOUD.read_text(encoding="utf-8"))
    return str(doc["services"]["caddy"]["image"])


def _have_image(image: str) -> bool:
    try:
        return (
            _docker("image", "inspect", image, "--format", "{{.Id}}", check=False).returncode == 0
        )
    except OSError, subprocess.TimeoutExpired:
        return False


pytestmark = pytest.mark.skipif(
    not (_have_image(_HERMES_IMAGE) and _have_image(_pinned_caddy_image())),
    reason="needs Docker, the pinned Caddy image and the Hermes image locally (no pull)",
)


def _scratch_caddyfile(text: str) -> str:
    """The repository Caddyfile with the real subnets moved to the scratch subnets."""
    mapped = text.replace(*_REAL_HERMES).replace(*_REAL_MODEL).replace(*_REAL_TUNNEL)
    assert mapped != text
    return mapped


@dataclass
class _Scratch:
    suffix: str
    caddy: str
    stub: str
    hermes_net: str
    private_net: str
    tunnel_net: str
    model_net: str

    def run_client(
        self, network: str, ip: str, reqs: list[dict[str, object]], name: str = "client"
    ) -> dict[str, dict[str, object]]:
        proc = _docker(
            "run", "--rm", "-i", "--network", network, "--ip", ip, "--entrypoint", _PYTHON,
            "-e", f"REQS={json.dumps(reqs)}", _HERMES_IMAGE, "-I", "-",
            stdin=_CLIENT,
        )  # fmt: skip
        rows = json.loads(proc.stdout.strip().splitlines()[-1])
        return {row["name"]: row for row in rows}

    def tunnel(self, reqs: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        return self.run_client(self.tunnel_net, _TUNNEL_CLIENT_IP, reqs)

    def hermes_side(self, reqs: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        return self.run_client(self.hermes_net, _HERMES_CLIENT_IP, reqs)

    def model_side(self, reqs: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        return self.run_client(self.model_net, _MODEL_CLIENT_IP, reqs)

    def hits(self) -> list[dict[str, object]]:
        out = _docker(
            "exec", self.stub, "sh", "-c", "cat /tmp/hits.jsonl 2>/dev/null || true"
        ).stdout
        return [json.loads(ln) for ln in out.splitlines() if ln.strip()]

    def caddy_log(self) -> str:
        return _docker(
            "exec", self.caddy, "sh", "-c", "cat /var/log/caddy/access.log 2>/dev/null || true"
        ).stdout


def _wait_for_caddy(name: str) -> None:
    for _ in range(60):
        probe = _docker(
            "exec", name, "wget", "-q", "-O-", "http://127.0.0.1:2019/config/", check=False
        )
        if probe.returncode == 0:
            return
        time.sleep(1)
    raise AssertionError(
        "scratch Caddy did not start: " + _docker("logs", name, check=False).stderr[-600:]
    )


@pytest.fixture(scope="module")
def scratch(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Scratch]:
    suffix = uuid.uuid4().hex[:8]
    s = _Scratch(
        suffix=suffix,
        caddy=f"fre1842-caddy-{suffix}",
        stub=f"fre1842-stub-{suffix}",
        hermes_net=f"fre1842-hermes-net-{suffix}",
        private_net=f"fre1842-private-{suffix}",
        tunnel_net=f"fre1842-tunnel-{suffix}",
        model_net=f"fre1856-model-{suffix}",
    )
    caddyfile = tmp_path_factory.mktemp("caddy") / "Caddyfile"
    caddyfile.write_text(
        _scratch_caddyfile(_CADDYFILE.read_text(encoding="utf-8")), encoding="utf-8"
    )
    created: list[str] = []
    try:
        _docker(
            "network",
            "create",
            "--internal",
            "--subnet",
            _HERMES_SUBNET,
            "--ip-range",
            _HERMES_RANGE,
            s.hermes_net,
        )
        _docker("network", "create", "--internal", "--subnet", _PRIVATE_SUBNET, s.private_net)
        _docker("network", "create", "--internal", "--subnet", _TUNNEL_SUBNET, s.tunnel_net)
        _docker("network", "create", "--internal", "--subnet", _MODEL_SUBNET, s.model_net)
        # The stub plays Hermes: pinned on the Hermes network, a second leg on a private network, and it
        # listens on the pinned address only (webapp.host), never on 0.0.0.0.
        _docker(
            "run", "-d", "--name", s.stub, "--network", s.hermes_net, "--ip", _STUB_HERMES_IP,
            "--network-alias", "hermes", "--entrypoint", _PYTHON, _HERMES_IMAGE,
            "-I", "-c", _STUB, _SECRETS["set_cookie"], _STUB_HERMES_IP, _SECRETS["resp_protocol"],
        )  # fmt: skip
        created.append(s.stub)
        _docker("network", "connect", "--ip", _STUB_PRIVATE_IP, s.private_net, s.stub)
        _docker(
            "run", "-d", "--name", s.caddy, "--network", s.tunnel_net, "--ip", _CADDY_TUNNEL_IP,
            "--network-alias", "caddy",
            "-e", f"HERMES_WEB_HOST={_HOST}",
            "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro", _pinned_caddy_image(),
        )  # fmt: skip
        created.append(s.caddy)
        _docker(
            "network",
            "connect",
            "--ip",
            _CADDY_HERMES_IP,
            "--alias",
            "caddy",
            s.hermes_net,
            s.caddy,
        )
        _docker(
            "network", "connect", "--ip", _CADDY_MODEL_IP, "--alias", "caddy", s.model_net, s.caddy
        )
        _wait_for_caddy(s.caddy)
        for _ in range(30):  # the stub is up when it answers on its pinned address
            probe = _docker("exec", s.stub, _PYTHON, "-I", "-c",
                            f"import urllib.request;urllib.request.urlopen('http://{_STUB_HERMES_IP}:9120/ready')",
                            check=False)  # fmt: skip
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        _docker("exec", s.stub, "sh", "-c", "rm -f /tmp/hits.jsonl")
        yield s
    finally:
        for name in created:
            _docker("rm", "-f", name, check=False)
        for net in (s.hermes_net, s.private_net, s.tunnel_net, s.model_net):
            _docker("network", "rm", net, check=False)


def _req(name: str, path: str = "/", **kw: object) -> dict[str, object]:
    base: dict[str, object] = {"name": name, "target": "caddy", "path": path, "host": _HOST}
    base.update(kw)
    return base


# ---------------------------------------------------------------- the pinned addresses and the pool


def test_a_container_without_a_pin_never_takes_a_pinned_address(scratch: _Scratch) -> None:
    net = json.loads(_docker("network", "inspect", scratch.hermes_net).stdout)[0]
    assert net["IPAM"]["Config"][0]["IPRange"] == _HERMES_RANGE
    taken: list[str] = []
    names: list[str] = []
    try:
        for i in range(4):
            name = f"fre1842-pool-{scratch.suffix}-{i}"
            names.append(name)
            _docker("run", "-d", "--name", name, "--network", scratch.hermes_net, "--entrypoint", "sleep",
                    _HERMES_IMAGE, "60")  # fmt: skip
            ip = _docker(
                "inspect",
                "-f",
                f'{{{{(index .NetworkSettings.Networks "{scratch.hermes_net}").IPAddress}}}}',
                name,
            ).stdout.strip()
            taken.append(ip)
    finally:
        for name in names:
            _docker("rm", "-f", name, check=False)
    assert all(int(ip.rsplit(".", 1)[1]) >= 128 for ip in taken), taken
    pins = {
        scratch.caddy: _CADDY_HERMES_IP,
        scratch.stub: _STUB_HERMES_IP,
    }
    for name, want in pins.items():
        got = _docker(
            "inspect",
            "-f",
            f'{{{{(index .NetworkSettings.Networks "{scratch.hermes_net}").IPAddress}}}}',
            name,
        ).stdout.strip()
        assert got == want


# ---------------------------------------------------------------- the route and the FRE-1839 guard


def test_the_new_host_reaches_the_webapp_from_the_tunnel_side(scratch: _Scratch) -> None:
    got = scratch.tunnel(
        [
            _req("root", headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "198.51.100.1"}),
            _req("health", "/api/health"),
        ]
    )  # fmt: skip
    assert got["root"]["status"] == 200 and got["health"]["status"] == 200
    seen = json.loads(str(got["root"]["body"]))["headers"]
    assert seen["host"] == _HOST, "the Webapp must see the public host"
    assert seen["x-forwarded-proto"] == "https"
    assert seen["x-forwarded-for"] == "203.0.113.9", (
        "built from CF-Connecting-IP, not from the client"
    )
    assert seen["x-forwarded-host"] == _HOST


def test_every_hit_reached_port_9120_only(scratch: _Scratch) -> None:
    scratch.tunnel([_req("a"), _req("b", "/api/status")])
    ports = {h["port"] for h in scratch.hits()}
    assert ports == {9120}


def test_a_hermes_peer_gets_403_on_the_new_host_and_on_every_other_listener(
    scratch: _Scratch,
) -> None:
    got = scratch.hermes_side(
        [
            _req("new_host"),
            _req("new_host_api", "/api/health"),
            _req("pwa_host", host="agent.example.com"),
            _req("default_host", host="caddy"),
            _req("port_8601", "/lib/x", port=8601, host="caddy"),
            _req("port_8600_other", "/other", port=8600, host="caddy"),
            _req("tls_localhost", "/", port=443, tls=True, host="localhost"),
        ]
    )  # fmt: skip
    for name in (
        "new_host",
        "new_host_api",
        "pwa_host",
        "default_host",
        "port_8601",
        "port_8600_other",
    ):
        assert got[name]["status"] == 403, (name, got[name])
    assert got["tls_localhost"]["status"] == 403, got["tls_localhost"]
    # The known FRE-1839 case: a forged `Host: localhost` on :80 gets the automatic redirect, whose target
    # is the guarded `localhost` site. The redirect itself carries no Hermes content.
    forged = scratch.hermes_side([_req("forged", host="localhost")])["forged"]
    assert forged["status"] == 308 and str(forged["location"]).startswith("https://localhost")


def test_a_hindsight_peer_gets_403_on_every_listener_but_the_model_listener(
    scratch: _Scratch,
) -> None:
    """FRE-1856 (code review): the Hindsight server may reach :8600 and nothing else of Caddy."""
    before = len(scratch.hits())
    got = scratch.model_side(
        [
            _req("new_host"),
            _req("pwa_host", host="agent.example.com"),
            _req("default_host", host="caddy"),
            _req("webapp_api", "/api/ws", headers={"Upgrade": "websocket"}),
            _req("port_8601", "/lib/x", port=8601, host="caddy"),
            _req("port_8600_other", "/other", port=8600, host="caddy"),
            _req("port_9200", "/", port=9200, host="caddy"),
            _req("tls_localhost", "/", port=443, tls=True, host="localhost"),
            _req("model_health", "/health", port=8600, host="caddy"),
        ]
    )  # fmt: skip
    for name in (
        "new_host",
        "pwa_host",
        "default_host",
        "webapp_api",
        "port_8601",
        "port_8600_other",
        "port_9200",
        "tls_localhost",
    ):
        assert got[name]["status"] == 403, (name, got[name])
    # Positive control: the allowed path of :8600 is NOT refused by the guard. The scratch upstream does not
    # exist, so Caddy answers a gateway error, never a 403 from the guard.
    assert got["model_health"]["status"] != 403, got["model_health"]
    assert len(scratch.hits()) == before, "a Hindsight peer must never reach the Webapp upstream"


def test_the_hermes_guard_runs_before_the_tunnel_guard_and_the_proxy(scratch: _Scratch) -> None:
    before = len(scratch.hits())
    scratch.hermes_side([_req("x", "/api/ws", headers={"Upgrade": "websocket"})])
    assert len(scratch.hits()) == before, "a Hermes peer must never reach the upstream"


def test_a_cloud_sim_peer_reaches_the_sign_in_with_no_access_check(scratch: _Scratch) -> None:
    """Documented, accepted by the owner: AC-1 holds from the internet, not for a container on cloud-sim."""
    got = scratch.tunnel([_req("peer", "/login")])
    assert got["peer"]["status"] == 200


# ---------------------------------------------------------------- the Origin refusals


_SOCKET_PATHS = ["/api/ws", "/api/host-terminal", "/api/pty", "/api/console"]


_UPGRADE = {"Upgrade": "websocket", "Connection": "Upgrade"}


def _origin_cases(origin_ok: str, origin_bad: str) -> list[dict[str, object]]:
    reqs: list[dict[str, object]] = []
    for path in _SOCKET_PATHS:
        reqs.append(_req(f"bad{path}", path, headers={**_UPGRADE, "Origin": origin_bad}))
        reqs.append(_req(f"ok{path}", path, headers={**_UPGRADE, "Origin": origin_ok}))
    reqs.append(
        _req(
            "bad_text_plain_post",
            "/api/mcp/servers",
            method="POST",
            headers={
                "Origin": origin_bad,
                "Content-Type": "text/plain",
                "Sec-Fetch-Site": "same-site",
            },
            body="{}",
        )
    )
    reqs.append(
        _req(
            "ok_post",
            "/api/mcp/servers",
            method="POST",
            headers={
                "Origin": origin_ok,
                "Content-Type": "application/json",
                "Sec-Fetch-Site": "same-origin",
            },
            body="{}",
        )
    )
    for method in ("PUT", "PATCH", "DELETE"):
        reqs.append(
            _req(
                f"bad_{method}",
                "/api/config",
                method=method,
                headers={"Origin": origin_bad},
                body="{}",
            )
        )
    return reqs


def _opaque_origin_cases() -> list[dict[str, object]]:
    """What a sibling-host page can send without an http(s) Origin (measured with Chromium).

    Measured: a sandboxed iframe sends `Origin: null` with `Sec-Fetch-Site: cross-site` on a fetch and no
    Sec-Fetch header on a socket. A form post that a 307 redirect from the sibling sends on has
    `Origin: null` and `Sec-Fetch-Site: same-site` (a navigation, with the Lax cookies).
    """
    reqs: list[dict[str, object]] = []
    for path in _SOCKET_PATHS:
        for tag, headers in {
            "null_cross": {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
            "null_same": {"Origin": "null", "Sec-Fetch-Site": "same-site"},
            "same_site": {"Sec-Fetch-Site": "same-site"},
        }.items():
            reqs.append(_req(f"bad_{tag}{path}", path, headers={**_UPGRADE, **headers}))
    for tag, headers in {
        "redirected_form": {"Origin": "null", "Sec-Fetch-Site": "same-site"},
        "sandboxed_fetch": {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        "null_no_fetch_metadata": {"Origin": "null"},
        "file_origin": {"Origin": "file://"},
        "same_site_no_origin": {"Sec-Fetch-Site": "same-site"},
        "cross_site_no_origin": {"Sec-Fetch-Site": "cross-site"},
    }.items():
        reqs.append(
            _req(
                f"bad_write_{tag}",
                "/api/mcp/servers",
                method="POST",
                headers={"Content-Type": "text/plain", **headers},
                body="{}",
            )
        )
    return reqs


def _all_refused(got: dict[str, dict[str, object]]) -> None:
    assert any(k.startswith("bad") for k in got)
    for key, row in got.items():
        if key.startswith("bad"):
            assert row["status"] == 403, (key, row)
            assert row["body"] == "Forbidden", (key, row)
        else:
            assert row["status"] == 200, (key, row)  # the same-origin control reaches the upstream


def test_a_sibling_origin_is_refused_on_every_socket_and_every_unsafe_method(
    scratch: _Scratch,
) -> None:
    _all_refused(scratch.tunnel(_origin_cases(f"https://{_HOST}", _SIBLING)))


def test_an_opaque_or_same_site_request_is_refused_on_the_sockets_and_on_unsafe_methods(
    scratch: _Scratch,
) -> None:
    """Origin `null` and `Sec-Fetch-Site: same-site` (a sandboxed iframe, a redirected form post)."""
    before = len(scratch.hits())
    _all_refused(scratch.tunnel(_opaque_origin_cases()))
    assert len(scratch.hits()) == before, "a refused request reached the upstream"


def test_a_refused_origin_never_reaches_the_upstream(scratch: _Scratch) -> None:
    before = len(scratch.hits())
    scratch.tunnel(
        [_req("p", "/api/mcp/servers", method="POST", headers={"Origin": _SIBLING}, body="{}")]
    )
    assert len(scratch.hits()) == before


def test_an_http_page_origin_is_refused_too(scratch: _Scratch) -> None:
    got = scratch.tunnel(
        [_req("http_origin", "/api/mcp/servers", method="POST", headers={"Origin": "http://pwa.scratch.test"}, body="{}")]
    )  # fmt: skip
    assert got["http_origin"]["status"] == 403


@pytest.mark.parametrize("origin", ["app://hermes", "file://", "null", None])
@pytest.mark.parametrize("path", sorted(_SOCKET_PATHS))
def test_the_hermes_desktop_socket_passes(scratch: _Scratch, path: str, origin: str | None) -> None:
    """Hermes Desktop opens its socket from a `file://` page: `Origin: null`, and no Sec-Fetch header.

    Measured with Chromium (the engine of Electron) on a scratch server, and read from the Desktop source
    (the renderer opens the socket itself; the REST calls run in the main process). The ticket is the
    credential, and a page of another origin cannot read it.
    """
    headers = {**_UPGRADE, **({"Origin": origin} if origin is not None else {})}
    got = scratch.tunnel([_req("desktop", path, headers=headers)])
    assert got["desktop"]["status"] == 200


@pytest.mark.parametrize("fetch_site", [{}, {"Sec-Fetch-Site": "none"}])
def test_the_hermes_desktop_rest_call_passes(scratch: _Scratch, fetch_site: dict[str, str]) -> None:
    """Desktop REST calls run in the Electron main process: no Origin, Sec-Fetch-Site `none` or absent."""
    got = scratch.tunnel(
        [_req("rest", "/api/mcp/servers", method="POST", headers=fetch_site, body="{}")]
    )
    assert got["rest"]["status"] == 200


def test_a_sibling_origin_on_a_safe_request_is_not_refused_by_caddy(scratch: _Scratch) -> None:
    """The check is scoped to sockets and unsafe methods (the Hermes gate covers the rest). A plain GET passes."""
    got = scratch.tunnel([_req("get", "/api/status", headers={"Origin": _SIBLING})])
    assert got["get"]["status"] == 200


def _negative_caddy(scratch: _Scratch, tmp_path: Path, transform: Callable[[str], str]) -> str:
    """Start a second Caddy on the scratch networks with a changed copy of the Caddyfile; return its name."""
    text = _scratch_caddyfile(_CADDYFILE.read_text(encoding="utf-8"))
    changed = transform(text)
    assert changed != text, "the seeded negative changed nothing"
    path = tmp_path / "Caddyfile.negative"
    path.write_text(changed, encoding="utf-8")
    name = f"fre1842-negcaddy-{scratch.suffix}"
    _docker(
        "run", "-d", "--name", name, "--network", scratch.tunnel_net, "--network-alias", "negcaddy",
        "-e", f"HERMES_WEB_HOST={_HOST}", "-v", f"{path}:/etc/caddy/Caddyfile:ro", _pinned_caddy_image(),
    )  # fmt: skip
    _docker("network", "connect", "--ip", f"{_H}4", "--alias", "negcaddy", scratch.hermes_net, name)
    _wait_for_caddy(name)
    return name


def _drop_handles(*names: str) -> Callable[[str], str]:
    def transform(text: str) -> str:
        for name in names:
            text = text.replace(f'\thandle @{name} {{\n\t\trespond "Forbidden" 403\n\t}}\n', "")
        return text

    return transform


_OLD_REFUSALS = ("cross_origin_socket", "cross_origin_upgrade")
_NEW_REFUSALS = (
    "null_origin_socket",
    "null_origin_upgrade",
    "same_site_socket",
    "same_site_upgrade",
    "foreign_origin_write",
    "foreign_site_write",
)


def test_seeded_negative_without_the_origin_refusals_the_sibling_request_succeeds(
    scratch: _Scratch, tmp_path: Path
) -> None:
    """The refusal tests above can fail: remove every refusal handle in a copy, and the requests pass."""
    name = _negative_caddy(scratch, tmp_path, _drop_handles(*_OLD_REFUSALS, *_NEW_REFUSALS))
    try:
        cases = _origin_cases(f"https://{_HOST}", _SIBLING) + _opaque_origin_cases()
        got = scratch.tunnel([{**c, "target": "negcaddy"} for c in cases])
        refused = [k for k, row in got.items() if row["status"] == 403]
        assert refused == [], f"a copy without the refusals still refuses: {refused}"
    finally:
        _docker("rm", "-f", name, check=False)


def test_seeded_negative_without_the_opaque_origin_rules_only_those_requests_pass(
    scratch: _Scratch, tmp_path: Path
) -> None:
    """Keep the old `https?://` refusals and drop the new rules: a sibling Origin stays refused on a socket, `null` passes.

    This is the fault that the review found: the first version let `Origin: null` through.
    """
    name = _negative_caddy(scratch, tmp_path, _drop_handles(*_NEW_REFUSALS))
    try:
        got = scratch.tunnel([{**c, "target": "negcaddy"} for c in _opaque_origin_cases()])
        passed = [k for k, row in got.items() if row["status"] == 200]
        assert passed, (
            "without the new rules the opaque-origin requests must pass: the test can fail"
        )
        sibling = scratch.tunnel(
            [_req("s", "/api/ws", target="negcaddy", headers={**_UPGRADE, "Origin": _SIBLING})]
        )
        assert sibling["s"]["status"] == 403
    finally:
        _docker("rm", "-f", name, check=False)


# ---------------------------------------------------------------- the log


def _secret_request() -> dict[str, object]:
    return _req(
        "secret",
        f"/set-cookie?ticket={_SECRETS['ticket']}&token={_SECRETS['token']}"
        f"&relay_ticket={_SECRETS['relay_ticket']}&display_ticket={_SECRETS['display_ticket']}&keep=1",
        headers={
            "X-Hermes-Window-Ticket": _SECRETS["window_ticket"],
            "Cf-Access-Client-Id": _SECRETS["access_id"],
            "Cf-Access-Client-Secret": _SECRETS["access_secret"],
            "Cookie": f"__Host-hermes_session={_SECRETS['cookie']}",
            "Authorization": f"Bearer {_SECRETS['authorization']}",
            "Sec-WebSocket-Protocol": f"hermes-plugin-v1, hermes-plugin-ticket.{_SECRETS['protocol']}",
        },
    )


def test_the_log_holds_no_credential_and_keeps_the_rest_of_the_request(scratch: _Scratch) -> None:
    got = scratch.tunnel([_secret_request()])
    assert got["secret"]["status"] == 200
    log = scratch.caddy_log()
    assert "keep=1" in log, (
        "the log must still record the request (a filter that drops the line passes a grep)"
    )
    assert _HOST in log
    leaked = [name for name, value in _SECRETS.items() if value in log]
    assert leaked == [], f"values in the access log: {leaked}"


def _neg_log(name: str) -> str:
    return _docker(
        "exec", name, "sh", "-c", "cat /var/log/caddy/access.log 2>/dev/null || true"
    ).stdout


def test_seeded_negative_the_same_request_leaks_where_no_filter_applies(
    scratch: _Scratch, tmp_path: Path
) -> None:
    """The grep above can fail.

    Before FRE-1981 the listener :8600 logged plain JSON, and it was the leak that this test showed.
    Every block filters now, so a copy of the Caddyfile turns the filter of the Webapp block into
    plain JSON, and the grep must find the access token and the protocol value there.
    """

    def no_filter(text: str) -> str:
        start = text.index("\t\tformat filter {\n", text.index("{$HERMES_WEB_HOST"))
        end = text.index("\t\t\twrap json\n\t\t}\n", start) + len("\t\t\twrap json\n\t\t}\n")
        return text[:start] + "\t\tformat json\n" + text[end:]

    name = _negative_caddy(scratch, tmp_path, no_filter)
    try:
        scratch.tunnel([{**_secret_request(), "target": "negcaddy"}])
        log = _neg_log(name)
        assert _SECRETS["access_id"] in log and _SECRETS["protocol"] in log
    finally:
        _docker("rm", "-f", name, check=False)


def test_seeded_negative_the_response_filter_under_the_wrong_name_leaks_the_protocol_value(
    scratch: _Scratch, tmp_path: Path
) -> None:
    """The first version named the response field `response>headers`. Caddy logs `resp_headers`.

    Caddy hides Set-Cookie by itself, but not Sec-WebSocket-Protocol, so this value shows the difference.
    """

    def wrong_name(text: str) -> str:
        return text.replace("resp_headers>", "response>headers>")

    name = _negative_caddy(scratch, tmp_path, wrong_name)
    try:
        scratch.tunnel([{**_secret_request(), "target": "negcaddy"}])
        log = _neg_log(name)
        assert _SECRETS["resp_protocol"] in log, "the wrong field name must leak: the test can fail"
    finally:
        _docker("rm", "-f", name, check=False)


def test_seeded_negative_without_the_new_ticket_deletes_those_values_leak(
    scratch: _Scratch, tmp_path: Path
) -> None:
    def drop(text: str) -> str:
        for line in (
            "\t\t\trequest>headers>X-Hermes-Window-Ticket delete\n",
            "\t\t\t\tdelete relay_ticket\n",
            "\t\t\t\tdelete display_ticket\n",
        ):
            assert line in text, line
            text = text.replace(line, "")
        return text

    name = _negative_caddy(scratch, tmp_path, drop)
    try:
        scratch.tunnel([{**_secret_request(), "target": "negcaddy"}])
        log = _neg_log(name)
        for key in ("window_ticket", "relay_ticket", "display_ticket"):
            assert _SECRETS[key] in log, key
        assert _SECRETS["ticket"] not in log  # the ones that stay in the filter are still hidden
    finally:
        _docker("rm", "-f", name, check=False)


def test_the_adapted_log_encoder_names_the_fields_that_caddy_logs() -> None:
    """Check the filter config itself: `caddy adapt` on the pinned image, with the repository Caddyfile."""
    proc = _docker(
        "run", "--rm", "-v", f"{_CADDYFILE}:/etc/caddy/Caddyfile:ro", _pinned_caddy_image(),
        "caddy", "adapt", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
    )  # fmt: skip
    logs = json.loads(proc.stdout)["logging"]["logs"]
    fields: dict[str, object] | None = None
    for cfg in logs.values():
        encoder = cfg.get("encoder", {})
        if "request>headers>X-Hermes-Window-Ticket" in encoder.get("fields", {}):
            fields = encoder["fields"]
    assert fields is not None, "no logger deletes X-Hermes-Window-Ticket"
    assert not [k for k in fields if k.startswith("response>")], "Caddy logs `resp_headers`"
    for key in ("resp_headers>Set-Cookie", "resp_headers>Sec-Websocket-Protocol"):
        assert fields[key] == {"filter": "delete"}, key
    query = fields["request>uri"]
    assert isinstance(query, dict)
    names = {a["parameter"] for a in query["actions"] if a["type"] == "delete"}
    assert {"ticket", "token", "relay_ticket", "display_ticket"} <= names


# ---------------------------------------------------------------- the bind (webapp.host)


def test_a_peer_on_the_private_network_cannot_reach_the_pinned_listener(scratch: _Scratch) -> None:
    """Hermes binds the Webapp to its pinned address on the Hermes network.

    A container on hermes-private (the Signal daemon, the egress proxy) dials the other address of Hermes
    and is refused. Caddy is allowed.
    """
    private = scratch.run_client(
        scratch.private_net, f"{_P}50", [{"name": "p", "target": _STUB_PRIVATE_IP, "port": 9120, "path": "/api/health", "host": "x"}]
    )  # fmt: skip
    assert private["p"]["status"] is None, private["p"]
    via_caddy = scratch.tunnel([_req("c", "/api/health")])
    assert via_caddy["c"]["status"] == 200


def test_seeded_negative_a_listener_on_all_addresses_is_reachable_from_the_private_network(
    scratch: _Scratch,
) -> None:
    """The refusal above can fail.

    The same stub on 0.0.0.0 (the Hermes default) answers a peer on the private network, so the specific
    bind is what closes the path.
    """
    name = f"fre1842-wide-{scratch.suffix}"
    try:
        _docker(
            "run", "-d", "--name", name, "--network", scratch.private_net, "--ip", f"{_P}9",
            "--entrypoint", _PYTHON, _HERMES_IMAGE, "-I", "-c", _STUB, _SECRETS["set_cookie"], "0.0.0.0",
        )  # fmt: skip
        for _ in range(30):
            probe = scratch.run_client(
                scratch.private_net,
                f"{_P}52",
                [
                    {
                        "name": "w",
                        "target": f"{_P}9",
                        "port": 9120,
                        "path": "/api/health",
                        "host": "x",
                    }
                ],
            )
            if probe["w"]["status"] == 200:
                break
            time.sleep(0.5)
        assert probe["w"]["status"] == 200, probe["w"]
    finally:
        _docker("rm", "-f", name, check=False)


def _validate(caddyfile: Path) -> subprocess.CompletedProcess[str]:
    """`caddy validate` on the pinned image, with no network. This is the check of deploy step 5."""
    return _docker(
        "run", "--rm", "--network", "none",
        "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro",
        _pinned_caddy_image(),
        "caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
        check=False,
    )  # fmt: skip


def test_the_caddyfile_validates_on_the_pinned_image() -> None:
    result = _validate(_CADDYFILE)
    assert result.returncode == 0, result.stderr[-400:]
    assert "Valid configuration" in result.stdout + result.stderr


def test_seeded_negative_validate_refuses_a_broken_caddyfile(tmp_path: Path) -> None:
    """The check of deploy step 5 must be able to fail: an unknown matcher is refused with exit 1."""
    broken = tmp_path / "Caddyfile"
    broken.write_text(
        _CADDYFILE.read_text(encoding="utf-8").replace("header_regexp", "header_regexpX")
    )
    result = _validate(broken)
    assert result.returncode == 1
    assert "header_regexpX" in result.stderr
