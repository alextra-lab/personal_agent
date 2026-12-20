"""FRE-1905 — /health reports the real state of the database and a disabled MCP gateway.

Calls the route function directly (the pattern of test_health_build_fingerprint.py).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from personal_agent.service import app as app_module
from personal_agent.service import database as database_module
from personal_agent.service.app import health_check


class _FakeConn:
    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, _stmt: Any) -> None:
        return None


class _UpEngine:
    def connect(self) -> _FakeConn:
        return _FakeConn()


class _DownEngine:
    def connect(self) -> _FakeConn:
        raise ConnectionRefusedError("postgres down")


class _HangingConn(_FakeConn):
    async def __aenter__(self) -> _FakeConn:
        await asyncio.sleep(60)
        return self


class _HangingEngine:
    def connect(self) -> _FakeConn:
        return _HangingConn()


@pytest.mark.asyncio
async def test_health_has_no_mcp_gateway_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP gateway is gone, so /health lists no component for it."""
    monkeypatch.setattr(database_module, "engine", _UpEngine())
    response = await health_check()
    assert "mcp_gateway" not in response["components"]


@pytest.mark.asyncio
async def test_database_up_reports_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database that answers the probe is "connected"."""
    monkeypatch.setattr(database_module, "engine", _UpEngine())
    response = await health_check()
    assert response["components"]["database"] == "connected"


@pytest.mark.asyncio
async def test_database_down_reports_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database that refuses the probe is "disconnected"."""
    monkeypatch.setattr(database_module, "engine", _DownEngine())
    response = await health_check()
    assert response["components"]["database"] == "disconnected"


@pytest.mark.asyncio
async def test_database_hang_times_out_and_does_not_hang_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database that never answers cannot hang /health."""
    monkeypatch.setattr(database_module, "engine", _HangingEngine())
    monkeypatch.setattr(database_module, "HEALTH_PROBE_TIMEOUT_SECONDS", 0.05)
    response = await asyncio.wait_for(health_check(), timeout=5)
    assert response["components"]["database"] == "disconnected"


@pytest.mark.asyncio
async def test_health_keeps_status_and_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    """No other field or shape changes."""
    monkeypatch.setattr(database_module, "engine", _DownEngine())
    monkeypatch.setattr(app_module.settings, "build_fingerprint", "fp1")
    response = await health_check()
    assert response["status"] == "healthy"
    assert response["build_fingerprint"] == "fp1"
    assert set(response["components"]) == {
        "database",
        "elasticsearch",
        "neo4j",
        "second_brain",
    }
