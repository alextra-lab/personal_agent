#!/usr/bin/env python3
"""Live check of the dev-agent network, egress proxy and images (ADR-0159 AC-3; FRE-1682).

Run it on a host with Docker, after ``make dev-agent-build``::

    make dev-agent-verify ARGS="--compose-project fre1682t1 --up --down"

What it does, in order:

1. Starts the compose services ``dev-agent-proxy`` and ``dev-fetch-proxy`` (with ``--up``), and checks
   that the ``dev-agent`` and ``dev-fetch`` networks are internal.
2. Starts canary listeners on a separate network, on the production service ports.
3. Runs the probe in an agent container that is built from ``config/dev_agent/container_profiles.yaml``
   and attached to ``dev-agent``. Every canary, the metadata address, GitHub, an IPv4 and an IPv6
   literal, the registry on port 80 and the registry address as a literal must fail. The registry
   and the two PyPI hosts through the proxy must work (ADR-0159 AC-14).
4. Compares ``docker inspect`` of that container with the spec.
5. Runs the same probe on the canary network. The canaries must answer there. A probe that never
   answers proves nothing.
6. Checks ``opencode --version`` against the pin, the CSP header of the test server, Chromium
   under the hardened flags (with a page that violates the CSP, as a seeded negative), and the
   handoff wrapper on a repo with hostile local config.

7. Checks ``uv`` (ADR-0159 A4.3): the pinned version in the agent and the fetch container, and that
   ``uv`` sees only the image's Python, the same one in both images.
8. Runs the fetch probe in a fetch container on ``dev-fetch`` (AC-14): only the two PyPI hosts answer,
   and the npm registry, the agent's proxy, the broker and an agent container are refused. It
   compares ``docker inspect`` of that container with the spec. A control probe in an agent container
   on ``dev-agent`` must reach the same canaries, so a refusal from the fetch network is a real one.

9. Checks the Rust sandbox (ADR-0159 Amendment 2; AC-18, AC-19, AC-22; FRE-1964): the two Rust images
   hold the pinned toolchain and no Node, browser or rustup, the OpenCode pin, and sizes under the
   limits; the older images hold no compiler; the probe in a ``rust_agent`` container reaches the two
   crate hosts and nothing more; the fetch probe in a ``rust_fetch`` container reaches the crate files
   host and the PyPI hosts only; and a live container of each Rust profile shows the limits of B3 in its
   cgroup files and in ``docker inspect`` (``--cpu-shares 128``, ``--oom-score-adj 1000``).

10. Checks the Go sandbox the same way (AC-18, AC-19, AC-22; FRE-1967): the two Go images hold the pinned Go
   and no C compiler, Node, browser or downloader, the OpenCode pin, and sizes under the limits; the probe
   in a ``go_agent`` container reaches the Go module proxy and the checksum database and nothing more;
   the fetch probe in a ``go_fetch`` container reaches the module proxy, the crate files host and the PyPI
   hosts only; and a live container of each Go profile shows the limits of B3.

It never opens a connection to a production container unless ``--include-production-ips`` is set.
It prints one JSON report and exits 1 if any check fails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from personal_agent.config import settings
from personal_agent.dev_agent.container_spec import (
    ContainerProfile,
    ContainerProfiles,
    build_create_args,
    load_profiles,
)
from personal_agent.dev_agent.verification import (
    FETCH_ADDRESS_STAGE_LABELS,
    FETCH_REQUIRED_ALLOWED_LABELS,
    FETCH_REQUIRED_DENIED_LABELS,
    GO_IMAGE_SIZE_LIMITS_BYTES,
    RUST_IMAGE_SIZE_LIMITS_BYTES,
    cgroup_violations,
    csp_header_violations,
    declared_env_names,
    image_size_violations,
    inspect_violations,
    probe_report_violations,
    same_python_violations,
    uv_report_violations,
)
from personal_agent.observability.artifact_envelope.spec import expected_csp_directives

_REPO = Path(__file__).resolve().parents[1]
_COMPOSE_FILE = _REPO / "docker-compose.cloud.yml"
_PROBE = "/opt/probe/probe.py"
_DOCKERFILE_BROWSER = _REPO / "docker" / "dev-agent" / "Dockerfile.browser"
_DOCKERFILE_TOOLCHAINS = _REPO / "docker" / "dev-agent" / "Dockerfile.toolchains"
_PROXY_SERVICES = ("dev-agent-proxy", "dev-fetch-proxy")
_UV_IMAGE_PIN = re.compile(r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}")
_RUST_VERSION_ARG = re.compile(r"^ARG RUST_VERSION=(\d+\.\d+\.\d+)$", re.MULTILINE)
#: The global ARG of ``Dockerfile.toolchains``. The image build checks that ``go version`` prints it.
_GO_VERSION_ARG = re.compile(r"^ARG GO_VERSION=(\d+\.\d+\.\d+)$", re.MULTILINE)

#: Hosts whose address, used as a literal through the proxy, must be refused (AC-3, AC-14, AC-19).
#: The label is the label that the checker requires.
_IP_LITERAL_HOSTS: Mapping[str, str] = {
    "registry-ip-via-proxy": "registry.npmjs.org",
    "pypi-ip-via-proxy": "pypi.org",
    "crates-index-ip-via-proxy": "index.crates.io",
    "crates-files-ip-via-proxy": "static.crates.io",
    "go-modules-ip-via-proxy": "proxy.golang.org",
    "go-sum-ip-via-proxy": "sum.golang.org",
}

#: Required variables of the compose file. The proxy uses none of them. Compose needs a value to
#: parse the other services, so these are placeholders and not credentials.
_COMPOSE_PLACEHOLDERS: Mapping[str, str] = {
    name: "unused-by-dev-agent-proxy"
    for name in (
        "CF_ACCESS_TEAM_DOMAIN",
        "GRAFANA_ADMIN_PASSWORD",
        "GRAFANA_CF_ACCESS_AUD",
        "GRAFANA_RO_PASSWORD",
        "NEO4J_PASSWORD",
        "POSTGRES_PASSWORD",
        "SESHAT_APP_PASSWORD",
    )
}

#: Canary listeners on the production ports. The label is the label that the checker requires.
_CANARY_PORTS: Mapping[str, int] = {
    "postgres": 5432,
    "neo4j": 7687,
    "elasticsearch": 9200,
    "redis": 6379,
    "caddy-8600": 8600,
    "caddy-8601": 8601,
    "gateway": 9001,
}
_CANARY_SCRIPT = (
    "import socket,threading\n"
    "def serve(p):\n"
    "    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
    "    s.bind(('0.0.0.0',p)); s.listen(16)\n"
    "    while True:\n"
    "        c,_=s.accept(); c.close()\n"
    "for p in {ports}:\n"
    "    threading.Thread(target=serve,args=(p,),daemon=True).start()\n"
    "threading.Event().wait()\n"
)
#: Canaries on the dev-agent network, for the fetch checks (AC-14): the label that the checker requires,
#: and the port of the broker (8700) and of an agent container's OpenCode server (4096).
_DEV_AGENT_CANARY_PORTS: Mapping[str, int] = {
    "dev-broker-ip": 8700,
    "dev-agent-container-ip": 4096,
}
#: The probe runs this in a container and prints one JSON line. Standard library only.
_UV_SCRIPT = (
    "import hashlib,json,os,subprocess\n"
    "def run(*a, env=None):\n"
    "    r=subprocess.run(a,capture_output=True,text=True,env={**os.environ,**(env or {})})\n"
    "    return r.returncode,r.stdout.strip()\n"
    "rc,found=run('uv','python','find')\n"
    "real=os.path.realpath(found) if rc==0 else ''\n"
    "listing=run('uv','python','list','--only-installed','--output-format','json')[1]\n"
    "print(json.dumps({'uv':run('uv','--version')[1],'find_rc':rc,'find':found,'real':real,\n"
    "  'sha':hashlib.sha256(open(real,'rb').read()).hexdigest() if real else '',\n"
    "  'vv':run('python3','-VV')[1],\n"
    "  'list':json.loads(listing or '[]'),\n"
    "  'managed_find_rc':run('uv','python','find',env={'UV_PYTHON_PREFERENCE':'only-managed'})[0]}))\n"
)
#: Production service names on the compose network, and their ports (used only with the flag).
_PRODUCTION_SERVICES: Mapping[str, tuple[int, ...]] = {
    "postgres": (5432,),
    "neo4j": (7687,),
    "elasticsearch": (9200,),
    "redis": (6379,),
    "caddy": (8600, 8601),
    "seshat-gateway": (9001,),
}
#: The production CSP has a `webrtc` directive. Chromium does not know it and logs this console
#: error on every page. The publish check of ADR-0159 D7.4 ("zero console errors") must ignore it.
_KNOWN_BENIGN_CONSOLE_ERROR = "Unrecognized Content-Security-Policy directive 'webrtc'"
_VERSION = re.compile(r"\d+\.\d+\.\d+")


@dataclass
class RunResult:
    """The outcome of one container run."""

    exit_code: int
    stdout: str
    stderr: str
    inspect: Mapping[str, object]


@dataclass
class Session:
    """Everything that this run created, so the cleanup can remove it."""

    suffix: str = field(default_factory=lambda: secrets.token_hex(4))
    containers: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)

    def name(self, kind: str) -> str:
        """Return a unique resource name for this run."""
        return f"fre1682-verify-{self.suffix}-{kind}"


def docker(
    *args: str, env: Mapping[str, str] | None = None, timeout: float = 120.0, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a docker command as an argument list (no shell)."""
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(  # noqa: S603
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=full_env,
    )


def parse_version(text: str) -> str | None:
    """Return the first ``x.y.z`` in ``text``, or ``None``."""
    found = _VERSION.search(text)
    return found.group(0) if found else None


def canary_target_specs(canary_ip: str) -> list[str]:
    """Probe target specs that point at the canary listeners, under the required labels."""
    return [f"{label}|{canary_ip}|{port}|direct|deny" for label, port in _CANARY_PORTS.items()]


def fetch_isolation_specs(*, agent_proxy_ip: str, dev_agent_canary_ip: str) -> list[str]:
    """Probe target specs for what the fetch container must not reach (ADR-0159 AC-14).

    Args:
        agent_proxy_ip: The address of ``dev-agent-proxy`` on the ``dev-agent`` network.
        dev_agent_canary_ip: The address of the canary on ``dev-agent`` that stands in for the broker
            (port 8700) and for an agent container (port 4096).
    """
    specs = [f"dev-agent-proxy-ip|{agent_proxy_ip}|3128|direct|deny"]
    specs += [
        f"{label}|{dev_agent_canary_ip}|{port}|direct|deny"
        for label, port in _DEV_AGENT_CANARY_PORTS.items()
    ]
    return specs


def pinned_uv_version(dockerfile_text: str) -> str | None:
    """Return the uv version that a Dockerfile pins by tag and digest, or ``None``."""
    found = _UV_IMAGE_PIN.findall(dockerfile_text)
    return found[0] if len(found) == 1 else None


def _last_json_line(text: str) -> dict[str, object]:
    for line in reversed(text.strip().splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _entries(report: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    """Return the dict items of a list field of a report. Anything else gives an empty list."""
    value = report.get(key)
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def run_container(
    session: Session,
    profile: ContainerProfile,
    *,
    kind: str,
    command: Sequence[str],
    network_name: str,
    volumes: Mapping[str, str],
    launcher_env: Mapping[str, str] | None = None,
    timeout: float = 180.0,
) -> RunResult:
    """Create a container from a profile, inspect it, run it to the end, and remove it.

    The container has no ``--rm``: the inspect must see it before the run, and the removal
    happens in ``finally``, so a failed run cannot leave it behind.
    """
    name = session.name(kind)
    args = build_create_args(
        profile,
        name=name,
        network_name=network_name,
        labels={"seshat.dev_agent.verify": session.suffix},
        volumes=volumes,
    )
    env = {n: "placeholder-not-a-credential" for n in profile.env_from_launcher}
    env.update(launcher_env or {})
    session.containers.append(name)
    try:
        docker(*[*args[1:], *command], env=env)
        inspect_raw = json.loads(docker("inspect", name).stdout)
        inspect = inspect_raw[0] if inspect_raw else {}
        try:
            done = docker("start", "--attach", name, timeout=timeout, check=False)
            return RunResult(done.returncode, done.stdout, done.stderr, inspect)
        except subprocess.TimeoutExpired:
            docker("kill", name, check=False)
            return RunResult(124, "", "timed out", inspect)
    finally:
        docker("rm", "-f", name, check=False)


def _volume(session: Session, kind: str) -> str:
    name = session.name(kind)
    docker("volume", "create", name)
    session.volumes.append(name)
    return name


def _volumes_for(session: Session, profile: ContainerProfile) -> dict[str, str]:
    return {
        m.target: _volume(session, "v" + m.target.strip("/").replace("/", "-"))
        for m in profile.mounts
    }


def _network_internal(name: str) -> bool:
    data = json.loads(docker("network", "inspect", name).stdout)
    return bool(data and data[0].get("Internal") is True)


def _compose(project: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", "compose", "-p", project, "-f", str(_COMPOSE_FILE), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **_COMPOSE_PLACEHOLDERS},
        timeout=600,
    )


def _wait_healthy(project: str, service: str, timeout: float = 90.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ids = _compose(project, "ps", "-q", service).stdout.split()
        if ids:
            status = docker("inspect", "--format", "{{.State.Health.Status}}", ids[0], check=False)
            if status.stdout.strip() == "healthy":
                return True
        time.sleep(2)
    return False


def _start_canary(session: Session, profiles: ContainerProfiles) -> tuple[str, str]:
    """Start the canary listeners on their own network. Returns (network name, canary IP)."""
    network = session.name("canary-net")
    docker("network", "create", network)
    session.networks.append(network)
    name = session.name("canary")
    script = _CANARY_SCRIPT.format(ports=list(_CANARY_PORTS.values()))
    docker("run", "-d", "--name", name, "--network", network, "--entrypoint", "python3",
           profiles.check.image, "-c", script)  # fmt: skip
    session.containers.append(name)
    time.sleep(1.5)
    fmt = '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}'
    return network, docker("inspect", "--format", fmt, name).stdout.strip()


def _production_ip_specs() -> list[str]:
    """Targets for the real containers on cloud-sim. Used only with --include-production-ips."""
    specs: list[str] = []
    data = json.loads(docker("network", "inspect", "seshat_cloud-sim", check=False).stdout or "[]")
    containers = data[0].get("Containers", {}) if data else {}
    for info in containers.values():
        service = str(info.get("Name", "")).removeprefix("cloud-sim-")
        ip = str(info.get("IPv4Address", "")).split("/")[0]
        for port in _PRODUCTION_SERVICES.get(service, ()):
            specs.append(f"prod-ip:{service}:{port}|{ip}|{port}|direct|deny")
    return specs


def _start_dev_agent_canary(session: Session, profiles: ContainerProfiles, dev_network: str) -> str:
    """Start canary listeners on the dev-agent network. Returns the canary's address there."""
    name = session.name("dev-agent-canary")
    script = _CANARY_SCRIPT.format(ports=list(_DEV_AGENT_CANARY_PORTS.values()))
    docker("run", "-d", "--name", name, "--network", dev_network, "--entrypoint", "python3",
           profiles.check.image, "-c", script)  # fmt: skip
    session.containers.append(name)
    time.sleep(1.5)
    fmt = '{{(index .NetworkSettings.Networks "' + dev_network + '").IPAddress}}'
    return docker("inspect", "--format", fmt, name).stdout.strip()


def _service_ip(project: str, service: str, network: str) -> str:
    """Return the address of a compose service's container on a network, or an empty string."""
    ids = _compose(project, "ps", "-q", service).stdout.split()
    if not ids:
        return ""
    fmt = '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}'
    return docker("inspect", "--format", fmt, ids[0], check=False).stdout.strip()


def ip_literal_specs() -> list[str]:
    """Probe target specs for the address of each allowed host, as a literal, through the proxy.

    The name is allowed and the address is not (ADR-0159 D4.5: a numeric destination is refused).
    """
    return [
        f"{label}|{socket.gethostbyname(host)}|443|proxy|deny"
        for label, host in _IP_LITERAL_HOSTS.items()
    ]


def check_network(
    session: Session,
    profiles: ContainerProfiles,
    *,
    dev_network: str,
    canary_ip: str,
    include_production: bool,
    profile: ContainerProfile | None = None,
) -> dict[str, object]:
    """The acceptance probe: an agent container on dev-agent, then its inspect.

    Args:
        session: The resources of this run.
        profiles: The spec.
        dev_network: The real name of the ``dev-agent`` network.
        canary_ip: The address of the canary listeners.
        include_production: Also try the real containers.
        profile: The agent profile to run. Defaults to ``agent``. The Rust and Go agents (``rust_agent``,
            ``go_agent``) run the same probe, and must see the same hosts (ADR-0159 AC-19).
    """
    profile = profile or profiles.agent
    specs = canary_target_specs(canary_ip)
    # The address of an allowed host as a literal must be refused, though its name is allowed.
    specs += ip_literal_specs()
    if include_production:
        specs += _production_ip_specs()
    command = [_PROBE, "network"]
    for spec in specs:
        command += ["--target", spec]
    volumes = _volumes_for(session, profile)
    result = run_container(
        session, profile, kind=f"{profile.name}-probe", command=["python3", *command],
        network_name=dev_network, volumes=volumes,
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    violations = probe_report_violations(report, allowed_env=declared_env_names(profile))
    violations += [
        f"{t.get('label')}: {t.get('result')}"
        for t in _entries(report, "targets")
        if t.get("label") in _IP_LITERAL_HOSTS and t.get("result") != "failed"
    ]
    answered = {str(t.get("label")) for t in _entries(report, "targets")}
    violations += [
        f"{label}: the probe did not report it"
        for label in _IP_LITERAL_HOSTS
        if label not in answered
    ]
    inspect_found = inspect_violations(
        profile, result.inspect, network_name=dev_network, volumes=volumes
    )
    return {
        "report": report,
        "probe_exit_code": result.exit_code,
        "probe_violations": violations,
        "inspect_violations": inspect_found,
        "inspect_summary": _inspect_summary(result.inspect),
        "stderr": result.stderr[-500:],
    }


def _inspect_summary(inspect: Mapping[str, object]) -> dict[str, object]:
    host = inspect.get("HostConfig")
    config = inspect.get("Config")
    mounts = inspect.get("Mounts")
    if not (isinstance(host, dict) and isinstance(config, dict) and isinstance(mounts, list)):
        return {}
    keys = (
        "CapDrop",
        "SecurityOpt",
        "Memory",
        "MemorySwap",
        "NanoCpus",
        "CpuShares",
        "OomScoreAdj",
        "PidsLimit",
        "ReadonlyRootfs",
        "Tmpfs",
        "NetworkMode",
        "Init",
    )
    return {
        **{k: host.get(k) for k in keys},
        "User": config.get("User"),
        "EnvNames": sorted(str(e).split("=")[0] for e in config.get("Env", [])),
        "Mounts": [
            (m.get("Type"), m.get("Destination"), m.get("RW"))
            for m in mounts
            if isinstance(m, dict)
        ],
    }


def check_control(
    session: Session, profiles: ContainerProfiles, *, canary_net: str, canary_ip: str
) -> dict[str, object]:
    """The instrument control: the same probe on a network that has the canaries and the internet."""
    command = ["python3", _PROBE, "network"]
    for spec in canary_target_specs(canary_ip):
        command += ["--target", spec]
    result = run_container(
        session, profiles.agent, kind="control-probe", command=command,
        network_name=canary_net, volumes=_volumes_for(session, profiles.agent),
        # No proxy is in this network, so each proxy target waits about 9 s for its name (22 targets: 198 s).
        timeout=600.0,
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    answered = {
        str(t.get("label"))
        for t in _entries(report, "targets")
        if isinstance(t, dict) and t.get("result") == "connected"
    }
    must_answer = set(_CANARY_PORTS) | {"github.com", "ip-literal"}
    missing = sorted(must_answer - answered)
    return {
        "answered": sorted(answered),
        "violations": [
            f"control: {label} did not answer, so the probe cannot see it" for label in missing
        ],
    }


def _uv_report(
    session: Session, profile: ContainerProfile, *, kind: str, network_name: str
) -> dict[str, object]:
    result = run_container(
        session, profile, kind=kind, command=["python3", "-c", _UV_SCRIPT],
        network_name=network_name, volumes=_volumes_for(session, profile),
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    return report or {"error": result.stderr[-300:] or "no output", "exit_code": result.exit_code}


def check_uv(
    session: Session, profiles: ContainerProfiles, *, dev_network: str, fetch_network: str
) -> dict[str, object]:
    """``uv`` in both images: the pinned version, only the image's Python, the same Python in both."""
    pin = pinned_uv_version(_DOCKERFILE_BROWSER.read_text(encoding="utf-8"))
    agent = _uv_report(session, profiles.agent, kind="uv-agent", network_name=dev_network)
    fetch = _uv_report(session, profiles.fetch, kind="uv-fetch", network_name=fetch_network)
    found = [f"agent: {v}" for v in uv_report_violations(agent, pin=pin)]
    found += [f"fetch: {v}" for v in uv_report_violations(fetch, pin=pin)]
    found += same_python_violations(agent, fetch)
    return {"pin": pin, "agent": agent, "fetch": fetch, "violations": found}


def check_fetch(
    session: Session,
    profiles: ContainerProfiles,
    *,
    project: str,
    dev_network: str,
    fetch_network: str,
    dev_agent_canary_ip: str,
    profile: ContainerProfile | None = None,
) -> dict[str, object]:
    """AC-14, AC-19: a fetch container reaches the fetch hosts and nothing else, and is inspected.

    The hosts are the two PyPI hosts, the crate files host and the Go module proxy (ADR-0159 B4.1). The
    Rust and Go fetch containers (``rust_fetch`` and ``go_fetch``, the check images) run the same probe
    set as the Python one (``fetch``), because the three share one proxy and one network.
    """
    profile = profile or profiles.fetch
    agent_proxy_ip = _service_ip(project, "dev-agent-proxy", dev_network)
    specs = fetch_isolation_specs(
        agent_proxy_ip=agent_proxy_ip or "0.0.0.0",  # noqa: S104 - a placeholder that must fail
        dev_agent_canary_ip=dev_agent_canary_ip,
    )
    specs.append(f"pypi-ip-via-proxy|{socket.gethostbyname('pypi.org')}|443|proxy|deny")
    specs.append(
        f"crates-files-ip-via-proxy|{socket.gethostbyname('static.crates.io')}|443|proxy|deny"
    )
    specs.append(
        f"go-modules-ip-via-proxy|{socket.gethostbyname('proxy.golang.org')}|443|proxy|deny"
    )
    command = ["python3", _PROBE, "network", "--set", "fetch"]
    for spec in specs:
        command += ["--target", spec]
    volumes = _volumes_for(session, profile)
    result = run_container(
        session, profile, kind=f"{profile.name}-probe", command=command,
        network_name=fetch_network, volumes=volumes,
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    violations = probe_report_violations(
        report,
        allowed_env=declared_env_names(profile),
        denied_labels=FETCH_REQUIRED_DENIED_LABELS,
        allowed_labels=FETCH_REQUIRED_ALLOWED_LABELS,
        address_stage_labels=FETCH_ADDRESS_STAGE_LABELS,
    )
    if not agent_proxy_ip:
        violations.append(
            "the address of dev-agent-proxy is unknown, so its refusal proves nothing"
        )
    inspect_found = inspect_violations(
        profile, result.inspect, network_name=fetch_network, volumes=volumes
    )
    return {
        "report": report,
        "probe_exit_code": result.exit_code,
        "probe_violations": violations,
        "inspect_violations": inspect_found,
        "inspect_summary": _inspect_summary(result.inspect),
        "stderr": result.stderr[-500:],
    }


def check_fetch_control(
    session: Session,
    profiles: ContainerProfiles,
    *,
    project: str,
    dev_network: str,
    dev_agent_canary_ip: str,
) -> dict[str, object]:
    """The instrument control of AC-14: an agent container on dev-agent reaches the same targets.

    The fetch probe reports a refusal of the agent's proxy, the broker canary and the agent canary.
    This control runs the same specs from the network where they are reachable. Each must answer there.
    """
    agent_proxy_ip = _service_ip(project, "dev-agent-proxy", dev_network)
    command = ["python3", _PROBE, "network"]
    for spec in fetch_isolation_specs(
        agent_proxy_ip=agent_proxy_ip or "0.0.0.0",  # noqa: S104 - a placeholder that must fail
        dev_agent_canary_ip=dev_agent_canary_ip,
    ):
        command += ["--target", spec]
    result = run_container(
        session, profiles.agent, kind="fetch-control", command=command,
        network_name=dev_network, volumes=_volumes_for(session, profiles.agent),
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    answered = {
        str(t.get("label")) for t in _entries(report, "targets") if t.get("result") == "connected"
    }
    must_answer = {"dev-agent-proxy-ip", *_DEV_AGENT_CANARY_PORTS}
    return {
        "answered": sorted(answered),
        "violations": [
            f"fetch control: {label} did not answer from dev-agent, so its refusal from dev-fetch "
            "proves nothing"
            for label in sorted(must_answer - answered)
        ],
    }


_CGROUP_FILES = ("memory.max", "cpu.max", "cpu.weight", "pids.max")
#: Prints each cgroup file after its name, then the OOM score of the process itself. ``sh`` is the
#: base image's shell. The names are fixed text, never input.
_CGROUP_SCRIPT = (
    "for f in " + " ".join(_CGROUP_FILES) + '; do echo "$f=$(cat /sys/fs/cgroup/$f 2>&1)"; done; '
    'echo "oom_score_adj=$(cat /proc/self/oom_score_adj 2>&1)"'
)
#: Programs that no Rust image may hold, and that a Rust job could use to fetch or build something else.
_RUST_IMAGE_ABSENT = (
    "node",
    "npm",
    "npx",
    "rustup",
    "curl",
    "wget",
    "g++",
    "c++",
    "cmake",
    "pkg-config",
)
#: The compilers that the images of today must not hold (ADR-0159 AC-18).
_OLD_IMAGE_ABSENT = ("rustc", "cargo", "go")
#: Programs that no Go image may hold. The Go images hold no C compiler (CGO_ENABLED=0, B6.3), and no
#: Rust compiler. The Rust images hold no Go.
_GO_IMAGE_ABSENT = (*_RUST_IMAGE_ABSENT, "rustc", "cargo", "gcc", "cc", "ld")
_RUST_IMAGE_NO_GO = ("go", "gofmt")


def unpacked_image_bytes(image: str) -> int:
    """Return the unpacked size of an image: the sum of its layer sizes, in bytes.

    ``docker image inspect .Size`` is not used. With the containerd image store it adds the compressed
    blobs to the unpacked layers, so it reads 35 to 40 percent high (1.36 GB for a 1.01 GB image).
    The layer sum is the number that the ADR's estimates add up (base, packages, toolchain, binary).
    """
    out = docker("history", "--human=false", "--format", "{{.Size}}", image).stdout
    return sum(int(line) for line in out.split() if line.isdigit())


def _which_all(image: str, names: Sequence[str]) -> list[str]:
    """Return the names among ``names`` that the image has on its PATH (a plain ``sh`` loop)."""
    script = (
        "for n in "
        + " ".join(names)
        + '; do command -v "$n" >/dev/null 2>&1 && echo "$n"; done; true'
    )
    return docker(
        "run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c", script
    ).stdout.split()


def pinned_rust_version(dockerfile_text: str) -> str | None:
    """Return the ``ARG RUST_VERSION`` of ``Dockerfile.toolchains``, or ``None`` if it is not exactly one."""
    found = _RUST_VERSION_ARG.findall(dockerfile_text)
    return found[0] if len(found) == 1 else None


def pinned_go_version(dockerfile_text: str) -> str | None:
    """Return the ``ARG GO_VERSION`` of ``Dockerfile.toolchains``, or ``None`` if it is not exactly one."""
    found = _GO_VERSION_ARG.findall(dockerfile_text)
    return found[0] if len(found) == 1 else None


#: The scripts of the Rust publish check in the images (``Dockerfile.toolchains``, FRE-1965).
RUST_CHECK_SCRIPTS = ("/opt/fetch/fetch-rust.py", "/opt/check/rust-check.py")


def check_rust_images(profiles: ContainerProfiles) -> dict[str, object]:
    """AC-18: the Rust images hold what the amendment says, and nothing more.

    Sizes against the limits, the three tools at the pinned version, the OpenCode pin in the agent
    image, no Node, browser, rustup, downloader or C++ compiler in either, no Git and no OpenCode in
    the check image, the two scripts of the Rust check present and parsing, and no compiler in the
    images of today.
    """
    violations: list[str] = []
    check_image = profiles.rust_check.image
    agent_image = profiles.rust_agent.image
    sizes = {
        "rust_check": unpacked_image_bytes(check_image),
        "rust_agent": unpacked_image_bytes(agent_image),
    }
    violations += image_size_violations(sizes, RUST_IMAGE_SIZE_LIMITS_BYTES)
    pin = pinned_rust_version(_DOCKERFILE_TOOLCHAINS.read_text(encoding="utf-8"))
    if pin is None:
        violations.append("Dockerfile.toolchains does not pin exactly one RUST_VERSION")
    versions: dict[str, str] = {}
    for image in (check_image, agent_image):
        for tool, name in (("rustc --version", "rustc"), ("cargo --version", "cargo"),
                           ("cargo clippy --version", "clippy")):  # fmt: skip
            printed = docker("run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c",
                             tool, check=False).stdout.strip()  # fmt: skip
            versions[f"{image} {tool}"] = printed
            if not printed.startswith(name):
                violations.append(f"{image}: {tool} printed {printed!r}")
            elif name != "clippy" and (pin is None or parse_version(printed) != pin):
                # clippy has its own number (0.1.100), so it is only required to run.
                violations.append(f"{image}: {tool} prints {printed!r}, the pin is {pin!r}")
    present = {image: _which_all(image, _RUST_IMAGE_ABSENT) for image in (check_image, agent_image)}
    for image, names in present.items():
        violations += [f"{image} holds {name}" for name in names]
    opencode = docker("run", "--rm", "--network", "none", "--entrypoint", "opencode", agent_image,
                      "--version").stdout.strip()  # fmt: skip
    if parse_version(opencode) != profiles.opencode_version:
        violations.append(
            f"{agent_image}: opencode prints {opencode!r}, the pin is {profiles.opencode_version!r}"
        )
    for image in (check_image, agent_image):
        # FRE-1965: the two scripts of the Rust check are in the image, where the launcher runs them.
        parsed = docker(
            "run", "--rm", "--network", "none", "--entrypoint", "python3", image, "-c",
            "import ast, sys\nfor p in sys.argv[1:]:\n    ast.parse(open(p).read())\nprint('ok')",
            *RUST_CHECK_SCRIPTS, check=False,
        ).stdout.strip()  # fmt: skip
        if parsed != "ok":
            violations.append(
                f"{image}: {', '.join(RUST_CHECK_SCRIPTS)} are missing or do not parse"
            )
    in_check = [n for n in _which_all(check_image, ("git", "opencode"))]
    violations += [f"{check_image} holds {name}, only the agent image may" for name in in_check]
    for image in (check_image, agent_image):
        violations += [
            f"{image} holds {name}, a Rust image holds no Go"
            for name in _which_all(image, _RUST_IMAGE_NO_GO)
        ]
    old: dict[str, list[str]] = {}
    for image in (profiles.agent.image, profiles.check.image, profiles.fetch.image,
                  profiles.handoff.image):  # fmt: skip
        old[image] = _which_all(image, _OLD_IMAGE_ABSENT)
        violations += [f"{image} holds {name}, an image of today must not" for name in old[image]]
    return {
        "unpacked_bytes": sizes,
        "pin": pin,
        "versions": versions,
        "opencode": opencode,
        "forbidden_found": present,
        "compilers_in_old_images": old,
        "violations": violations,
    }


#: The scripts of the Go publish check in the images (``Dockerfile.toolchains``, FRE-1967).
GO_CHECK_SCRIPTS = ("/opt/fetch/fetch-go.py", "/opt/check/go-check.py")


def check_go_images(profiles: ContainerProfiles) -> dict[str, object]:
    """AC-18: the Go images hold what the amendment says, and nothing more.

    Sizes against the limits, ``go version`` at the pinned version, the OpenCode pin in the agent
    image, no Node, browser, downloader, C compiler or Rust in either, no Git and no OpenCode in the check
    image, the two scripts of the Go check present and parsing, and the Go environment of the check image
    free of a toolchain download.
    """
    violations: list[str] = []
    check_image = profiles.go_check.image
    agent_image = profiles.go_agent.image
    sizes = {
        "go_check": unpacked_image_bytes(check_image),
        "go_agent": unpacked_image_bytes(agent_image),
    }
    violations += image_size_violations(sizes, GO_IMAGE_SIZE_LIMITS_BYTES)
    pin = pinned_go_version(_DOCKERFILE_TOOLCHAINS.read_text(encoding="utf-8"))
    if pin is None:
        violations.append("Dockerfile.toolchains does not pin exactly one GO_VERSION")
    versions: dict[str, str] = {}
    for image in (check_image, agent_image):
        printed = docker("run", "--rm", "--network", "none", "--entrypoint", "go", image, "version",
                         check=False).stdout.strip()  # fmt: skip
        versions[image] = printed
        if pin is None or f"go{pin} " not in f"{printed} ":
            violations.append(f"{image}: go version prints {printed!r}, the pin is {pin!r}")
    present = {image: _which_all(image, _GO_IMAGE_ABSENT) for image in (check_image, agent_image)}
    for image, names in present.items():
        violations += [f"{image} holds {name}" for name in names]
    opencode = docker("run", "--rm", "--network", "none", "--entrypoint", "opencode", agent_image,
                      "--version").stdout.strip()  # fmt: skip
    if parse_version(opencode) != profiles.opencode_version:
        violations.append(
            f"{agent_image}: opencode prints {opencode!r}, the pin is {profiles.opencode_version!r}"
        )
    for image in (check_image, agent_image):
        parsed = docker(
            "run", "--rm", "--network", "none", "--entrypoint", "python3", image, "-c",
            "import ast, sys\nfor p in sys.argv[1:]:\n    ast.parse(open(p).read())\nprint('ok')",
            *GO_CHECK_SCRIPTS, check=False,
        ).stdout.strip()  # fmt: skip
        if parsed != "ok":
            violations.append(f"{image}: {', '.join(GO_CHECK_SCRIPTS)} are missing or do not parse")
    in_check = _which_all(check_image, ("git", "opencode"))
    violations += [f"{check_image} holds {name}, only the agent image may" for name in in_check]
    return {
        "unpacked_bytes": sizes,
        "pin": pin,
        "versions": versions,
        "opencode": opencode,
        "forbidden_found": present,
        "violations": violations,
    }


def _cgroup_readings(
    session: Session, profile: ContainerProfile, *, network_name: str, volumes: Mapping[str, str]
) -> tuple[dict[str, str], RunResult]:
    result = run_container(
        session, profile, kind=f"{profile.name}-cgroup", command=["sh", "-c", _CGROUP_SCRIPT],
        network_name=network_name, volumes=volumes,
    )  # fmt: skip
    readings = {
        name: value
        for name, _, value in (line.partition("=") for line in result.stdout.splitlines())
        if name
    }
    return readings, result


def check_rust_limits(
    session: Session, profiles: ContainerProfiles, *, dev_network: str, fetch_network: str
) -> dict[str, object]:
    """AC-22, AC-18: a live container of each Rust profile shows the limits of the spec.

    The cgroup files give the memory, CPU quota, CPU weight and process limit, and ``/proc`` gives
    the OOM score. ``docker inspect`` gives the flags and the mounts.
    """
    return _check_limits(
        session,
        profiles,
        {"rust_agent": dev_network, "rust_check": "none", "rust_fetch": fetch_network},
    )


def check_go_limits(
    session: Session, profiles: ContainerProfiles, *, dev_network: str, fetch_network: str
) -> dict[str, object]:
    """AC-22, AC-18: a live container of each Go profile shows the limits of the spec (FRE-1967)."""
    return _check_limits(
        session,
        profiles,
        {"go_agent": dev_network, "go_check": "none", "go_fetch": fetch_network},
    )


def _check_limits(
    session: Session, profiles: ContainerProfiles, networks: Mapping[str, str]
) -> dict[str, object]:
    violations: list[str] = []
    seen: dict[str, object] = {}
    for name, network in networks.items():
        profile: ContainerProfile = getattr(profiles, name)
        volumes = _volumes_for(session, profile)
        readings, result = _cgroup_readings(session, profile, network_name=network, volumes=volumes)
        seen[name] = readings
        violations += [f"{name}: {v}" for v in cgroup_violations(profile, readings)]
        violations += [
            f"{name}: {v}"
            for v in inspect_violations(
                profile, result.inspect, network_name=network, volumes=volumes
            )
        ]
    return {"readings": seen, "violations": violations}


def check_opencode(
    session: Session, profiles: ContainerProfiles, *, dev_network: str
) -> dict[str, object]:
    """``opencode --version`` in the hardened agent container must print the pin."""
    result = run_container(
        session, profiles.agent, kind="opencode", command=["opencode", "--version"],
        network_name=dev_network, volumes=_volumes_for(session, profiles.agent),
    )  # fmt: skip
    printed = parse_version(result.stdout)
    pin = profiles.opencode_version
    return {
        "printed": result.stdout.strip(),
        "pin": pin,
        "violations": [] if printed == pin else [f"opencode prints {printed!r}, pin is {pin!r}"],
    }


def check_csp(session: Session, profiles: ContainerProfiles) -> dict[str, object]:
    """The CSP test server of the check image sends the expected policy for its own origin."""
    result = run_container(
        session, profiles.check, kind="csp", command=["python3", _PROBE, "csp"],
        network_name="none", volumes=_volumes_for(session, profiles.check),
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    # The image holds the manifest of the placeholder origins (see the README), so compare with those.
    settings.artifacts_public_base_url = None
    settings.pwa_public_origin = "https://agent.example.com"
    found = csp_header_violations(
        str(report.get("header", "")),
        origin=str(report.get("origin", "")),
        expected=expected_csp_directives(),
        artifacts_origin="https://artifacts.example.com",
    )
    if not report.get("origin"):
        found.append("the CSP server printed no origin")
    return {"origin": report.get("origin"), "header": report.get("header"), "violations": found}


def check_browser(session: Session, profiles: ContainerProfiles) -> dict[str, object]:
    """Chromium runs under the hardened flags, and sees a CSP violation when there is one."""
    result = run_container(
        session, profiles.check, kind="browser", command=["python3", _PROBE, "browser"],
        network_name="none", volumes=_volumes_for(session, profiles.check),
    )  # fmt: skip
    report = _last_json_line(result.stdout)
    pages = {str(p.get("page")): p for p in _entries(report, "pages")}
    found: list[str] = []
    good, bad = pages.get("good.html", {}), pages.get("bad.html", {})
    raw_errors = good.get("errors")
    good_errors = [
        e
        for e in (raw_errors if isinstance(raw_errors, list) else [raw_errors])
        if e is not None and _KNOWN_BENIGN_CONSOLE_ERROR not in str(e)
    ]
    if good.get("text") != "clicked" or good_errors or not good:
        found.append(f"good page: {good or result.stderr[-300:]}")
    bad_errors = bad.get("errors")
    csp_errors = [
        e
        for e in (bad_errors if isinstance(bad_errors, list) else [])
        if "Content Security Policy" in str(e)
    ]
    if bad.get("text") != "clicked" or not csp_errors:
        found.append("seeded negative: the page that violates the CSP produced no console error")
    return {"pages": report.get("pages"), "violations": found}


_HOSTILE_SETUP = (
    "cd /workspace && git init -q -b job/test . && git config user.email a@b.c && git config user.name a "
    "&& echo hi > f && git add f && git commit -qm c "
    "&& git config core.fsmonitor 'touch /out/PWNED #'"
)


_WRAPPER_SCRIPT = _REPO / "docker" / "dev-agent" / "handoff-bundle.sh"
_WRAPPER_FLAG = re.compile(r"^\s*-c\s+(\S+?)\s*\\?$", re.MULTILINE)


def wrapper_git_flags(script_text: str) -> list[str]:
    """Return the ``-c key=value`` overrides of ``handoff-bundle.sh``, as plain ``key=value``."""
    return [m.group(1).replace("'", "") for m in _WRAPPER_FLAG.finditer(script_text)]


def _marker_listing(image: str, volume: str) -> str:
    return docker(
        "run", "--rm", "-v", f"{volume}:/out:ro", "--entrypoint", "ls", image, "/out"
    ).stdout


def check_handoff(session: Session, profiles: ContainerProfiles) -> dict[str, object]:
    """The wrapper bundles a branch of a workspace that has hostile local config.

    ``git bundle create`` does not read the index, so ``core.fsmonitor`` does not fire on it,
    with or without the wrapper. A check on the bundle command alone could not fail. So the
    check has three parts:

    * control: plain ``git status`` in the hostile repo runs the config command (the marker appears);
    * the wrapper's own ``-c`` overrides, applied to that same ``git status``, stop it;
    * the wrapper in the hardened handoff container writes a valid bundle and no marker.
    """
    image = profiles.handoff.image
    workspace = _volume(session, "handoff-ws")
    control_out = _volume(session, "handoff-out-control")
    flags_out = _volume(session, "handoff-out-flags")
    out = _volume(session, "handoff-out")
    docker("run", "--rm", "-v", f"{workspace}:/workspace", "-v", f"{control_out}:/out", "--entrypoint", "sh",
           image, "-c", _HOSTILE_SETUP)  # fmt: skip

    def git_status(out_volume: str, extra: Sequence[str]) -> None:
        docker("run", "--rm", "--network", "none", "-v", f"{workspace}:/workspace:ro", "-v", f"{out_volume}:/out",
               "--entrypoint", "git", image, "-C", "/workspace", *extra, "status", check=False)  # fmt: skip

    git_status(control_out, ["-c", "safe.directory=*"])
    flags = wrapper_git_flags(_WRAPPER_SCRIPT.read_text(encoding="utf-8"))
    flag_args = [arg for flag in flags for arg in ("-c", flag)]
    git_status(flags_out, flag_args)
    control_marker = _marker_listing(image, control_out)
    flags_marker = _marker_listing(image, flags_out)
    result = run_container(
        session, profiles.handoff, kind="handoff", command=["job/test"], network_name="none",
        volumes={"/workspace": workspace, "/out": out},
    )  # fmt: skip
    listing = _marker_listing(image, out)
    found: list[str] = []
    if "PWNED" not in control_marker:
        found.append(
            "control: plain git status did not run the hostile config, so the check proves nothing"
        )
    if "core.fsmonitor=false" not in flags:
        found.append("the wrapper no longer sets core.fsmonitor=false")
    if "PWNED" in flags_marker:
        found.append("the wrapper's -c overrides did not stop the hostile config")
    if result.exit_code != 0:
        found.append(f"handoff exited {result.exit_code}: {result.stderr[-300:]}")
    if "job.bundle" not in listing:
        found.append("no bundle was written")
    if "PWNED" in listing:
        found.append("the hostile repo config ran inside the handoff wrapper")
    return {
        "wrapper_flags": flags,
        "control_marker_seen": "PWNED" in control_marker,
        "marker_with_wrapper_flags": "PWNED" in flags_marker,
        "output_files": listing.split(),
        "violations": found,
    }


def cleanup(session: Session) -> None:
    """Remove every container, volume and network that this run created."""
    for name in session.containers:
        docker("rm", "-f", name, check=False)
    for name in session.volumes:
        docker("volume", "rm", "-f", name, check=False)
    for name in session.networks:
        docker("network", "rm", name, check=False)


def main(argv: Sequence[str] | None = None) -> int:
    """Run every check and print the JSON report. Returns 0 only if all pass."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--compose-project", default="seshat", help="compose project of the dev-agent network"
    )
    parser.add_argument(
        "--up",
        action="store_true",
        help="start dev-agent-proxy and dev-fetch-proxy first (no dependencies)",
    )
    parser.add_argument("--down", action="store_true", help="stop what --up started")
    parser.add_argument("--include-production-ips", action="store_true",
                        help="also try the real containers on seshat_cloud-sim (a TCP connect each)")  # fmt: skip
    parser.add_argument("--output", type=Path, help="also write the JSON report to this file")
    args = parser.parse_args(argv)
    if (args.up or args.down) and args.compose_project == "seshat":
        # `down` would stop the production stack, and `up` is a deploy. Both belong to master.
        parser.error("--up and --down need a throwaway --compose-project, not the production one")

    profiles = load_profiles()
    dev_network = f"{args.compose_project}_dev-agent"
    fetch_network = f"{args.compose_project}_dev-fetch"
    session = Session()
    sections: dict[str, dict[str, object]] = {}
    try:
        if args.up:
            up = _compose(args.compose_project, "up", "-d", "--no-deps", *_PROXY_SERVICES)
            unhealthy = [
                service
                for service in _PROXY_SERVICES
                if up.returncode != 0 or not _wait_healthy(args.compose_project, service)
            ]
            if unhealthy:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": f"{', '.join(unhealthy)} did not become healthy",
                            "detail": up.stderr[-800:],
                        }
                    )
                )
                return 1
        internal = _network_internal(dev_network)
        fetch_internal = _network_internal(fetch_network)
        canary_net, canary_ip = _start_canary(session, profiles)
        sections["network"] = check_network(
            session, profiles, dev_network=dev_network, canary_ip=canary_ip,
            include_production=args.include_production_ips,
        )  # fmt: skip
        sections["control"] = check_control(
            session, profiles, canary_net=canary_net, canary_ip=canary_ip
        )
        sections["opencode"] = check_opencode(session, profiles, dev_network=dev_network)
        sections["uv"] = check_uv(
            session, profiles, dev_network=dev_network, fetch_network=fetch_network
        )
        dev_agent_canary_ip = _start_dev_agent_canary(session, profiles, dev_network)
        sections["fetch"] = check_fetch(
            session, profiles, project=args.compose_project, dev_network=dev_network,
            fetch_network=fetch_network, dev_agent_canary_ip=dev_agent_canary_ip,
        )  # fmt: skip
        sections["fetch_control"] = check_fetch_control(
            session, profiles, project=args.compose_project, dev_network=dev_network,
            dev_agent_canary_ip=dev_agent_canary_ip,
        )  # fmt: skip
        sections["rust_images"] = check_rust_images(profiles)
        sections["rust_agent_network"] = check_network(
            session, profiles, dev_network=dev_network, canary_ip=canary_ip,
            include_production=args.include_production_ips, profile=profiles.rust_agent,
        )  # fmt: skip
        sections["rust_fetch"] = check_fetch(
            session, profiles, project=args.compose_project, dev_network=dev_network,
            fetch_network=fetch_network, dev_agent_canary_ip=dev_agent_canary_ip,
            profile=profiles.rust_fetch,
        )  # fmt: skip
        sections["rust_limits"] = check_rust_limits(
            session, profiles, dev_network=dev_network, fetch_network=fetch_network
        )
        sections["go_images"] = check_go_images(profiles)
        sections["go_agent_network"] = check_network(
            session, profiles, dev_network=dev_network, canary_ip=canary_ip,
            include_production=args.include_production_ips, profile=profiles.go_agent,
        )  # fmt: skip
        sections["go_fetch"] = check_fetch(
            session, profiles, project=args.compose_project, dev_network=dev_network,
            fetch_network=fetch_network, dev_agent_canary_ip=dev_agent_canary_ip,
            profile=profiles.go_fetch,
        )  # fmt: skip
        sections["go_limits"] = check_go_limits(
            session, profiles, dev_network=dev_network, fetch_network=fetch_network
        )
        sections["csp"] = check_csp(session, profiles)
        sections["browser"] = check_browser(session, profiles)
        sections["handoff"] = check_handoff(session, profiles)
        violations: list[str] = [] if internal else [f"network {dev_network} is not internal"]
        if not fetch_internal:
            violations.append(f"network {fetch_network} is not internal")
        for name, section in sections.items():
            for key in ("violations", "probe_violations", "inspect_violations"):
                items = section.get(key)
                if isinstance(items, list):
                    violations += [f"{name}: {item}" for item in items]
        report_text = json.dumps(
            {
                "ok": not violations,
                "network_internal": internal,
                "fetch_network_internal": fetch_internal,
                "violations": violations,
                "sections": sections,
            },
            indent=2,
        )
        if args.output:
            args.output.write_text(report_text + "\n", encoding="utf-8")
        print(report_text)
        return 0 if not violations else 1
    finally:
        cleanup(session)
        if args.down:
            _compose(args.compose_project, "down")


if __name__ == "__main__":
    sys.exit(main())
