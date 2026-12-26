"""FRE-1936 — the gateway's form route still accepts a valid request after the parser bumps.

``starlette`` 1.11.2 and ``python-multipart`` 0.0.37 changed the multipart and urlencoded
parsers (charset handling, header parsing, boundary scan). The only form route of the service is
``POST /chat/stream`` (uploads go through presigned JSON, not through the gateway). These tests send a
real HTTP form in both encodings through the real route and check that the parsed fields reach the
handler. A seeded negative checks that a missing required field is still refused with 422.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from personal_agent.service import app as app_module
from personal_agent.service.auth import RequestUser, get_request_user

_USER = RequestUser(user_id=uuid4(), email="test@example.com")


@pytest.fixture(autouse=True)
def _fixed_identity() -> Iterator[None]:
    """Resolve every request to a fixed user, on the app that owns the routes."""
    app_module.app.dependency_overrides[get_request_user] = lambda: _USER
    yield
    app_module.app.dependency_overrides.pop(get_request_user, None)


def _client() -> TestClient:
    """Return a client of the real service app. It does not run the lifespan (no ``with``)."""
    return TestClient(app_module.app, raise_server_exceptions=False)


@pytest.fixture
def launched() -> Iterator[dict[str, Any]]:
    """Stub everything behind the form parsing and capture the background task's arguments."""
    captured: dict[str, Any] = {}

    def _record(**kwargs: Any) -> None:
        captured.update(kwargs)
        return None

    registry = MagicMock()
    registry.spawn = lambda _task, **_: None
    dedup = MagicMock()
    dedup.check_and_record.return_value = SimpleNamespace(is_duplicate=False)
    with (
        patch.object(app_module, "_process_chat_stream_background", new=_record),
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(app_module, "get_deduplicator", return_value=dedup),
        patch.object(
            app_module, "_resolve_session_selection", AsyncMock(return_value=("sel-key", "adopted"))
        ),
        patch.object(
            app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
        ),
        patch.object(
            app_module,
            "_resolve_session_visibility",
            AsyncMock(side_effect=lambda _sid, supplied, _uid: supplied or "private"),
        ),
    ):
        yield captured


def test_multipart_form_is_parsed_and_accepted(launched: dict[str, Any]) -> None:
    """A multipart/form-data request reaches the handler with every field intact."""
    session_id = str(uuid4())
    fields = {
        "message": (None, "héllo wörld"),
        "session_id": (None, session_id),
        "client_msg_id": (None, "abc-123"),
        "attachments": (None, '[{"id": "x"}]'),
        "client_timezone": (None, "Europe/Paris"),
    }
    response = _client().post("/chat/stream", files=fields)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "streaming", response.json()
    assert launched["message"] == "héllo wörld"
    assert launched["session_id"] == session_id
    assert launched["client_msg_id"] == "abc-123"
    assert launched["attachments_json"] == '[{"id": "x"}]'
    assert launched["client_timezone"] == "Europe/Paris"


def test_urlencoded_form_is_parsed_and_accepted(launched: dict[str, Any]) -> None:
    """An application/x-www-form-urlencoded request reaches the handler with every field intact."""
    session_id = str(uuid4())
    response = _client().post(
        "/chat/stream", data={"message": "a & b = c", "session_id": session_id}
    )
    assert response.status_code == 200, response.text
    assert launched["message"] == "a & b = c"
    assert launched["session_id"] == session_id


def test_form_without_a_required_field_is_still_refused(launched: dict[str, Any]) -> None:
    """Seeded negative: the parser change did not turn the route into one that accepts anything."""
    response = _client().post("/chat/stream", files={"message": (None, "no session")})
    assert response.status_code == 422
    assert launched == {}


def test_the_visibility_field_reaches_the_turn_and_a_wrong_value_is_refused(
    launched: dict[str, Any],
) -> None:
    """FRE-674: ``group`` is parsed from the form (default ``private``); any other value is a 422."""
    sid = str(uuid4())
    ok = _client().post(
        "/chat/stream", data={"message": "m", "session_id": sid, "visibility": "group"}
    )
    assert ok.status_code == 200, ok.text
    assert launched["session_visibility"] == "group"
    assert ok.json()["visibility"] == "group"
    launched.clear()
    default = _client().post("/chat/stream", data={"message": "m", "session_id": sid})
    assert default.json()["visibility"] == "private"
    assert launched["session_visibility"] == "private"
    launched.clear()
    for bad in ("public", "private:x", "Group"):
        refused = _client().post(
            "/chat/stream", data={"message": "m", "session_id": sid, "visibility": bad}
        )
        assert refused.status_code == 422
    assert launched == {}
