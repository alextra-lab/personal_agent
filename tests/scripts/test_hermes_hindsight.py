# ruff: noqa: D103
"""Guards for the Hindsight memory trial of Hermes (FRE-1856).

Hindsight is a second memory provider for Hermes, run in the Hermes compose project with its own
Postgres. It has its own network, its own env file and its own allowlist on the egress proxy. These checks
read the committed files and fail when a change gives Hindsight a second exit, lets the plugin install itself
at start, puts a key in the wrong file, or moves one of the keys that the pinned sources fix. Static, except
the compose renders, which need the Docker CLI but no daemon. The wire evidence is in the pull request.
"""

from __future__ import annotations

import ast
import importlib.util
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_COMPOSE = _HERMES / "docker-compose.yml"
_SQUID = _HERMES / "squid.conf"
_DOCKERFILE = _HERMES / "Dockerfile.hermes"
_INVENTORY = _ROOT / "config" / "third_party_inventory.yaml"
_FILEBEAT = _ROOT / "config" / "filebeat" / "filebeat-hermes.yml"
_HARNESS = _ROOT / "infrastructure" / "scripts" / "harness.sh"

_TAG = "seshat-hermes:1.0.3-hs1"
_PROXY_TAG = "seshat-hermes-proxy:0.4"
_CLOUD = _ROOT / "docker-compose.cloud.yml"
_CADDYFILE = _ROOT / "config" / "cloud-sim" / "Caddyfile"
_MODEL_SUBNET = "10.214.0.0/24"
_LINK_SUBNET = "10.213.0.0/24"
_CATALOG_SHA = "0aca9f80ec87237756c445ac27bf9e5affdc67fe"
_SERVER_IMAGE = "ghcr.io/vectorize-io/hindsight-api:1.3.0-slim@sha256:600ec51eefedd499e357cb84ece860a8f656fef62a22080e854498fb3971bb7e"
_DB_IMAGE = "pgvector/pgvector:0.8.2-pg17@sha256:494dff7e67e7bc2c826b94c331364978d145ebb86fd338154138b084223b7f67"
_EMBED_HOST = "oai.endpoints.kepler.ai.cloud.ovh.net"
_RERANK_HOST = "api.voyageai.com"
_EGRESS_SUBNET = "10.211.0.0/24"
_PLUGIN_FILES = (
    "__init__.py",
    "config_schema.py",
    "embedded.py",
    "plugin.yaml",
    "settings.py",
    "setup.py",
    "templates.py",
)


def _render(env_file: Path) -> dict[str, object]:
    env = {**os.environ, "HERMES_ENV_FILE": str(env_file), "HINDSIGHT_ENV_FILE": str(env_file)}
    result = subprocess.run(
        ["docker", "compose", "-f", "docker/hermes/docker-compose.yml", "config"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"render failed:\n{result.stderr}"
    doc = yaml.safe_load(result.stdout)
    assert isinstance(doc, dict)
    return doc


@pytest.fixture(scope="module")
def rendered(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    env_file = tmp_path_factory.mktemp("hindsight") / "env"
    env_file.write_text("PLACEHOLDER_NAME='x'\n", encoding="utf-8")
    return _render(env_file)


@pytest.fixture(scope="module")
def compose() -> dict[str, object]:
    """The compose file as written (anchors resolved, variables not)."""
    doc = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _dict(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def _list(value: object) -> list[object]:
    assert isinstance(value, list)
    return value


def _svc(doc: dict[str, object], name: str) -> dict[str, object]:
    return _dict(_dict(doc["services"])[name])


def _nets(doc: dict[str, object], name: str) -> set[str]:
    nets = _svc(doc, name).get("networks", {})
    assert isinstance(nets, dict | list)
    return set(nets)


def _env(doc: dict[str, object], name: str) -> dict[str, str]:
    env = _svc(doc, name).get("environment", {})
    assert isinstance(env, dict)
    return {k: str(v) for k, v in env.items()}


# ---------------------------------------------------------------- AC1: the provider is pinned, the plugin is baked


def test_the_provider_is_hindsight_in_the_config_and_pinned_in_the_overlay() -> None:
    config = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    assert config["memory"]["provider"] == "hindsight"
    managed = yaml.safe_load((_HERMES / "managed-config.yaml").read_text(encoding="utf-8"))
    assert managed["memory"]["provider"] == "hindsight"
    check = (_HERMES / "check-overlay.py").read_text(encoding="utf-8")
    assert '"memory.provider"' in check.split("PINNED_KEYS = (", 1)[1].split(")", 1)[0]
    assert "memory.provider" in check.split("def problems", 1)[1]


def test_the_seed_config_points_at_the_local_service_and_trusts_no_project_dir() -> None:
    seed = json.loads((_HERMES / "hindsight" / "config.json").read_text(encoding="utf-8"))
    assert seed["mode"] == "local_external"
    assert seed["api_url"] == "http://hindsight:8888"
    assert seed["trusted_project_dirs"] == []
    assert "api_key" not in seed


def test_the_seed_config_turns_off_the_recall_status_line() -> None:
    """FRE-1859: the owner turned off "Hindsight — recalled N memories" (default on in the plugin).

    The setting covers every platform (the plugin has no per-platform switch), so the Webapp loses
    the line too. ``retain_indicator`` stays at the plugin default.
    """
    seed = json.loads((_HERMES / "hindsight" / "config.json").read_text(encoding="utf-8"))
    assert seed["recall_indicator"] is False
    assert "retain_indicator" not in seed


def test_the_plugin_is_baked_into_the_image_at_the_pinned_sha_with_a_checksum_each() -> None:
    text = _DOCKERFILE.read_text(encoding="utf-8")
    assert _CATALOG_SHA in text
    for name in _PLUGIN_FILES:
        pattern = (
            rf"^ADD --checksum=sha256:[0-9a-f]{{64}} \$\{{HINDSIGHT_RAW\}}/{re.escape(name)} "
            rf"/opt/hermes/plugins/memory/hindsight/{re.escape(name)}$"
        )
        assert re.search(pattern, text, re.M), name
    assert len(re.findall(r"^ADD --checksum=", text, re.M)) == len(_PLUGIN_FILES)


def test_the_plugin_dependencies_are_installed_with_hashes_and_no_other_package() -> None:
    reqs = (_HERMES / "requirements-hindsight.txt").read_text(encoding="utf-8")
    pins = re.findall(r"^([A-Za-z0-9_-]+)==([0-9.]+) \\$", reqs, re.M)
    assert dict(pins) == {"hindsight-client": "1.3.0", "aiohttp-retry": "2.9.1"}
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", reqs)) >= 2
    text = _DOCKERFILE.read_text(encoding="utf-8")
    assert "--require-hashes" in text and "--no-deps" in text
    assert "hindsight-embed" not in "".join(
        ln for ln in reqs.splitlines() if not ln.lstrip().startswith("#")
    )


def test_the_three_hermes_services_run_the_new_tag_and_the_build_names_it() -> None:
    doc = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    for name in ("hermes-config", "hermes-overlay-check", "hermes"):
        assert _svc(doc, name)["image"] == _TAG, name
    assert _TAG in _DOCKERFILE.read_text(encoding="utf-8")


def test_no_lazy_install_is_switched_on() -> None:
    config = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    assert config["security"]["allow_lazy_installs"] is False


# ---------------------------------------------------------------- the services and their networks


def test_the_project_renders_with_the_two_new_services(rendered: dict[str, object]) -> None:
    services = rendered["services"]
    assert isinstance(services, dict)
    assert {"hindsight", "hindsight-db"} <= set(services)


def test_hindsight_joins_its_own_four_networks_and_neither_hermes_net_nor_hermes_private(
    compose: dict[str, object],
) -> None:
    """Code review of FRE-1856: on hermes-net the server could reach the Hermes Webapp (hermes:9120)."""
    assert _nets(compose, "hindsight") == {
        "hindsight-link",
        "hindsight-model",
        "hindsight-egress",
        "hindsight-db",
    }
    assert "hermes-net" not in _nets(compose, "hindsight")
    assert "hermes-private" not in _nets(compose, "hindsight")
    for network, members in {
        "hindsight-link": {"hermes", "hindsight"},
        "hindsight-model": {"hindsight"},
        "hindsight-db": {"hindsight", "hindsight-db"},
    }.items():
        joined = {n for n in _dict(compose["services"]) if network in _nets(compose, n)}
        assert joined == members, network
    assert _nets(compose, "hindsight-db") == {"hindsight-db"}
    assert _nets(compose, "hermes-proxy") == {
        "hermes-private",
        "hermes-proxy-egress",
        "hindsight-egress",
    }
    members = {
        n
        for n in ("hermes", "hermes-signal", "hermes-config")
        if "hindsight-egress" in _nets(compose, n)
    }
    assert members == set()


def test_the_two_new_networks_are_internal_pinned_and_without_ipv6(
    compose: dict[str, object],
) -> None:
    networks = compose["networks"]
    assert isinstance(networks, dict)
    for name in ("hindsight-egress", "hindsight-db", "hindsight-link"):
        assert networks[name]["internal"] is True, name
        assert networks[name]["enable_ipv6"] is False, name
        assert networks[name]["ipam"]["config"][0]["subnet"], name
    assert networks["hindsight-egress"]["ipam"]["config"][0]["subnet"] == _EGRESS_SUBNET
    assert networks["hindsight-link"]["ipam"]["config"][0]["subnet"] == _LINK_SUBNET
    # The model network is defined by docker-compose.cloud.yml (Caddy joins it): external here.
    assert networks["hindsight-model"]["external"] is True
    assert (
        networks["hindsight-model"]["name"] == "${HINDSIGHT_MODEL_NET_NAME:-seshat_hindsight_model}"
    )


def test_the_new_subnets_overlap_no_other_subnet_of_the_two_files(
    compose: dict[str, object],
) -> None:
    cloud = yaml.safe_load((_ROOT / "docker-compose.cloud.yml").read_text(encoding="utf-8"))
    others = [
        ipaddress.ip_network(cfg["subnet"])
        for net in cloud["networks"].values()
        for cfg in (net or {}).get("ipam", {}).get("config", [])
    ]
    assert others, "the cloud file must name its subnets"
    own = compose["networks"]
    assert isinstance(own, dict)
    ours = [
        ipaddress.ip_network(cfg["subnet"])
        for name in ("hindsight-egress", "hindsight-db", "hindsight-link")
        for cfg in own[name]["ipam"]["config"]
    ]
    assert len(ours) == 3
    for i, first in enumerate(ours):
        for second in ours[i + 1 :]:
            assert not first.overlaps(second), (first, second)
    for net in ours:
        for other in others:
            assert not net.overlaps(other), (net, other)


def test_both_services_have_a_memory_limit_and_the_hardening_of_the_other_services(
    rendered: dict[str, object],
) -> None:
    for name in ("hindsight", "hindsight-db"):
        svc = _svc(rendered, name)
        assert int(str(svc["mem_limit"])) <= 1024 * 1024 * 1024, name
        assert int(str(svc["pids_limit"])) > 0, name
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in _list(svc["security_opt"]), name
        assert "ports" not in svc and not svc.get("privileged"), name
    total = sum(int(str(_svc(rendered, n)["mem_limit"])) for n in ("hindsight", "hindsight-db"))
    assert total < 2 * 1024**3, "AC7: the new services stay under 2 GB"


def test_the_images_are_pinned_by_digest_and_listed_in_the_inventory(
    compose: dict[str, object],
) -> None:
    assert _svc(compose, "hindsight")["image"] == _SERVER_IMAGE
    assert _svc(compose, "hindsight-db")["image"] == _DB_IMAGE
    inventory = yaml.safe_load(_INVENTORY.read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in inventory["components"]}
    assert by_id["hindsight-api"]["reference"] == _SERVER_IMAGE
    assert "docker/hermes/docker-compose.yml" in by_id["hindsight-api"]["pinned_in"]
    assert by_id["pgvector"]["reference"] == _DB_IMAGE
    assert "docker/hermes/docker-compose.yml" in by_id["pgvector"]["pinned_in"]


def test_the_database_is_reachable_on_its_own_network_only_and_trusts_nothing_else(
    compose: dict[str, object],
) -> None:
    env = _env(compose, "hindsight-db")
    assert env["POSTGRES_HOST_AUTH_METHOD"] == "trust"
    assert _svc(compose, "hindsight-db").get("env_file") is None
    networks = compose["networks"]
    assert isinstance(networks, dict)
    members = {
        n
        for n in ("hindsight", "hindsight-db", "hermes", "hermes-proxy")
        if "hindsight-db" in _nets(compose, n)
    }
    assert members == {"hindsight", "hindsight-db"}
    assert networks["hindsight-db"]["internal"] is True


# ---------------------------------------------------------------- AC3: the proxy list


def _squid() -> list[str]:
    return [
        ln.strip()
        for ln in _SQUID.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


def test_squid_gives_the_hindsight_subnet_two_hosts_and_denies_it_the_rest() -> None:
    lines = _squid()
    assert f"acl hindsight_src src {_EGRESS_SUBNET}" in lines
    assert f"acl hindsight_hosts dstdomain -n {_EMBED_HOST} {_RERANK_HOST}" in lines
    rules = [ln for ln in lines if ln.startswith("http_access")]
    assert rules == [
        "http_access deny !CONNECT",
        "http_access deny numeric_authority",
        "http_access deny !tls_port",
        "http_access allow hindsight_src hindsight_hosts",
        "http_access deny hindsight_src",
        "http_access allow hermes_hosts",
        "http_access deny all",
    ]


def test_hindsight_adds_no_host_to_the_hermes_list() -> None:
    """FRE-1856 added none. FRE-1845 added the model vendors, for Hermes only (FRE-2049 took the OVH host out).

    The hosts of Hindsight stay in `hindsight_hosts`, and `deny hindsight_src` keeps the Hermes hosts from its subnet.
    """
    acl = [ln for ln in _squid() if ln.startswith("acl hermes_hosts ")]
    assert acl == [
        "acl hermes_hosts dstdomain -n api.exa.ai api.search.brave.com mcp.context7.com "
        "api.anthropic.com api.openai.com api.scaleway.ai"
    ]
    assert f"acl hindsight_hosts dstdomain -n {_EMBED_HOST} {_RERANK_HOST}" in _squid()


def test_the_egress_subnet_in_squid_is_the_one_of_the_network(compose: dict[str, object]) -> None:
    networks = compose["networks"]
    assert isinstance(networks, dict)
    assert networks["hindsight-egress"]["ipam"]["config"][0]["subnet"] == _EGRESS_SUBNET


# ---------------------------------------------------------------- proxy variables


def test_hermes_dials_hindsight_directly_and_hindsight_goes_through_the_proxy_except_for_the_model_and_its_db(
    compose: dict[str, object],
) -> None:
    hermes = _env(compose, "hermes")
    for key in ("NO_PROXY", "no_proxy"):
        assert "hindsight" in hermes[key].split(","), key
    env = _env(compose, "hindsight")
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        assert env[key] == "http://hermes-proxy:3128", key
    for key in ("NO_PROXY", "no_proxy"):
        assert {"caddy", "hindsight-db", "localhost", "127.0.0.1"} <= set(env[key].split(",")), key
    # litellm fetches a model price map from a code host at import unless this is set (measured, FRE-1856).
    assert env["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"


# ---------------------------------------------------------------- AC4 and AC6: the keys of the pinned server


def test_the_vector_width_is_1024_and_the_embedder_and_reranker_are_the_ones_of_the_ticket(
    compose: dict[str, object],
) -> None:
    env = _env(compose, "hindsight")
    assert env["HINDSIGHT_API_EMBEDDINGS_PROVIDER"] == "openai"
    assert env["HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL"] == f"https://{_EMBED_HOST}/v1"
    assert env["HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL"] == "Qwen3-Embedding-8B"
    assert env["HINDSIGHT_API_EMBEDDINGS_OPENAI_DIMENSIONS"] == "1024"
    assert env["HINDSIGHT_API_EMBEDDINGS_QUERY_PREFIX"].startswith("Instruct: ")
    # The Cohere-compatible reranker reads `results`; Voyage answers with `data` and every score would be 0
    # (measured on 1.3.0). The litellm SDK provider reads the Voyage shape.
    assert env["HINDSIGHT_API_RERANKER_PROVIDER"] == "litellm-sdk"
    assert env["HINDSIGHT_API_RERANKER_LITELLM_SDK_MODEL"] == "voyage/rerank-3"
    assert env["HINDSIGHT_API_RERANKER_LITELLM_SDK_API_BASE"] == f"https://{_RERANK_HOST}/v1"


def test_every_model_call_of_the_server_is_capped_at_16384_and_runs_one_at_a_time(
    compose: dict[str, object],
) -> None:
    env = _env(compose, "hindsight")
    for key in (
        "HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS",
        "HINDSIGHT_API_CONSOLIDATION_MAX_COMPLETION_TOKENS",
        "HINDSIGHT_API_REFLECT_MAX_COMPLETION_TOKENS",
    ):
        assert env[key] == "16384", key
    assert env["HINDSIGHT_API_LLM_MAX_CONCURRENT"] == "1"
    assert env["HINDSIGHT_API_LLM_BASE_URL"] == "http://caddy:8600/v1"
    assert env["HINDSIGHT_API_LLM_MODEL"] == "unsloth/qwen4-35b-a3b"
    body = json.loads(env["HINDSIGHT_API_LLM_EXTRA_BODY"])
    assert body["chat_template_kwargs"] == {"preserve_thinking": False, "enable_thinking": False}
    assert "max_tokens" not in body, (
        "the server sets the cap itself; a second one in extra_body would conflict"
    )
    assert int(env["HINDSIGHT_API_LLM_TIMEOUT"]) < 300, "Caddy waits 300 s for the first header"


def test_the_query_prefix_holds_a_real_newline_and_the_plugin_url_names_the_catalog_organization(
    rendered: dict[str, object],
) -> None:
    """A literal backslash-n would degrade recall with no error. Compose must hand the server a newline."""
    prefix = _env(rendered, "hindsight")["HINDSIGHT_API_EMBEDDINGS_QUERY_PREFIX"]
    assert prefix == "Instruct: Given a query, retrieve relevant entities and passages\nQuery: "
    assert "\\n" not in prefix
    # The Hermes catalog, the error text of a failed fetch and the inventory all name vectorize-io.
    assert (
        "raw.githubusercontent.com/vectorize-io/hindsight/" + _CATALOG_SHA
        in _DOCKERFILE.read_text(encoding="utf-8")
    )


def test_the_server_has_a_stable_worker_id_and_no_control_plane(compose: dict[str, object]) -> None:
    env = _env(compose, "hindsight")
    assert env["HINDSIGHT_API_WORKER_ID"] == "hindsight"
    assert env["HINDSIGHT_ENABLE_CP"] == "false"


def test_every_key_in_the_compose_file_cites_its_source_line() -> None:
    text = _COMPOSE.read_text(encoding="utf-8")
    for needle in ("config.py:617", "cross_encoder.py", "config.py:953", "embeddings.py:1165"):
        assert needle in text, needle


# ---------------------------------------------------------------- AC2, AC8: no secret in the wrong file, the logs


def test_the_keys_come_from_a_new_env_file_that_only_hindsight_reads(
    compose: dict[str, object],
) -> None:
    services = compose["services"]
    assert isinstance(services, dict)
    readers = {n for n, svc in services.items() if svc.get("env_file")}
    assert readers == {"hermes", "hindsight"}
    assert _svc(compose, "hindsight")["env_file"] == [
        "${HINDSIGHT_ENV_FILE:-/opt/seshat/.env.hindsight}"
    ]
    assert _svc(compose, "hermes")["env_file"] == ["${HERMES_ENV_FILE:-/opt/seshat/.env.hermes}"]
    code = [
        ln
        for ln in _COMPOSE.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    ]
    assert not [ln for ln in code if ":?" in ln], "no required variable"


def test_the_placeholder_file_names_the_two_keys_and_holds_no_value() -> None:
    lines = [
        ln
        for ln in (_HERMES / "hindsight" / "env.example").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert sorted(ln.split("=", 1)[0] for ln in lines) == [
        "HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY",
        "HINDSIGHT_API_RERANKER_LITELLM_SDK_API_KEY",
    ]
    assert all(ln.split("=", 1)[1] == "" for ln in lines)


def test_no_key_for_the_vendor_cloud_is_named_anywhere_and_the_env_file_is_ignored() -> None:
    for path in (
        _COMPOSE,
        *(p for p in (_HERMES / "hindsight").iterdir() if p.is_file()),
        _HERMES / "config.yaml",
    ):
        text = path.read_text(encoding="utf-8")
        assert "HINDSIGHT_API_KEY" not in re.sub(r"HINDSIGHT_API_[A-Z_]*_API_KEY", "", text), path
        assert "vectorize.io" not in re.sub(
            r"ghcr\.io/vectorize-io|vectorize-io/hindsight|\.vectorize\.io\b", "", text
        ), path
    result = subprocess.run(
        ["git", "check-ignore", "-q", ".env.hindsight"], cwd=_ROOT, check=False, capture_output=True
    )
    assert result.returncode == 0


def test_hermes_config_seeds_the_plugin_config_and_the_log_folder(
    compose: dict[str, object],
) -> None:
    command = " ".join(str(c) for c in _list(_svc(compose, "hermes-config")["command"]))
    assert "/seed/hindsight/config.json" in command
    assert "/opt/data/hindsight/config.json" in command
    assert "/opt/data/logs/hindsight" in command
    volumes = " ".join(str(v) for v in _list(_svc(compose, "hermes-config")["volumes"]))
    assert "./hindsight/config.json:/seed/hindsight/config.json:ro" in volumes


def test_hindsight_writes_its_log_into_one_subfolder_that_the_shipper_already_reaches(
    compose: dict[str, object],
) -> None:
    volumes = _svc(compose, "hindsight")["volumes"]
    assert isinstance(volumes, list)
    logs = [v for v in volumes if isinstance(v, dict) and v.get("target") == "/var/log/hindsight"]
    assert len(logs) == 1
    assert logs[0]["source"] == "hermes_data"
    assert logs[0]["volume"]["subpath"] == "logs/hindsight"
    assert not logs[0].get("read_only")
    assert not [v for v in volumes if isinstance(v, str) and v.startswith("hermes_data")]
    filebeat = yaml.safe_load(_FILEBEAT.read_text(encoding="utf-8"))
    paths = [p for i in filebeat["filebeat.inputs"] for p in i["paths"]]
    assert "/var/log/hermes/logs-hindsight-placeholder" not in paths
    assert "/var/log/hermes/hindsight/hindsight.log" in paths
    assert "/var/log/hermes/hindsight/hindsight.log.[0-9]" in paths


def _rotator(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load log-rotate.py. The flag and the module entry are undone at the end of the test."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location(
        "hindsight_log_rotate", _HERMES / "hindsight" / "log-rotate.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "hindsight_log_rotate", module)
    spec.loader.exec_module(module)
    return module


def test_the_log_rotator_rewrites_a_server_line_into_the_hermes_log_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _rotator(monkeypatch)
    line = "2026-12-15 07:08:41,271 - INFO - hindsight_api.config - LLM: provider=openai"
    assert (
        mod.convert(line)
        == "2026-12-15 07:08:41,271 INFO hindsight_api.config: LLM: provider=openai"
    )


_NOW = "2026-12-15 07:00:00,000"


def test_the_log_rotator_strips_colour_codes_and_drops_banner_art_but_keeps_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _rotator(monkeypatch)
    feed = [
        "\x1b[38;2;9;127;184m▄▄▄ ▀▀▀\x1b[0m",
        "2026-12-15 07:08:41,271 - ERROR - hindsight_api.x - boom",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
        "ValueError: bad",
    ]
    out = list(mod.convert_stream(feed, lambda: _NOW))
    assert out == [
        "2026-12-15 07:08:41,271 ERROR hindsight_api.x: boom",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
        "ValueError: bad",
    ]


def test_a_start_up_failure_before_the_first_server_line_leaves_a_dated_line_in_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code review of FRE-1856: the old filter dropped every line before the first dated one."""
    mod = _rotator(monkeypatch)
    feed = [
        "\x1b[1mStarting Hindsight\x1b[0m",
        "ERROR: database check failed: connection refused",
        "Traceback (most recent call last):",
        '  File "boot.py", line 3, in main',
        "RuntimeError: no database",
    ]
    out = list(mod.convert_stream(feed, lambda: _NOW))
    assert out == [
        f"{_NOW} INFO hindsight_api.startup: Starting Hindsight",
        f"{_NOW} ERROR hindsight_api.startup: database check failed: connection refused",
        "Traceback (most recent call last):",
        '  File "boot.py", line 3, in main',
        "RuntimeError: no database",
    ]
    # Every line that starts an event has a date and a level, so the shipper keeps it.
    starts = [ln for ln in out if not ln.startswith((" ", "Traceback", "RuntimeError"))]
    assert all(
        re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ \S+: ", ln) for ln in starts
    )


def test_a_traceback_with_no_line_before_it_gets_one_error_line_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _rotator(monkeypatch)
    out = list(
        mod.convert_stream(
            ["Traceback (most recent call last):", "  x", "KeyError: 'a'"], lambda: _NOW
        )
    )
    assert out[0].startswith(f"{_NOW} ERROR hindsight_api.startup: ")
    assert out[1:] == ["Traceback (most recent call last):", "  x", "KeyError: 'a'"]


def test_after_the_first_record_only_a_level_prefix_starts_a_new_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _rotator(monkeypatch)
    feed = [
        "2026-12-15 07:08:41,271 - INFO - hindsight_api.config - up",
        "INFO:     127.0.0.1:5 - GET /health 200",
        "WARNING:  slow",
    ]
    out = list(mod.convert_stream(feed, lambda: _NOW))
    assert out == [
        "2026-12-15 07:08:41,271 INFO hindsight_api.config: up",
        f"{_NOW} INFO hindsight_api.stdout: 127.0.0.1:5 - GET /health 200",
        f"{_NOW} WARNING hindsight_api.stdout: slow",
    ]


_EXCEPTION_GROUP = [
    "  + Exception Group Traceback (most recent call last):",
    '  |   File "x.py", line 9, in run',
    "  | ExceptionGroup: task failed (2 sub-exceptions)",
    "  +-+---------------- 1 ----------------",
    "    | ValueError: first",
    "    +---------------- 2 ----------------",
    "    | KeyError: 'second'",
    "    +------------------------------------",
]


def test_every_undated_line_after_a_record_stays_a_raw_continuation_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code review of FRE-1856: the shipper joins a line with no date to the record before it."""
    mod = _rotator(monkeypatch)
    head = "2026-12-15 07:08:41,271 - ERROR - hindsight_api.engine - retain failed"
    tail = [
        "second line of the message",
        "  indented line",
        "",
        "+ plus line",
        "| bar line",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
        "ValueError: later line of the exception message",
        "still the message: it has a colon but no level",
        *_EXCEPTION_GROUP,
    ]
    out = list(mod.convert_stream([head, *tail], lambda: _NOW))
    assert out == ["2026-12-15 07:08:41,271 ERROR hindsight_api.engine: retain failed", *tail]


def test_a_logger_outside_hindsight_api_gets_the_ext_prefix_and_the_own_ones_keep_their_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code review of FRE-1856: a `hindsight_api.*` filter must find every Hindsight line."""
    mod = _rotator(monkeypatch)
    stamp = "2026-12-15 07:08:41,271"
    feed = [
        f"{stamp} - INFO - httpx - HTTP Request: POST https://example.invalid/v1 200",
        f"{stamp} - ERROR - uvicorn.error - Exception in ASGI application",
        f"{stamp} - INFO - alembic.runtime.migration - Running upgrade",
        f"{stamp} - INFO - hindsight_api.config - own",
        f"{stamp} - INFO - hindsight_api - bare package",
        f"{stamp} - INFO - hindsight_apiary - a name that only starts like it",
    ]
    out = list(mod.convert_stream(feed, lambda: _NOW))
    loggers = [ln.split(" ")[3].rstrip(":") for ln in out]
    assert loggers == [
        "hindsight_api.ext.httpx",
        "hindsight_api.ext.uvicorn.error",
        "hindsight_api.ext.alembic.runtime.migration",
        "hindsight_api.config",
        "hindsight_api",
        "hindsight_api.ext.hindsight_apiary",
    ]


def _egress_check(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location(
        "hindsight_egress_check", _HERMES / "hindsight" / "egress-check.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "hindsight_egress_check", module)
    spec.loader.exec_module(module)
    return module


def test_the_egress_check_prints_fail_for_a_line_that_cannot_connect_and_goes_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Code review of FRE-1856: one dropped connection must not end the run with a traceback."""
    mod = _egress_check(monkeypatch)
    calls: list[str] = []

    def refuse(address: tuple[str, int], timeout: float) -> socket.socket:
        calls.append(address[0])
        raise ConnectionRefusedError

    monkeypatch.setattr(mod.socket, "create_connection", refuse)
    monkeypatch.setattr(mod.socket, "gethostbyname", lambda _name: "192.0.2.1")
    code = mod.main(["egress-check.py", "hindsight", "no-such-proxy"])
    out = capsys.readouterr().out
    wanted = len(mod.expectations("hindsight"))
    assert code == 1
    assert len(calls) == wanted, "every target was tried"
    assert out.count("FAIL CONNECT") == wanted
    assert "error:ConnectionRefusedError" in out


def test_the_network_check_expects_what_the_design_promises_and_fails_on_a_wrong_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location(
        "hindsight_network_check", _HERMES / "hindsight" / "network-check.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "hindsight_network_check", mod)
    spec.loader.exec_module(mod)
    # The model network: every Caddy listener but :8600 refuses; the Webapp of Hermes is not reachable.
    assert {(h, p) for h, p, _path, e in mod.MODEL if e == "403"} >= {
        ("caddy", 80),
        ("caddy", 8601),
        ("caddy", 9200),
        ("caddy", 8600),
    }
    assert ("hermes", 9120, "/", "unreachable") in mod.MODEL
    assert ("hermes", 9120, "/", "unreachable") in mod.LINK
    assert ("caddy", 8600, "/health", "unreachable") in mod.LINK
    # The truth table of the comparison, with a seeded negative for each kind.
    assert mod.matches("403", "403") and not mod.matches("403", "200")
    assert mod.matches("not403", "502") and not mod.matches("not403", "403")
    assert not mod.matches("not403", "error:TimeoutError")
    assert mod.matches("unreachable", "error:ConnectionRefusedError")
    assert not mod.matches("unreachable", "200")

    class _Down:
        def __init__(self, *_args: object, **_kw: object) -> None:
            raise ConnectionRefusedError

    monkeypatch.setattr(mod.http.client, "HTTPConnection", _Down)
    assert mod.status_of("caddy", 80, "/") == "error:ConnectionRefusedError"
    assert mod.main(["network-check.py", "model"]) == 1, "nothing answers: the 403 lines fail"
    assert mod.main(["network-check.py"]) == 2


def _run_script_rig(
    tmp_path: Path, server_body: str, run_sh: Path | None = None
) -> tuple[Path, Path]:
    """Copy run.sh with its four absolute paths moved into `tmp_path`. Return (script, log file).

    The fake server is `server_body` (bash). The rotator is the real log-rotate.py, run with this Python.
    """
    server = tmp_path / "start-all.sh"
    server.write_text("#!/usr/bin/env bash\n" + server_body, encoding="utf-8")
    server.chmod(0o755)
    log = tmp_path / "logs" / "hindsight.log"
    log.parent.mkdir()
    text = (run_sh or _HERMES / "hindsight" / "run.sh").read_text(encoding="utf-8")
    for old, new in (
        ("/app/start-all.sh", str(server)),
        ("/app/api/.venv/bin/python", sys.executable),
        ("/opt/hindsight/log-rotate.py", str(_HERMES / "hindsight" / "log-rotate.py")),
        ("/var/log/hindsight/hindsight.log", str(log)),
    ):
        assert old in text, old
        text = text.replace(old, new)
    script = tmp_path / "run.sh"
    script.write_text(text, encoding="utf-8")
    return script, log


def _start(script: Path, tmp_path: Path) -> subprocess.Popen[str]:
    env = {**os.environ, "TMPDIR": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen(
        ["bash", str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env
    )


def test_the_run_script_sends_the_server_output_through_a_fifo_to_the_rotator_with_no_exec() -> (
    None
):
    text = (_HERMES / "hindsight" / "run.sh").read_text(encoding="utf-8")
    code = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert not [ln for ln in code if ln.startswith("exec ") and "start-all" in ln]
    assert not [ln for ln in code if ">(" in ln], "no process substitution"
    assert any(ln.startswith("mkfifo ") for ln in code)
    assert any("kill -TERM" in ln and "$server" in ln for ln in code), "SIGTERM goes to the server"
    assert any(ln.startswith("trap ") and "TERM" in ln for ln in code)
    assert "stop_grace_period" in (_HERMES / "docker-compose.yml").read_text(encoding="utf-8")


def test_the_last_line_of_a_crashing_start_reaches_the_file_and_stdout_before_the_script_ends(
    tmp_path: Path,
) -> None:
    """Code review of FRE-1856: the exit of the server must not outrun the rotator."""
    body = (
        'for i in $(seq 1 3000); do echo "line $i of the start"; done\n'
        "echo 'FATAL: the database check failed' >&2\n"
        "exit 3\n"
    )
    script, log = _run_script_rig(tmp_path, body)
    proc = _start(script, tmp_path)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 3, "the status of the server"
    # Read the file at once: the script must have waited for the rotator to read to EOF.
    lines = log.read_text(encoding="utf-8").splitlines()
    assert any(ln.endswith("FATAL: the database check failed") for ln in lines)
    assert sum("of the start" in ln for ln in lines) == 3000
    assert out.splitlines()[-1] == "FATAL: the database check failed"
    assert sum("of the start" in ln for ln in out.splitlines()) == 3000
    assert not list(tmp_path.glob("tmp*")), "the FIFO directory is removed"


def test_sigterm_reaches_the_server_which_drains_while_the_rotator_keeps_reading(
    tmp_path: Path,
) -> None:
    """start-all.sh traps SIGTERM and drains for up to 60 s; its last lines must reach the file."""
    body = (
        "trap 'echo draining; sleep 1; echo stopped cleanly; exit 0' TERM\n"
        "echo ready\n"
        "while true; do sleep 0.1; done\n"
    )
    script, log = _run_script_rig(tmp_path, body)
    proc = _start(script, tmp_path)
    for _ in range(100):
        if log.exists() and "ready" in log.read_text(encoding="utf-8"):
            break
        time.sleep(0.1)
    else:
        proc.kill()
        raise AssertionError("the server did not start")
    began = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode == 0
    assert time.monotonic() - began >= 1.0, "the script waited for the drain"
    text = log.read_text(encoding="utf-8")
    assert "draining" in text and text.rstrip().endswith("stopped cleanly")
    assert out.splitlines()[-2:] == ["draining", "stopped cleanly"]


def test_a_child_that_keeps_the_pipe_open_does_not_hold_the_container_for_ever(
    tmp_path: Path,
) -> None:
    body = "(sleep 60) &\necho 'server done'\nexit 0\n"
    script, log = _run_script_rig(tmp_path, body)
    began = time.monotonic()
    proc = _start(script, tmp_path)
    try:
        proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    assert proc.returncode == 0
    assert time.monotonic() - began < 25, "the wait for the rotator is bounded"
    assert "server done" in log.read_text(encoding="utf-8")


_SCRIPTS = ("log-rotate.py", "egress-check.py", "network-check.py", "memory-cleanup.py")


@pytest.mark.parametrize("name", _SCRIPTS)
def test_every_public_function_of_the_hindsight_scripts_has_a_google_docstring(name: str) -> None:
    tree = ast.parse((_HERMES / "hindsight" / name).read_text(encoding="utf-8"))
    functions = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and (not n.name.startswith("_") or n.name == "__init__")
    ]
    assert functions
    for fn in functions:
        doc = ast.get_docstring(fn)
        assert doc, f"{name}: {fn.name} has no docstring"
        params = [a.arg for a in fn.args.args if a.arg not in ("self", "cls")]
        if params:
            assert "Args:" in doc, f"{name}: {fn.name} has no Args"
        returns = fn.returns is not None and ast.unparse(fn.returns) != "None"
        if returns and fn.name != "__init__":
            assert "Returns:" in doc or "Yields:" in doc, f"{name}: {fn.name} has no Returns"


@pytest.mark.parametrize("name", ["egress-check.py", "network-check.py"])
def test_the_check_scripts_say_why_they_use_print(name: str) -> None:
    text = (_HERMES / "hindsight" / name).read_text(encoding="utf-8")
    head = text.split("from __future__", 1)[0]
    assert "print() is used on purpose" in head and "structlog" in head


def test_each_network_of_the_cloud_file_has_its_own_comment_directly_above_it() -> None:
    lines = _CLOUD.read_text(encoding="utf-8").splitlines()

    def comment_above(key: str) -> str:
        at = lines.index(f"  {key}:")
        block: list[str] = []
        for line in reversed(lines[:at]):
            if not line.strip().startswith("#"):
                break
            block.append(line)
        return "\n".join(reversed(block))

    assert "FRE-1839" in comment_above("hermes-net")
    assert "Hindsight" not in comment_above("hermes-net")
    assert "FRE-1856" in comment_above("hindsight-model")
    assert "Hermes assistant's network" not in comment_above("hindsight-model")


# ---------------------------------------------------------------- the harness, the nudge, the first start


def test_the_harness_switch_lists_both_new_services() -> None:
    match = re.search(r"^HERMES=\(([^)]*)\)", _HARNESS.read_text(encoding="utf-8"), re.M)
    assert match
    assert {"hindsight", "hindsight-db"} <= set(match.group(1).split())


def test_the_nudge_interval_is_set_on_purpose() -> None:
    config = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    assert config["memory"]["nudge_interval"] == 10


def test_hindsight_starts_after_its_database_is_healthy_and_the_folders_exist(
    compose: dict[str, object],
) -> None:
    depends = _dict(_svc(compose, "hindsight")["depends_on"])
    assert _dict(depends["hindsight-db"])["condition"] == "service_healthy"
    assert _dict(depends["hermes-config"])["condition"] == "service_completed_successfully"
    assert "healthcheck" in _svc(compose, "hindsight")
    assert "healthcheck" in _svc(compose, "hindsight-db")


def test_hermes_waits_for_hindsight_to_be_healthy_but_starts_without_it(
    compose: dict[str, object],
) -> None:
    """Code review of FRE-1856: a turn in the first minute after a deploy must find the memory server up.

    `required: false` is on purpose: when Hindsight never turns healthy, Hermes still starts (Compose warns)
    and runs on its built-in memory. A memory trial must not take the assistant down.
    """
    depends = _dict(_svc(compose, "hermes")["depends_on"])
    assert _dict(depends["hindsight"]) == {"condition": "service_healthy", "required": False}
    # The overlay check still gates the start (FRE-1842).
    assert _dict(depends["hermes-overlay-check"])["condition"] == "service_completed_successfully"


def test_hindsight_gets_75_seconds_to_stop_because_its_start_script_drains_for_60(
    compose: dict[str, object],
) -> None:
    """start-all.sh traps SIGTERM and waits up to 60 s; Docker's default of 10 s would cut a retain."""
    assert _svc(compose, "hindsight")["stop_grace_period"] == "75s"


def test_the_proxy_has_a_new_image_tag_so_that_a_rollback_by_tag_restores_the_old_proxy(
    compose: dict[str, object],
) -> None:
    assert _svc(compose, "hermes-proxy")["image"] == _PROXY_TAG
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    assert (
        _PROXY_TAG in readme
        and "seshat-hermes-proxy:0.3" in readme
        and "seshat-hermes-proxy:0.2" in readme
        and "seshat-hermes-proxy:0.1" in readme
    )


def test_caddy_owns_the_model_network_and_the_guard_refuses_it_on_every_listener_but_8600() -> None:
    cloud = yaml.safe_load(_CLOUD.read_text(encoding="utf-8"))
    net = cloud["networks"]["hindsight-model"]
    assert net["name"] == "seshat_hindsight_model"
    assert net["internal"] is True and net["enable_ipv6"] is False
    assert net["ipam"]["config"] == [{"subnet": _MODEL_SUBNET}]
    joined = [
        n
        for n, svc in cloud["services"].items()
        if "hindsight-model" in (svc.get("networks") or {})
    ]
    assert joined == ["caddy"]
    # The guard names the Hermes network and this one. Every listener but :8600 imports it first, and a test
    # in test_hermes_signal.py checks that scan (it also checks the Hermes subnet).
    text = _CADDYFILE.read_text(encoding="utf-8")
    guard = text.split("(hermes_refuse) {", 1)[1].split("\n}\n", 1)[0]
    matcher = [ln.split() for ln in guard.splitlines() if ln.strip().startswith("@hermes_peer")]
    assert matcher == [["@hermes_peer", "remote_ip", "10.209.0.0/24", _MODEL_SUBNET]]


# ---------------------------------------------------------------- AC8: the real shipper on a Hindsight log file


def test_l3_the_real_shipper_reads_a_hindsight_log_removes_identifiers_and_keeps_the_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC8: server lines, converted by the rotator, reach the output as kind `log` with no identifier left."""
    from tests.scripts import filebeat_hermes_harness as fb

    mod = _rotator(monkeypatch)
    phone = "+" + "1555" + "0100003"
    stamp = "2026-12-15 07:08:41,271"
    server_lines = [
        "Starting Hindsight: SENTINEL-HS-BOOT",
        f"{stamp} - INFO - hindsight_api.config - LLM: provider=openai, model=unsloth/qwen4-35b-a3b",
        f"{stamp} - WARNING - hindsight_api.engine.retain - slow for bank_id=hermes document=s1 {phone}",
        f"{stamp} - INFO - httpx - HTTP Request: POST https://embed.invalid/v1/embeddings 200",
        f"{stamp} - ERROR - uvicorn.error - Exception in ASGI application",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
        "RuntimeError: first line of a long message",
        "second line of that exception message",
        f"{stamp} - ERROR - hindsight_api.engine.retain - retain task failed",
        *_EXCEPTION_GROUP,
        f"{stamp} - INFO - hindsight_api.worker.poller - SENTINEL-HS-DONE",
    ]
    converted = (
        "\n".join(mod.convert_stream(server_lines, lambda: "2026-12-15 07:08:40,000")) + "\n"
    )
    config = yaml.safe_load(_FILEBEAT.read_text(encoding="utf-8"))
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    events = fb.run_filebeat(
        variant, {"hindsight/hindsight.log": converted}, markers=["SENTINEL-HS-DONE"]
    )
    text = json.dumps(events)
    assert phone not in text and "0100003" not in text
    hermes = [_dict(e["hermes"]) for e in events]
    # The line before the first server line (a start-up failure) reaches the output too.
    assert any("SENTINEL-HS-BOOT" in str(h["message"]) for h in hermes)
    assert {h["kind"] for h in hermes} == {"log"}
    assert all(str(h["logger"]).startswith("hindsight_api.") for h in hermes)
    by_logger = {str(h["logger"]): str(h["message"]) for h in hermes}
    assert "hindsight_api.ext.httpx" in by_logger
    assert "hindsight_api.ext.uvicorn.error" in by_logger
    assert "httpx" not in by_logger and "uvicorn.error" not in by_logger
    # A multi-line message and an exception message stay in ONE event with the record that they belong to.
    uvicorn = by_logger["hindsight_api.ext.uvicorn.error"]
    assert "RuntimeError: first line of a long message" in uvicorn
    assert "second line of that exception message" in uvicorn
    # The ExceptionGroup traceback is one event with its record: no line of it became an event of its own.
    group = by_logger["hindsight_api.engine.retain"]
    assert "retain task failed" in group
    for line in _EXCEPTION_GROUP:
        assert line.strip() in group, line
    assert len(hermes) == 7, [str(h["logger"]) for h in hermes]
    assert any(
        "bank_id=hermes" in str(h["message"]) and "<phone>" in str(h["message"]) for h in hermes
    )
