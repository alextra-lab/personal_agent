"""FRE-1886: the probe identity comes from the verified email, and only from it.

Covers the route allow-list (criterion 3), the closed marker (criterion 2) and the start-up
refusal when the probe email equals the owner email (criterion 6).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from personal_agent.config import settings
from personal_agent.config.settings import AppConfig
from personal_agent.gateway.app import create_gateway_router
from personal_agent.gateway.auth import TokenInfo, verify_token
from personal_agent.service import app as app_module
from personal_agent.service.auth import RequestUser, _require_probe_route, is_probe_email
from personal_agent.service.database import get_db_session

_PROBE = "probe@example.invalid"
_OWNER = "owner@example.invalid"
_USER_ID = uuid4()
# A parametrize id must be equal in every pytest-xdist worker, so no uuid4() in a parameter list.
_PARAM_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture(autouse=True)
def _dev_auth(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Dev posture: the email header decides identity. The users table is stubbed."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    monkeypatch.setattr(settings, "agent_owner_email", _OWNER)
    monkeypatch.setattr(settings, "probe_user_email", _PROBE)
    with (
        patch(
            "personal_agent.service.auth._get_user_with_display_name",
            new_callable=AsyncMock,
            return_value=(_USER_ID, None),
        ),
        patch("personal_agent.service.auth._get_db_session") as db,
    ):
        db.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        db.return_value.__aexit__ = AsyncMock(return_value=False)
        yield


def _email(email: str) -> dict[str, str]:
    """Return the dev-mode identity header for ``email``."""
    return {"cf-access-authenticated-user-email": email}


# -- RequestUser.is_probe ---------------------------------------------------------------


def test_is_probe_derives_from_the_email_alone() -> None:
    """Is probe derives from the email alone."""
    assert RequestUser(user_id=_USER_ID, email=_PROBE).is_probe is True
    assert RequestUser(user_id=_USER_ID, email=_PROBE.upper()).is_probe is True
    assert RequestUser(user_id=_USER_ID, email=_OWNER).is_probe is False


def test_is_probe_cannot_be_passed_to_the_constructor() -> None:
    """Is probe cannot be passed to the constructor."""
    with pytest.raises(TypeError):
        RequestUser(user_id=_USER_ID, email=_OWNER, is_probe=True)  # type: ignore[call-arg]


def test_no_probe_identity_when_the_setting_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """No probe identity when the setting is empty."""
    monkeypatch.setattr(settings, "probe_user_email", "")
    assert is_probe_email("") is False
    assert RequestUser(user_id=_USER_ID, email="").is_probe is False


# -- criterion 6: start-up refusal ------------------------------------------------------


def test_config_refuses_a_probe_email_equal_to_the_owner_email() -> None:
    """Config refuses a probe email equal to the owner email."""
    with pytest.raises(ValidationError, match="probe_user_email must differ"):
        AppConfig(
            probe_user_email="Same@Example.invalid",
            cf_access_probe_client_id="client.access",
            agent_owner_email=" same@example.invalid",
        )


def test_config_accepts_both_unset_and_different_addresses() -> None:
    """Config accepts both unset and different addresses."""
    assert AppConfig().probe_user_email == ""
    cfg = AppConfig(
        probe_user_email=_PROBE, cf_access_probe_client_id="client.access", agent_owner_email=_OWNER
    )
    assert cfg.probe_user_email == _PROBE


# -- criterion 3: the route allow-list --------------------------------------------------


def _main_app() -> FastAPI:
    """Build an app with the real routes of the service."""
    app = FastAPI()
    for route in app_module.app.routes:
        app.router.routes.append(route)

    async def _db() -> Any:
        """Yield a database stand-in."""
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = _db
    return app


def _gateway_app() -> FastAPI:
    """Build an app with the gateway router and no bearer-token check."""
    app = FastAPI()
    app.include_router(create_gateway_router())
    # The bearer-token layer is separate from the user identity. Grant every scope, so that a
    # 403 can only come from the identity check.
    app.dependency_overrides[verify_token] = lambda: TokenInfo(
        name="test",
        scopes=frozenset({"sessions:read", "knowledge:read", "knowledge:write", "feedback:write"}),
        rate_limit=10_000,
    )
    app.state.knowledge_graph = AsyncMock()
    app.state.es_client = None
    app.state.db_session_factory = lambda: AsyncMock()
    return app


_REFUSED_MAIN_ROUTES = [
    ("POST", "/memory/query"),
    ("GET", "/memory/interests"),
    ("GET", "/api/v1/settings"),
    ("GET", "/api/v1/preferences/location"),
    # FRE-1976: the owner deletes the repo of an old job. The probe never does.
    ("GET", "/api/v1/dev-jobs"),
    ("DELETE", f"/api/v1/dev-jobs/{_PARAM_ID}/repo"),
]
_REFUSED_GATEWAY_ROUTES = [
    ("GET", "/api/v1/sessions"),
    ("GET", "/api/v1/knowledge/search?q=x"),
    ("POST", f"/api/v1/turns/{_PARAM_ID}/rating"),
]


@pytest.mark.parametrize(("method", "path"), _REFUSED_MAIN_ROUTES)
def test_probe_gets_403_on_main_app_routes_outside_the_list(method: str, path: str) -> None:
    """Probe gets 403 on main app routes outside the list."""
    with TestClient(_main_app(), raise_server_exceptions=False) as client:
        probe = client.request(method, path, headers=_email(_PROBE), json={})
    assert probe.status_code == 403


@pytest.mark.parametrize(("method", "path"), _REFUSED_GATEWAY_ROUTES)
def test_probe_gets_403_on_the_routers_that_skip_get_request_user(method: str, path: str) -> None:
    """Feedback, knowledge and the gateway sessions call ``resolve_request_email`` directly."""
    lookup = AsyncMock(return_value=(uuid4(), None))
    body = {"session_id": str(uuid4()), "trace_id": str(uuid4()), "rating": 1}
    for module in ("session_api", "knowledge_api", "feedback_api"):
        patcher = patch(f"personal_agent.gateway.{module}._get_user_with_display_name", lookup)
        patcher.start()
    try:
        with TestClient(_gateway_app(), raise_server_exceptions=False) as client:
            probe = client.request(
                method, path, headers=_email(_PROBE), json=body if method == "POST" else None
            )
            # Seeded negative: the owner on the same route is not refused with 403.
            owner = client.request(
                method, path, headers=_email(_OWNER), json=body if method == "POST" else None
            )
    finally:
        patch.stopall()
    assert probe.status_code == 403
    assert owner.status_code != 403


def test_probe_is_admitted_on_chat_and_the_owner_too() -> None:
    """Probe is admitted on chat and the owner too."""
    impl = AsyncMock(return_value={"session_id": "s", "response": "ok", "trace_id": "t"})
    with (
        patch.object(app_module, "_chat_impl", impl),
        patch.object(app_module, "_record_first_token", AsyncMock()),
        patch.object(app_module, "refuse_when_probe_cap_spent", AsyncMock()) as cap,
        TestClient(_main_app(), raise_server_exceptions=False) as client,
    ):
        probe = client.post("/chat", params={"message": "hi"}, headers=_email(_PROBE))
        owner = client.post("/chat", params={"message": "hi"}, headers=_email(_OWNER))
    assert probe.status_code == 200
    assert owner.status_code == 200
    assert impl.await_args_list[0].kwargs["request_user"].is_probe is True
    assert impl.await_args_list[1].kwargs["request_user"].is_probe is False
    cap.assert_awaited_once()  # the cap check runs for the probe only


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/sessions"),
        ("GET", "/sessions"),
        ("GET", f"/sessions/{_PARAM_ID}"),
        ("PATCH", f"/sessions/{_PARAM_ID}"),
        ("POST", "/chat/stream"),
    ],
)
def test_probe_is_admitted_on_its_own_sessions_and_the_stream(method: str, path: str) -> None:
    """Probe is admitted on its own sessions and the stream."""
    request = MagicMock()
    request.method = method
    request.url.path = path
    _require_probe_route(request, "t")  # does not raise


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/sessions"),  # the gateway router, which shares the template /sessions
        ("DELETE", f"/sessions/{_PARAM_ID}"),
        ("GET", f"/sessions/{_PARAM_ID}/effort"),
        ("GET", "/chat"),
        ("POST", "/chat/"),
        ("POST", "/chat/stream/x"),
        ("GET", "/memory/query"),
    ],
)
def test_probe_is_refused_on_lookalike_paths(method: str, path: str) -> None:
    """Probe is refused on lookalike paths."""
    request = MagicMock()
    request.method = method
    request.url.path = path
    with pytest.raises(HTTPException) as exc:
        _require_probe_route(request, "t")
    assert exc.value.status_code == 403


# -- criterion 2: nothing in the request sets the marker --------------------------------


def test_no_request_field_or_header_sets_the_marker_on_chat() -> None:
    """No request field or header sets the marker on chat."""
    impl = AsyncMock(return_value={"session_id": "s", "response": "ok", "trace_id": "t"})
    with (
        patch.object(app_module, "_chat_impl", impl),
        patch.object(app_module, "_record_first_token", AsyncMock()),
        TestClient(_main_app(), raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/chat",
            params={"message": "hi", "probe_turn": "true", "is_probe": "true", "channel": "PROBE"},
            headers={**_email(_OWNER), "x-probe-turn": "1", "x-is-probe": "true"},
            data={"probe_turn": "true", "is_probe": "true"},
        )
    assert resp.status_code == 200
    assert impl.await_args is not None
    assert impl.await_args.kwargs["request_user"].is_probe is False


def test_no_request_field_or_header_sets_the_marker_on_chat_stream() -> None:
    """No request field or header sets the marker on chat stream."""
    registry = MagicMock()
    background = MagicMock(return_value=MagicMock())
    with (
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(app_module, "_process_chat_stream_background", background),
        patch.object(
            app_module,
            "_resolve_session_selection",
            AsyncMock(return_value=("sel", "default")),
        ),
        patch.object(app_module, "_resolve_session_effort", AsyncMock(return_value=("low", "x"))),
        patch.object(app_module, "_resolve_session_visibility", AsyncMock(return_value="private")),
        TestClient(_main_app(), raise_server_exceptions=False) as client,
    ):
        owner = client.post(
            "/chat/stream",
            data={
                "message": "hi",
                "session_id": str(uuid4()),
                "probe_turn": "true",
                "is_probe": "true",
            },
            params={"probe_turn": "true"},
            headers={**_email(_OWNER), "x-probe-turn": "1"},
        )
        assert owner.status_code == 200
        assert background.call_args.kwargs["probe_turn"] is False
        with patch.object(app_module, "refuse_when_probe_cap_spent", AsyncMock()):
            probe = client.post(
                "/chat/stream",
                data={"message": "hi2", "session_id": str(uuid4())},
                headers=_email(_PROBE),
            )
    assert probe.status_code == 200
    assert background.call_args.kwargs["probe_turn"] is True
