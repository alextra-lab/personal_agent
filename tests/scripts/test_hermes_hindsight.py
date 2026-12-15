# ruff: noqa: D103
"""Guards for the Hindsight memory trial of Hermes (FRE-1856).

Hindsight is a second memory provider for Hermes, run in the Hermes compose project with its own
Postgres. It has its own network, its own env file and its own allowlist on the egress proxy. These checks
read the committed files and fail when a change gives Hindsight a second exit, lets the plugin install itself
at start, puts a key in the wrong file, or moves one of the keys that the pinned sources fix. Static, except
the compose renders, which need the Docker CLI but no daemon. The wire evidence is in the pull request.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, cast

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


def _svc(doc: dict[str, object], name: str) -> dict[str, Any]:
    services = doc["services"]
    assert isinstance(services, dict)
    return cast("dict[str, Any]", services[name])


def _nets(doc: dict[str, object], name: str) -> set[str]:
    nets = _svc(doc, name).get("networks", {})
    assert isinstance(nets, (dict, list))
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


def test_hindsight_joins_the_model_network_the_egress_network_and_its_database_only(
    compose: dict[str, object],
) -> None:
    assert _nets(compose, "hindsight") == {"hermes-net", "hindsight-egress", "hindsight-db"}
    assert "hermes-private" not in _nets(compose, "hindsight")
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
    for name in ("hindsight-egress", "hindsight-db"):
        assert networks[name]["internal"] is True, name
        assert networks[name]["enable_ipv6"] is False, name
        assert networks[name]["ipam"]["config"][0]["subnet"], name
    assert networks["hindsight-egress"]["ipam"]["config"][0]["subnet"] == _EGRESS_SUBNET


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
    ours = [
        ipaddress.ip_network(cfg["subnet"])
        for name in ("hindsight-egress", "hindsight-db")
        for cfg in cast("dict[str, Any]", compose["networks"])[name]["ipam"]["config"]
    ]
    assert len(ours) == 2
    assert not ours[0].overlaps(ours[1])
    for net in ours:
        for other in others:
            assert not net.overlaps(other), (net, other)


def test_both_services_have_a_memory_limit_and_the_hardening_of_the_other_services(
    rendered: dict[str, object],
) -> None:
    for name in ("hindsight", "hindsight-db"):
        svc = _svc(rendered, name)
        assert int(svc["mem_limit"]) <= 1024 * 1024 * 1024, name
        assert int(svc["pids_limit"]) > 0, name
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in list(svc["security_opt"]), name
        assert "ports" not in svc and not svc.get("privileged"), name
    total = sum(int(_svc(rendered, n)["mem_limit"]) for n in ("hindsight", "hindsight-db"))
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


def test_hermes_gets_no_new_host() -> None:
    acl = [ln for ln in _squid() if ln.startswith("acl hermes_hosts ")]
    assert acl == ["acl hermes_hosts dstdomain -n api.exa.ai api.search.brave.com mcp.context7.com"]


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
    command = " ".join(str(c) for c in _svc(compose, "hermes-config")["command"])
    assert "/seed/hindsight/config.json" in command
    assert "/opt/data/hindsight/config.json" in command
    assert "/opt/data/logs/hindsight" in command
    volumes = " ".join(str(v) for v in _svc(compose, "hermes-config")["volumes"])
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


def _rotator() -> ModuleType:
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(
        "hindsight_log_rotate", _HERMES / "hindsight" / "log-rotate.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hindsight_log_rotate"] = module
    spec.loader.exec_module(module)
    return module


def test_the_log_rotator_rewrites_a_server_line_into_the_hermes_log_shape() -> None:
    mod = _rotator()
    line = "2026-12-15 07:08:41,271 - INFO - hindsight_api.config - LLM: provider=openai"
    assert (
        mod.convert(line)
        == "2026-12-15 07:08:41,271 INFO hindsight_api.config: LLM: provider=openai"
    )


def test_the_log_rotator_strips_colour_codes_and_drops_the_banner_but_keeps_a_traceback() -> None:
    mod = _rotator()
    feed = [
        "\x1b[38;2;9;127;184m▄\x1b[0m banner",
        "2026-12-15 07:08:41,271 - ERROR - hindsight_api.x - boom",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
    ]
    out = list(mod.convert_stream(feed))
    assert out == [
        "2026-12-15 07:08:41,271 ERROR hindsight_api.x: boom",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in f',
    ]


def test_the_run_script_keeps_the_server_as_pid_one_and_copies_its_output_to_the_rotator() -> None:
    text = (_HERMES / "hindsight" / "run.sh").read_text(encoding="utf-8")
    assert re.search(r"^exec /app/start-all\.sh > >\(exec ", text, re.M)
    assert "2>&1" in text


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
    depends = _svc(compose, "hindsight")["depends_on"]
    assert depends["hindsight-db"]["condition"] == "service_healthy"
    assert depends["hermes-config"]["condition"] == "service_completed_successfully"
    assert "healthcheck" in _svc(compose, "hindsight")
    assert "healthcheck" in _svc(compose, "hindsight-db")


# ---------------------------------------------------------------- AC8: the real shipper on a Hindsight log file


def test_l3_the_real_shipper_reads_a_hindsight_log_removes_identifiers_and_keeps_the_logger() -> (
    None
):
    """AC8: server lines, converted by the rotator, reach the output as kind `log` with no identifier left."""
    from tests.scripts import filebeat_hermes_harness as fb

    mod = _rotator()
    phone = "+" + "1555" + "0100003"
    stamp = "2026-12-15 07:08:41,271"
    server_lines = [
        f"{stamp} - INFO - hindsight_api.config - LLM: provider=openai, model=unsloth/qwen4-35b-a3b",
        f"{stamp} - WARNING - hindsight_api.engine.retain - slow for bank_id=hermes document=s1 {phone}",
        f"{stamp} - INFO - hindsight_api.worker.poller - SENTINEL-HS-DONE",
    ]
    converted = "\n".join(mod.convert_stream(server_lines)) + "\n"
    config = yaml.safe_load(_FILEBEAT.read_text(encoding="utf-8"))
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    events = fb.run_filebeat(
        variant, {"hindsight/hindsight.log": converted}, markers=["SENTINEL-HS-DONE"]
    )
    text = json.dumps(events)
    assert phone not in text and "0100003" not in text
    hermes = [cast("dict[str, Any]", e["hermes"]) for e in events]
    assert {h["kind"] for h in hermes} == {"log"}
    assert all(str(h["logger"]).startswith("hindsight_api.") for h in hermes)
    assert any(
        "bank_id=hermes" in str(h["message"]) and "<phone>" in str(h["message"]) for h in hermes
    )
