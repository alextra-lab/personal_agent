"""FRE-2025: ``GET /api/v1/me`` gives the app a stable id of the signed-in user.

The app ties its offline copy of conversations to this id. The id is the ``user_id`` UUID of the
``users`` table. The route never returns the email or the display name.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.gateway.app import create_gateway_router

_USER_ID = UUID("00000000-0000-0000-0000-0000000020a5")
_HEADERS = {"Cf-Access-Authenticated-User-Email": "tester@example.com"}


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(create_gateway_router())

    @asynccontextmanager
    async def _factory() -> Any:
        yield AsyncMock()

    app.state.db_session_factory = _factory
    return app


def test_me_returns_only_the_user_id() -> None:
    """The body holds the id and nothing else: no email, no display name."""
    with patch(
        "personal_agent.gateway.session_api._get_user_with_display_name",
        new_callable=AsyncMock,
        return_value=(_USER_ID, "A Name"),
    ):
        with TestClient(_app()) as client:
            resp = client.get("/api/v1/me", headers=_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {"user_id": str(_USER_ID)}
    assert "tester@example.com" not in resp.text
    assert "A Name" not in resp.text


def test_me_refuses_a_request_with_no_identity() -> None:
    """No verified identity gives 401, never a default owner."""
    with TestClient(_app()) as client:
        with patch("personal_agent.service.auth.settings.gateway_auth_enabled", False):
            resp = client.get("/api/v1/me")
    assert resp.status_code == 401
