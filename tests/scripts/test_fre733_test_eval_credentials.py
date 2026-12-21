# ruff: noqa: D103
"""FRE-733: the test stack and the eval stack must not hold production's database passwords.

FRE-375 isolates the test and eval substrates by URI, port and volume. This file checks the
credentials. A test or eval process that holds its stack's password must not hold the password
of the production Neo4j or Postgres.

The check renders the compose files with unique sentinel values in the production variables
(`NEO4J_PASSWORD`, `POSTGRES_PASSWORD`). The test stack and the eval services must not carry a
sentinel. The production services must carry it. That control proves that the render shows the
interpolation, so an empty result is not a false pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from personal_agent.config.settings import AppConfig

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None, reason="requires the docker compose CLI"
)

_PROD_NEO4J = "sentinel-prod-neo4j-7d3f91"
_PROD_POSTGRES = "sentinel-prod-postgres-4b8e62"
_PROD_APP_ROLE = "sentinel-prod-app-role-1c5a07"
_SENTINELS = (_PROD_NEO4J, _PROD_POSTGRES, _PROD_APP_ROLE)

_RENDER_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith(("EVAL_", "NEO4J_", "POSTGRES_"))},
    "POSTGRES_PASSWORD": _PROD_POSTGRES,
    "SESHAT_APP_PASSWORD": _PROD_APP_ROLE,
    "NEO4J_PASSWORD": _PROD_NEO4J,
    "AGENT_OWNER_EMAIL": "test@example.com",
    "GRAFANA_ADMIN_PASSWORD": "test",  # FRE-1072: required by docker-compose.cloud.yml
    "GRAFANA_RO_PASSWORD": "test",  # FRE-1203: required by docker-compose.cloud.yml
    "CF_ACCESS_TEAM_DOMAIN": "team.example.test",  # FRE-1663: required by docker-compose.cloud.yml
    "GRAFANA_CF_ACCESS_AUD": "0" * 64,  # FRE-1663: required by docker-compose.cloud.yml
}

_RENDER_OVERRIDE = "tests/scripts/fixtures/gateway_render_override.yml"
_EVAL_SERVICES = (
    "postgres-eval",
    "neo4j-eval",
    "elasticsearch-eval",
    "redis-eval",
    "seshat-gateway-control",
    "seshat-gateway-treatment",
)


def _render(files: list[str], env: dict[str, str]) -> dict[str, dict[str, object]]:
    argv = ["docker", "compose"]
    for name in files:
        argv += ["-f", name]
    result = subprocess.run(
        [*argv, "config"],
        cwd=repo_root(),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    doc = yaml.safe_load(result.stdout)
    assert isinstance(doc, dict)
    services = doc["services"]
    assert isinstance(services, dict)
    return services


def _carries(service: dict[str, object], sentinel: str) -> bool:
    return sentinel in json.dumps(service)


@pytest.fixture(scope="module")
def test_stack() -> dict[str, dict[str, object]]:
    return _render(["docker-compose.test.yml"], _RENDER_ENV)


@pytest.fixture(scope="module")
def merged() -> dict[str, dict[str, object]]:
    return _render(
        ["docker-compose.cloud.yml", "docker-compose.eval.yml", _RENDER_OVERRIDE], _RENDER_ENV
    )


def test_the_render_shows_production_passwords_where_production_uses_them(
    merged: dict[str, dict[str, object]],
) -> None:
    # Control: if this fails, the sentinel checks below prove nothing.
    assert _carries(merged["neo4j"], _PROD_NEO4J)
    assert _carries(merged["postgres"], _PROD_POSTGRES)
    assert _carries(merged["seshat-gateway"], _PROD_NEO4J)
    assert _carries(merged["seshat-gateway"], _PROD_POSTGRES)


@pytest.mark.parametrize("sentinel", _SENTINELS)
def test_the_test_stack_carries_no_production_password(
    test_stack: dict[str, dict[str, object]], sentinel: str
) -> None:
    for name, service in test_stack.items():
        assert not _carries(service, sentinel), f"{name} carries a production password"


def test_the_test_compose_file_names_no_production_password_variable() -> None:
    text = (repo_root() / "docker-compose.test.yml").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\$\{?(NEO4J_PASSWORD|POSTGRES_PASSWORD|SESHAT_APP_PASSWORD)", code)


def test_the_test_neo4j_password_is_the_one_the_suite_sends(
    test_stack: dict[str, dict[str, object]],
) -> None:
    # tests/conftest.py sets no AGENT_NEO4J_PASSWORD, so the suite sends the settings default.
    default = AppConfig.model_fields["neo4j_password"].default
    environment = test_stack["neo4j-test"]["environment"]
    assert isinstance(environment, dict)
    assert environment["NEO4J_AUTH"] == f"neo4j/{default}"


@pytest.mark.parametrize("service", _EVAL_SERVICES)
@pytest.mark.parametrize("sentinel", _SENTINELS)
def test_the_eval_stack_carries_no_production_password(
    merged: dict[str, dict[str, object]], service: str, sentinel: str
) -> None:
    assert not _carries(merged[service], sentinel), f"{service} carries a production password"


def test_the_eval_stack_takes_its_own_passwords_from_its_own_variables() -> None:
    own_neo4j = "sentinel-eval-neo4j-9a2c40"
    own_postgres = "sentinel-eval-postgres-6e1d83"
    services = _render(
        ["docker-compose.cloud.yml", "docker-compose.eval.yml", _RENDER_OVERRIDE],
        {**_RENDER_ENV, "EVAL_NEO4J_PASSWORD": own_neo4j, "EVAL_POSTGRES_PASSWORD": own_postgres},
    )
    assert _carries(services["neo4j-eval"], own_neo4j)
    assert _carries(services["postgres-eval"], own_postgres)
    for gateway in ("seshat-gateway-control", "seshat-gateway-treatment"):
        assert _carries(services[gateway], own_neo4j)
        assert _carries(services[gateway], own_postgres)


def test_the_eval_stack_renders_without_its_own_variables(
    merged: dict[str, dict[str, object]],
) -> None:
    # `${VAR:-default}`, never `${VAR:?}`: an unset variable must not stop compose.
    assert "neo4j-eval" in merged
    text = (Path(repo_root()) / "docker-compose.eval.yml").read_text(encoding="utf-8")
    assert not re.search(r"\$\{(EVAL_NEO4J_PASSWORD|EVAL_POSTGRES_PASSWORD):\?", text)
