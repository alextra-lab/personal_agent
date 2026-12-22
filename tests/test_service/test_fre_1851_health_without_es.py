"""FRE-1851: /health answers 200 and "healthy" while Elasticsearch is down.

The container health check opens ``/health`` and fails only on a non-2xx answer or an error. An
Elasticsearch outage must not mark the gateway unhealthy: chat and memory work without it. The
state of Elasticsearch is a component line, for a person to read.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import personal_agent.service.app as app_module
from personal_agent.service.app import health_check
from personal_agent.telemetry.es_handler import ElasticsearchHandler

_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.cloud.yml"


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_state", ["none", "not_connected"])
async def test_health_is_healthy_when_elasticsearch_is_not_attached(
    monkeypatch: pytest.MonkeyPatch, handler_state: str
) -> None:
    """The overall status stays healthy and the component says disconnected."""
    handler = None if handler_state == "none" else ElasticsearchHandler("http://localhost:9201")
    monkeypatch.setattr(app_module, "es_handler", handler)

    response = await health_check()

    assert response["status"] == "healthy"
    assert response["components"]["elasticsearch"] == "disconnected"


def test_the_container_health_check_reads_only_the_http_status() -> None:
    """The health check cannot look at the component lines, so it cannot fail on Elasticsearch."""
    services = yaml.safe_load(_COMPOSE.read_text())["services"]
    test = services["seshat-gateway"]["healthcheck"]["test"]
    assert test[:2] == ["CMD", "python"]
    script = test[-1]
    assert "urlopen('http://localhost:9001/health')" in script
    assert "elasticsearch" not in script.lower()
    assert "json" not in script.lower()
