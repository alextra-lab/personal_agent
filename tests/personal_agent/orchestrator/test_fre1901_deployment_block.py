"""FRE-1901: the deployment block of the production prompt states no false fact.

Two statements were false and are gone:

* "Configuration is injected as environment variables at startup". The model settings, the
  limits and the budget are YAML files in the image (``config/``). The model repeated the
  statement and said that they come from environment variables.
* "All backend services are reachable via Docker internal DNS". The primary model runs on a local
  model server outside Docker. The line now says "These stores" and names only the stores.

The ticket adds no new fact. Each statement that remains has a test here that ties it to the
Dockerfile, the Compose file or the Caddyfile. The prompt start of the owner changes once, with
this change (FRE-1815): ``_PRODUCTION_DEPLOYMENT_BLOCK`` below is the new text, byte for byte, and a
later change of one character fails here.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

import personal_agent.orchestrator.prompts as prompts_module
import personal_agent.tools as tools_module
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.prompt_prefix import (
    assemble_base_system_prompt,
    prompt_tool_names,
)
from personal_agent.orchestrator.prompts import (
    GROUNDING_CONTRACT_PROMPT,
    REASONING_DISCIPLINE_PROMPT,
    TOOL_FAILURE_PROMPT,
)
from personal_agent.orchestrator.skills import assemble_skill_catalog
from personal_agent.tools.registry import ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
_COMPOSE = REPO_ROOT / "docker-compose.cloud.yml"
_DOCKERFILE = REPO_ROOT / "Dockerfile.gateway"
_CADDYFILE = REPO_ROOT / "config" / "cloud-sim" / "Caddyfile"

_STANZA = "## Operator\nYou are assisting Test User."

_READ_HINT = (
    "- Your own deployed code is at `/app/src`. Before you state how Seshat works or why "
    'something failed, read that code with `read` or `rg`; if you did not, say "not checked".\n'
)

# The block of a production turn that holds `read`, as FRE-1901 leaves it. Pinned as a literal on
# purpose: the owner's prompt start must not change by accident (FRE-1815, FRE-1892, FRE-1893).
_PRODUCTION_DEPLOYMENT_BLOCK = (
    "## Deployment Context\n"
    "You are running inside a Docker container on a cloud VPS.\n"
    "- App code is at `/app` — the host's repo mount point is NOT accessible from here\n"
    f"{_READ_HINT}"
    "- Configuration (models, roles, governance rules, budget) is YAML files under "
    "`/app/config`, built into the image. Secrets and service endpoints are environment "
    "variables\n"
    "- Do NOT search for files at host filesystem paths (the host's repo checkout or home "
    "directory) — they do not exist inside the container\n"
    "- These stores are reachable via Docker internal DNS:\n"
    "    postgres:5432  |  neo4j:7687 (bolt) / neo4j:7474 (HTTP)  |  es-read:9200 "
    "(Elasticsearch, read only)\n"
    "    redis:6379"
)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolRegistry]:
    """A registry as production builds it."""
    monkeypatch.setattr(settings, "primitive_tools_enabled", True)
    monkeypatch.setattr(settings, "location_enabled", True)
    reg = ToolRegistry()
    tools_module.register_mvp_tools(reg)
    monkeypatch.setattr(tools_module, "_default_registry", reg)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache", None)
    monkeypatch.setattr(prompts_module, "_tool_awareness_cache_time", 0.0)
    yield reg


def _production_base(
    registry: ToolRegistry, stanza: str = _STANZA, mode: Mode = Mode.NORMAL
) -> str:
    """The base system prompt of a production turn."""
    names = prompt_tool_names(registry, mode)
    with patch.object(settings, "environment", Environment.PRODUCTION):
        return assemble_base_system_prompt(stanza, names).text


def _block(text: str) -> str:
    """The deployment block alone: it ends where the operator stanza starts."""
    start = text.index("## Deployment Context")
    end = text.index("\n\n## Operator", start)
    return text[start:end]


# -- criterion 1: no false statement -----------------------------------------------------------


def test_the_block_no_longer_says_that_configuration_is_injected_as_environment_variables(
    registry: ToolRegistry,
) -> None:
    """B07, B09 and B11: the model read this line and named environment variables as the source."""
    block = _block(_production_base(registry))
    assert "injected" not in block
    assert "at startup" not in block
    assert ".env" not in block
    assert "Configuration is" not in block
    assert (
        "- Configuration (models, roles, governance rules, budget) is YAML files under "
        "`/app/config`, built into the image. Secrets and service endpoints are environment "
        "variables\n"
    ) in block


def test_the_block_no_longer_says_that_all_backend_services_are_on_docker_dns(
    registry: ToolRegistry,
) -> None:
    """B08: the primary model is not on the Docker network, so the line names stores only."""
    block = _block(_production_base(registry))
    assert "All backend services" not in block
    assert "backend services" not in block
    assert "- These stores are reachable via Docker internal DNS:" in block


def test_the_block_names_no_model_server(registry: ToolRegistry) -> None:
    """The ticket adds no fact about the model server: no address, no host name, no URL."""
    block = _block(_production_base(registry))
    assert "llama" not in block.lower()
    assert not re.search(r"https?://", block)


# -- every remaining statement is tied to the code or the config --------------------------------


def test_app_code_is_at_app_and_src_in_the_gateway_image() -> None:
    """`/app` is the WORKDIR of the gateway image, and `src/` is copied to it (`/app/src`)."""
    lines = [ln.strip() for ln in _DOCKERFILE.read_text().splitlines()]
    assert "WORKDIR /app" in lines
    assert "COPY src/ src/" in lines
    assert "- App code is at `/app`" in _PRODUCTION_DEPLOYMENT_BLOCK
    assert "`/app/src`" in _PRODUCTION_DEPLOYMENT_BLOCK


def test_configuration_yaml_is_copied_to_app_config_in_the_image() -> None:
    """`/app/config` is the image copy of `config/`: WORKDIR /app and `COPY config/ config/`."""
    lines = [ln.strip() for ln in _DOCKERFILE.read_text().splitlines()]
    assert "WORKDIR /app" in lines
    assert "COPY config/ config/" in lines
    assert "`/app/config`" in _PRODUCTION_DEPLOYMENT_BLOCK
    assert "built into the image" in _PRODUCTION_DEPLOYMENT_BLOCK


def test_the_model_and_role_files_exist_and_are_read_from_the_package_path() -> None:
    """Models and roles: the loaders resolve `config/` from the package, which sits at /app/src.

    ``model_loader.py`` is at ``src/personal_agent/config/``, so ``parents[3]`` is the repo root
    here and ``/app`` in the image (``COPY src/ src/`` under ``WORKDIR /app``). The current
    directory plays no part.
    """
    from personal_agent.config import model_loader

    assert model_loader.CATALOG_PATH == REPO_ROOT / "config" / "models.yaml"
    assert model_loader.ROLE_BINDINGS_PATH == REPO_ROOT / "config" / "model_roles.yaml"
    assert model_loader.CATALOG_PATH.is_file()
    assert model_loader.ROLE_BINDINGS_PATH.is_file()
    relative = Path(model_loader.__file__).resolve().relative_to(REPO_ROOT)
    assert relative.parts == ("src", "personal_agent", "config", "model_loader.py")
    assert "COPY src/ src/" in _DOCKERFILE.read_text()


def test_governance_rules_and_budget_are_read_from_config_governance() -> None:
    """Governance rules and budget: the default directory is `config/governance`, in the image.

    ``budget.yaml`` is gitignored (a runtime file that the build copies in), so this checks its
    template and the path, not the file.
    """
    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_fields["governance_config_path"].default == Path("config/governance")
    assert (REPO_ROOT / "config" / "governance" / "modes.yaml").is_file()
    assert (REPO_ROOT / "config" / "governance" / "budget.yaml.example").is_file()


def test_secrets_and_endpoints_are_environment_variables_with_the_agent_prefix() -> None:
    """Settings read `AGENT_` variables. Secrets are `SecretStr` fields, endpoints are compose env."""
    from pydantic import SecretStr

    from personal_agent.config.settings import AppConfig

    assert AppConfig.model_config["env_prefix"] == "AGENT_"
    secret_fields = [
        name
        for name, field in AppConfig.model_fields.items()
        if SecretStr in getattr(field.annotation, "__args__", (field.annotation,))
    ]
    assert secret_fields
    env = _compose_services()["seshat-gateway"]["environment"]
    for endpoint in ("AGENT_NEO4J_URI", "AGENT_ELASTICSEARCH_URL", "AGENT_EVENT_BUS_REDIS_URL"):
        assert endpoint in env, endpoint
        assert endpoint.lower().removeprefix("agent_") in AppConfig.model_fields


def _compose_services() -> dict[str, Any]:
    compose: dict[str, Any] = yaml.safe_load(_COMPOSE.read_text())
    services: dict[str, Any] = compose["services"]
    return services


def test_the_block_describes_a_container_of_the_gateway_service() -> None:
    """The prompt runs in the `seshat-gateway` service, a Docker container built from the image."""
    gateway = _compose_services()["seshat-gateway"]
    assert gateway["build"]["dockerfile"] == "Dockerfile.gateway"


def test_the_gateway_container_mounts_no_host_directory() -> None:
    """The host's repo is not mounted: the gateway has no bind mount but the Docker socket.

    A bind mount has a source that is a path. A named volume has a source that is a name.
    """
    gateway = _compose_services()["seshat-gateway"]
    sources = [str(v).split(":", 1)[0] for v in gateway["volumes"]]
    host_paths = [s for s in sources if s.startswith(("/", "."))]
    assert host_paths == ["/var/run/docker.sock"]


def test_the_stores_that_the_block_names_are_services_on_the_gateway_network() -> None:
    """postgres, neo4j and redis are Compose services on the network of the gateway."""
    services = _compose_services()
    assert "cloud-sim" in services["seshat-gateway"]["networks"]
    for name in ("postgres", "neo4j", "redis"):
        assert name in services, name
        assert "cloud-sim" in services[name]["networks"], name
        assert f"{name}:" in _PRODUCTION_DEPLOYMENT_BLOCK


def test_the_ports_in_the_block_are_the_ports_that_the_gateway_dials() -> None:
    """postgres:5432, neo4j:7687 (bolt) and redis:6379 are in the settings of the gateway."""
    env = _compose_services()["seshat-gateway"]["environment"]
    assert "@postgres:5432/" in env["AGENT_DATABASE_URL"]
    assert env["AGENT_NEO4J_URI"] == "bolt://neo4j:7687"
    assert env["AGENT_EVENT_BUS_REDIS_URL"].startswith("redis://redis:6379")
    for token in ("postgres:5432", "neo4j:7687 (bolt)", "redis:6379"):
        assert token in _PRODUCTION_DEPLOYMENT_BLOCK, token


def test_neo4j_serves_http_on_7474() -> None:
    """neo4j:7474 (HTTP): the Neo4j service publishes its browser port 7474."""
    ports = _compose_services()["neo4j"]["ports"]
    assert any(str(p).endswith(":7474") for p in ports)
    assert "neo4j:7474 (HTTP)" in _PRODUCTION_DEPLOYMENT_BLOCK


def test_es_read_is_the_read_only_caddy_listener_on_the_gateway_network() -> None:
    """es-read:9200 is an alias of Caddy on the `es-read` network, and the gateway joins it."""
    services = _compose_services()
    assert "es-read" in services["seshat-gateway"]["networks"]
    assert services["caddy"]["networks"]["es-read"]["aliases"] == ["es-read"]
    caddyfile = _CADDYFILE.read_text()
    assert re.search(r"^:9200\b", caddyfile, re.MULTILINE)
    assert "es-read:9200 (Elasticsearch, read only)" in _PRODUCTION_DEPLOYMENT_BLOCK


def test_the_embedder_and_the_reranker_stay_out_of_the_block() -> None:
    """FRE-1165 still holds: neither is a Docker DNS name (the managed profile serves them)."""
    assert "embeddings" not in _PRODUCTION_DEPLOYMENT_BLOCK
    assert "reranker" not in _PRODUCTION_DEPLOYMENT_BLOCK


# -- criterion 2: the owner prompt start changes once, then stays byte-identical ----------------


def test_the_production_block_is_the_pinned_text(registry: ToolRegistry) -> None:
    """The block of the production owner turn equals the literal, byte for byte."""
    assert _block(_production_base(registry)) == _PRODUCTION_DEPLOYMENT_BLOCK


def test_the_production_owner_start_is_the_old_start_with_the_new_block(
    registry: ToolRegistry,
) -> None:
    """FRE-1892/1893 identity, production flavour: the start is the static rules, the block, the rest.

    This is the one deliberate change of the owner prompt start (FRE-1901).
    """
    catalog = assemble_skill_catalog()
    expected = (
        f"{GROUNDING_CONTRACT_PROMPT}\n{REASONING_DISCIPLINE_PROMPT}\n{TOOL_FAILURE_PROMPT}"
        f"\n\n{_PRODUCTION_DEPLOYMENT_BLOCK}\n\n{_STANZA}\n\n{catalog}"
    )
    assert _production_base(registry) == expected


def test_the_start_does_not_change_between_sessions_and_calls(registry: ToolRegistry) -> None:
    """Two sessions of the same owner, built at two times, send the same bytes up to the stanza.

    The block holds no session, time or build value. A later turn of the same session builds the
    same text, so the cached prompt start of FRE-1815 stays warm.
    """
    first = _production_base(registry)
    with patch("time.time", return_value=4_102_444_800.0):
        second = _production_base(registry)
    assert first == second
    cut = first.index("\n\n## Operator")
    other_session = _production_base(registry, stanza="## Operator\nA second stanza.")
    assert other_session[:cut] == first[:cut]


@pytest.mark.parametrize("mode", list(Mode))
def test_the_block_is_the_same_text_in_every_mode(registry: ToolRegistry, mode: Mode) -> None:
    """A mode changes the tools, not the block. Only the read hint follows the tool list."""
    block = _block(_production_base(registry, mode=mode))
    names = prompt_tool_names(registry, mode)
    expected = (
        _PRODUCTION_DEPLOYMENT_BLOCK
        if "read" in names
        else _PRODUCTION_DEPLOYMENT_BLOCK.replace(_READ_HINT, "")
    )
    assert block == expected


def test_a_test_environment_turn_has_no_block(registry: ToolRegistry) -> None:
    """The FRE-1892 and FRE-1893 identity tests run in the test environment: no block, no change."""
    names = prompt_tool_names(registry, Mode.NORMAL)
    with patch.object(settings, "environment", Environment.TEST):
        text = assemble_base_system_prompt(_STANZA, names).text
    assert "Deployment Context" not in text


# -- FRE-1915: the Redis password is a setting, so the block cannot carry it --------------------


def test_a_seeded_redis_password_is_not_in_the_deployment_block(registry: ToolRegistry) -> None:
    """A guard against a future change, not a test of today's code (FRE-1915).

    The block is a fixed string. It names ``redis:6379`` and no URL, so it cannot hold the password
    today. This test fails if someone builds the block from the settings or the URL later.
    """
    from pydantic import SecretStr

    seeded = "seeded-redis-pw-Tq7x91"
    with patch.object(settings, "event_bus_redis_password", SecretStr(seeded)):
        text = _production_base(registry)

    assert "    redis:6379" in _block(text)
    assert seeded not in text
    assert "redis://" not in text
    assert "REDIS_PASSWORD" not in text


def test_the_gateway_compose_entry_keeps_the_password_out_of_the_url() -> None:
    """The URL stays ``redis://redis:6379/0``. The password goes in its own variable."""
    env = _compose_services()["seshat-gateway"]["environment"]
    assert env["AGENT_EVENT_BUS_REDIS_URL"] == "redis://redis:6379/0"
    assert env["AGENT_EVENT_BUS_REDIS_PASSWORD"] == "${REDIS_PASSWORD:-}"
