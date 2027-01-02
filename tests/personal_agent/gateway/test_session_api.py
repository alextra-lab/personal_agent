"""Tests for the gateway session API endpoints (FRE-206 + cross-user leak hotfix).

Uses FastAPI's TestClient with mocked SessionRepository. Each test attaches
the ``Cf-Access-Authenticated-User-Email`` header and patches
``_get_user_with_display_name`` so the endpoint's user-scoping helper
returns a stable mock user_id — closes the data leak in
``gateway/session_api.py`` where session data was unscoped.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.config import load_model_config, resolve_role_model_key
from personal_agent.gateway.app import create_gateway_router
from tests._helpers.inherit_binding import sub_agent_inherits_primary

_TEST_USER_ID = UUID("00000000-0000-0000-0000-000000000001")
_AUTH_HEADERS = {"Cf-Access-Authenticated-User-Email": "tester@example.com"}


@contextmanager
def _patched_user_resolver(user_id: UUID = _TEST_USER_ID) -> Any:
    """Patch the CF Access → user_id resolver to return a stable UUID."""
    with patch(
        "personal_agent.gateway.session_api._get_user_with_display_name",
        new_callable=AsyncMock,
        return_value=(user_id, None),
    ) as mock_resolver:
        yield mock_resolver


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session_model(
    session_id: str | None = None,
    mode: str = "NORMAL",
    channel: str = "CHAT",
    message_count: int = 2,
    messages: list[dict] | None = None,
    execution_profile: str = "local",
) -> Any:
    """Build a minimal mock SessionModel.

    Args:
        session_id: Optional UUID string; generated if not provided.
        mode: Session mode string.
        channel: Session channel string.
        message_count: Number of synthetic messages to generate when
            ``messages`` is not provided.
        messages: Explicit list of message dicts; overrides ``message_count``.
        execution_profile: Server-owned execution profile (ADR-0079).
    """
    sid = session_id or str(uuid4())
    session = MagicMock()
    session.session_id = sid
    session.created_at = datetime(2026, 1, 1, 10, 0, 0)
    session.last_active_at = datetime(2026, 1, 1, 10, 5, 0)
    session.mode = mode
    session.channel = channel
    session.execution_profile = execution_profile
    if messages is not None:
        session.messages = messages
    else:
        session.messages = [
            {"role": "user", "content": f"message {i}"} for i in range(message_count)
        ]
    return session


def _build_app_with_db_factory(mock_session: Any) -> FastAPI:
    """Build test app with a mock DB factory yielding mock_session."""
    app = FastAPI()
    app.include_router(create_gateway_router())
    app.state.knowledge_graph = None
    app.state.es_client = None

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _factory():
        yield mock_session

    app.state.db_session_factory = _factory
    return app


# ---------------------------------------------------------------------------
# GET /api/v1/sessions
# ---------------------------------------------------------------------------


def test_list_sessions_returns_list() -> None:
    """GET /sessions returns a list of session summaries."""
    db_session = AsyncMock()
    s1 = _make_session_model()
    s2 = _make_session_model()

    list_recent_mock = AsyncMock(return_value=[s1, s2])
    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                list_recent_mock,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions?limit=10", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) == 2
    assert "session_id" in data[0]
    assert "message_count" in data[0]
    assert "turn_count" in data[0]
    # Hotfix invariant: user_id MUST be threaded to the repository.
    list_recent_mock.assert_awaited_once()
    assert list_recent_mock.await_args.kwargs.get("user_id") == _TEST_USER_ID


def _get_sessions(query_string: str) -> tuple[Any, AsyncMock, AsyncMock]:
    """GET /sessions with ``query_string``; return the response and both repository mocks."""
    list_recent_mock = AsyncMock(return_value=[_make_session_model()])
    search_mock = AsyncMock(return_value=[_make_session_model(), _make_session_model()])
    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        for name, mock in (("list_recent", list_recent_mock), ("search", search_mock)):
            stack.enter_context(
                patch(
                    f"personal_agent.service.repositories.session_repository.SessionRepository.{name}",
                    mock,
                )
            )
        app = _build_app_with_db_factory(AsyncMock())
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions{query_string}", headers=_AUTH_HEADERS)
    return resp, list_recent_mock, search_mock


def test_list_sessions_with_q_searches_the_callers_sessions() -> None:
    """FRE-1746 AC-1/AC-2: ``q`` calls ``search`` scoped to the caller, with the stripped term."""
    resp, list_recent_mock, search_mock = _get_sessions("?limit=7&q=%20quokka%20")

    assert resp.status_code == 200
    assert len(resp.json()) == 2
    assert {"session_id", "message_count", "turn_count", "title"} <= resp.json()[0].keys()
    list_recent_mock.assert_not_awaited()
    search_mock.assert_awaited_once()
    assert search_mock.await_args.args == ("quokka", 7)
    assert search_mock.await_args.kwargs == {"user_id": _TEST_USER_ID}


@pytest.mark.parametrize("query_string", ["", "?q=", "?q=%20%20%09", "?limit=5&q="])
def test_list_sessions_with_blank_q_lists_recent(query_string: str) -> None:
    """FRE-1746 AC-3: a missing, empty or blank ``q`` is the unchanged recent list."""
    resp, list_recent_mock, search_mock = _get_sessions(query_string)

    assert resp.status_code == 200
    assert len(resp.json()) == 1
    search_mock.assert_not_awaited()
    list_recent_mock.assert_awaited_once()
    assert list_recent_mock.await_args.kwargs.get("user_id") == _TEST_USER_ID


def test_list_sessions_rejects_an_overlong_q() -> None:
    """FRE-1746: ``q`` over 200 characters is a 422, and no query runs."""
    resp, list_recent_mock, search_mock = _get_sessions(f"?q={'a' * 201}")

    assert resp.status_code == 422
    list_recent_mock.assert_not_awaited()
    search_mock.assert_not_awaited()


def test_list_sessions_401_without_cf_access_header() -> None:
    """GET /sessions returns 401 when the CF Access header is absent."""
    db_session = AsyncMock()
    app = _build_app_with_db_factory(db_session)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/sessions")
    assert resp.status_code == 401


def test_list_sessions_503_when_no_factory() -> None:
    """GET /sessions returns 503 when db_session_factory is not attached."""
    app = FastAPI()
    app.include_router(create_gateway_router())
    app.state.knowledge_graph = None
    app.state.es_client = None
    app.state.db_session_factory = None

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/v1/sessions")

    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# GET /api/v1/sessions/{session_id}
# ---------------------------------------------------------------------------


def test_get_session_found() -> None:
    """GET /sessions/{id} returns 200 with session dict, scoped by user_id."""
    db_session = AsyncMock()
    # FRE-426: get_session now sums api_costs via raw SQL — mock the cost query.
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid)

    get_mock = AsyncMock(return_value=session_model)
    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.get",
                get_mock,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data["session_id"] == sid
    assert data["mode"] == "NORMAL"
    get_mock.assert_awaited_once()
    assert get_mock.await_args.kwargs.get("user_id") == _TEST_USER_ID


def test_get_session_404_when_other_user_owns_it() -> None:
    """GET /sessions/{id} returns 404 (not 403) when another user owns the session.

    repo.get(uuid, user_id=X) returns None on ownership mismatch — endpoint
    must not confirm existence of other users' sessions.
    """
    db_session = AsyncMock()
    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.get",
                new_callable=AsyncMock,
                return_value=None,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get(f"/api/v1/sessions/{uuid4()}", headers=_AUTH_HEADERS)
    assert resp.status_code == 404


def test_get_session_not_found() -> None:
    """GET /sessions/{id} returns 404 when session does not exist."""
    db_session = AsyncMock()

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.get",
                new_callable=AsyncMock,
                return_value=None,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get(f"/api/v1/sessions/{uuid4()}", headers=_AUTH_HEADERS)

    assert resp.status_code == 404


def test_get_session_invalid_uuid() -> None:
    """GET /sessions/{id} returns 422 for non-UUID session_id."""
    db_session = AsyncMock()
    app = _build_app_with_db_factory(db_session)

    with _patched_user_resolver():
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/api/v1/sessions/not-a-valid-uuid", headers=_AUTH_HEADERS)

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /api/v1/sessions/{session_id}/messages
# ---------------------------------------------------------------------------


def test_get_session_messages_returns_messages() -> None:
    """GET /sessions/{id}/messages returns list of messages, scoped by user_id."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, message_count=3)

    get_mock = AsyncMock(return_value=session_model)
    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.get",
                get_mock,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/messages?limit=50", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) == 3
    assert data[0]["role"] == "user"
    get_mock.assert_awaited_once()
    assert get_mock.await_args.kwargs.get("user_id") == _TEST_USER_ID


def test_get_session_messages_limit_applied() -> None:
    """GET /sessions/{id}/messages respects the limit query param."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, message_count=10)

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.get",
                new_callable=AsyncMock,
                return_value=session_model,
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/messages?limit=3", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    assert len(resp.json()) == 3


def test_get_session_messages_401_without_cf_access_header() -> None:
    """GET /sessions/{id}/messages returns 401 when CF Access header missing."""
    db_session = AsyncMock()
    app = _build_app_with_db_factory(db_session)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/v1/sessions/{uuid4()}/messages")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Session title derivation
# ---------------------------------------------------------------------------


def test_list_sessions_includes_title() -> None:
    """GET /sessions includes a ``title`` derived from the first user message."""
    db_session = AsyncMock()
    session_model = _make_session_model(
        messages=[{"role": "user", "content": "Hello world this is a test message"}]
    )

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[session_model],
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["title"] == "Hello world this is a test message"


def test_list_sessions_truncates_title() -> None:
    """GET /sessions truncates titles longer than 60 chars with an ellipsis."""
    db_session = AsyncMock()
    long_content = "A" * 80  # 80 characters
    session_model = _make_session_model(messages=[{"role": "user", "content": long_content}])

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[session_model],
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    # 60 chars + the single '…' character = 61 characters total
    assert len(data[0]["title"]) == 61
    assert data[0]["title"].endswith("…")


# ---------------------------------------------------------------------------
# Title extraction on list-shaped content (ADR-0101 §2, FRE-726)
# ---------------------------------------------------------------------------


def test_extract_title_list_content_extracts_real_text_not_repr() -> None:
    """List-shaped first user message yields its text block, not a Python-repr string."""
    from personal_agent.gateway.session_api import _extract_title

    title = _extract_title(
        [{"role": "user", "content": [{"type": "text", "text": "What's in this diagram?"}]}]
    )
    assert title == "What's in this diagram?"
    assert title is not None
    assert "[{" not in title


def test_extract_title_image_only_first_message_falls_through_to_next_text() -> None:
    """An image-only first user turn is skipped in favor of the next textual user turn."""
    from personal_agent.gateway.session_api import _extract_title

    title = _extract_title(
        [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]},
            {"role": "user", "content": "actual question here"},
        ]
    )
    assert title == "actual question here"


def test_extract_title_image_only_history_returns_none() -> None:
    """A history with only image-only user turns yields None, not a repr-shaped title."""
    from personal_agent.gateway.session_api import _extract_title

    title = _extract_title(
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]
    )
    assert title is None


# ---------------------------------------------------------------------------
# Turn count (FRE-521)
# ---------------------------------------------------------------------------


def test_list_sessions_turn_count_counts_only_user_messages() -> None:
    """GET /sessions turn_count counts user-role messages only, not assistant/tool/system."""
    db_session = AsyncMock()
    session_model = _make_session_model(
        messages=[
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
            {"role": "user", "content": "What is Python?"},
            {"role": "tool", "content": "tool output"},
            {"role": "assistant", "content": "Python is a language"},
            {"role": "user", "content": "Thanks"},
        ]
    )

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[session_model],
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    # 3 user messages, 2 assistant, 1 tool — turn_count must be 3 only
    assert data[0]["turn_count"] == 3
    assert data[0]["message_count"] == 6


# ---------------------------------------------------------------------------
# Execution profile — retired (ADR-0121 T5, FRE-920). GET /sessions/{id} no
# longer surfaces execution_profile and PATCH /sessions/{id} (the profile
# pill mutator) is deleted; only the selection provenance check below remains.
# ---------------------------------------------------------------------------

_SESSION_GET = "personal_agent.service.repositories.session_repository.SessionRepository.get"


def test_get_session_stale_stored_key_provenance_is_default() -> None:
    """A stored key no longer in the catalog hydrates as the default with provenance=default.

    Provenance must not claim 'server-hydrated' when the guardrail dropped the
    stale key — the picker needs to know the selection was reset, not treat the
    default as the user's active choice.
    """
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value="retired_model_key")
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    body = resp.json()
    assert body["primary_selection"] == resolve_role_model_key("primary")  # fell back to default
    assert body["selection_provenance"] == "default"  # NOT 'server-hydrated'


# ---------------------------------------------------------------------------
# Model selection — GET field + PATCH selection write (ADR-0121 §4/§6 / FRE-917)
# ---------------------------------------------------------------------------

_SELECTION_GET = (
    "personal_agent.service.repositories.session_model_selection_repository."
    "SessionModelSelectionRepository.get"
)
_SELECTION_UPSERT = (
    "personal_agent.service.repositories.session_model_selection_repository."
    "SessionModelSelectionRepository.upsert"
)
_EMIT_SELECTION = "personal_agent.transport.agui.transport.emit_session_selection"


def test_get_session_stored_flash_next_selection_opens_on_the_bound_primary() -> None:
    """FRE-1970 AC-2: a session that stored the removed entry still opens, on the bound primary.

    The key is a literal: the entry left the catalog, and old session rows may still name it.
    """
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value="qwen3.8-flash-next")
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["primary_selection"] == resolve_role_model_key("primary")
    assert body["selection_provenance"] == "default"


@pytest.mark.parametrize("stored_key", ["qwen3.8-27b-ovh", "claude_sonnet_5_5", "claude_haiku"])
def test_get_session_stored_selection_of_a_model_removed_by_fre2049_opens_on_the_default(
    stored_key: str,
) -> None:
    """FRE-2049 AC-2: a session that stored one of the three removed models still opens.

    The keys are literals: the entries left the catalog, and old session rows still name them.
    """
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value=stored_key)
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["primary_selection"] == resolve_role_model_key("primary")
    assert body["selection_provenance"] == "default"


def test_get_session_includes_primary_selection_hydration() -> None:
    """GET /sessions/{id} surfaces the resolved primary selection + provenance."""
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value="claude_sonnet")
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["primary_selection"] == "claude_sonnet"
    assert body["selection_provenance"] == "server-hydrated"


def test_get_session_selection_defaults_when_no_row() -> None:
    """GET hydration falls to the primary default (provenance=default) with no stored row."""
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET, new_callable=AsyncMock, return_value=None))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    body = resp.json()
    assert body["primary_selection"] == resolve_role_model_key("primary")
    assert body["selection_provenance"] == "default"


# ---------------------------------------------------------------------------
# context_max reflects the session's actual selection, not the role default
# (FRE-943 — the meter reported 131K/Qwen for a session actually running
# 200K/Sonnet, because the old code resolved context_max off an in-turn-only
# ContextVar that this plain HTTP path never populates).
# ---------------------------------------------------------------------------


def test_get_session_context_max_reflects_session_selection() -> None:
    """GET /sessions/{id} reports the *selected* model's window, not the role default.

    Session has a stored ``claude_sonnet`` (200K) selection while the primary
    role's default is the local Qwen model (131K) — asserts against the
    session's real selection, failing on the pre-fix behaviour that always
    resolved off the (empty, on this HTTP path) in-turn ContextVar.
    """
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value="claude_sonnet")
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["primary_selection"] == "claude_sonnet"
    assert body["context_max"] == 200000


def test_get_session_context_max_defaults_when_no_selection() -> None:
    """A session with no stored selection still resolves context_max to the role default."""
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET, new_callable=AsyncMock, return_value=None))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    primary_key = resolve_role_model_key("primary")
    assert body["primary_selection"] == primary_key
    assert body["context_max"] == load_model_config().models[primary_key].context_length


def test_get_session_context_max_resolution_failure_surfaces_as_500() -> None:
    """An unresolvable selection 500s instead of silently reporting the configured fallback.

    FRE-943: the old resolver swallowed any failure into a debug log and
    returned ``settings.context_window_max_tokens`` — a plausible-looking
    wrong number that let this exact bug hide until a screenshot caught it.
    """
    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET, new_callable=AsyncMock, return_value="claude_sonnet")
        )
        stack.enter_context(
            patch(
                "personal_agent.config.model_loader.resolve_role_target",
                return_value=("claude_sonnet", None),
            )
        )
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 500
    # This test harness doesn't register the gateway's error-flattening handler
    # (that's wired in the production app factory — gateway/app.py), so
    # FastAPI's default nests our structured detail under "detail".
    assert resp.json()["detail"]["error"] == "context_max_unresolved"


def test_patch_selection_updates_and_emits() -> None:
    """PATCH .../selection persists an open-role selection (scoped) and emits STATE_DELTA."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid)
    get_mock = AsyncMock(return_value=session_model)

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, get_mock))
        upsert_mock = stack.enter_context(patch(_SELECTION_UPSERT, new_callable=AsyncMock))
        emit_mock = stack.enter_context(patch(_EMIT_SELECTION, new_callable=AsyncMock))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.patch(
                f"/api/v1/sessions/{sid}/selection",
                json={"role": "primary", "deployment_key": "claude_sonnet"},
                headers=_AUTH_HEADERS,
            )

    assert resp.status_code == 200
    # Ownership invariant: the session read MUST be scoped to the resolved user_id.
    assert get_mock.await_args.kwargs.get("user_id") == _TEST_USER_ID
    upsert_mock.assert_awaited_once()
    assert upsert_mock.await_args.kwargs.get("deployment_key") == "claude_sonnet"
    emit_mock.assert_awaited_once()


def test_patch_selection_pinned_role_422_before_storage() -> None:
    """AC-4b — a selection naming a pinned role is rejected 422 before any storage."""
    db_session = AsyncMock()
    sid = str(uuid4())

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        upsert_mock = stack.enter_context(patch(_SELECTION_UPSERT, new_callable=AsyncMock))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.patch(
                f"/api/v1/sessions/{sid}/selection",
                json={"role": "entity_extraction", "deployment_key": "claude_sonnet"},
                headers=_AUTH_HEADERS,
            )

    assert resp.status_code == 422
    upsert_mock.assert_not_awaited()  # nothing stored


@pytest.mark.parametrize("role", ["artifact_builder", "sub_agent"])
def test_patch_selection_open_role_no_turn_reads_422_before_storage(role: str) -> None:
    """FRE-1701 AC-3 — an open role whose selection no turn reads is rejected 422, nothing stored.

    The turn puts only ``primary`` into the per-turn selection (``service/app.py``), so a stored
    row for another role would show on ``/observe`` and change no turn.
    """
    db_session = AsyncMock()
    sid = str(uuid4())

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        upsert_mock = stack.enter_context(patch(_SELECTION_UPSERT, new_callable=AsyncMock))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.patch(
                f"/api/v1/sessions/{sid}/selection",
                json={"role": role, "deployment_key": "claude_sonnet"},
                headers=_AUTH_HEADERS,
            )

    assert resp.status_code == 422
    assert "no turn reads" in resp.json()["detail"]["message"]
    upsert_mock.assert_not_awaited()


def test_patch_selection_noncatalog_key_422_before_storage() -> None:
    """AC-4b — a non-catalog key for an open role is rejected 422 before any storage."""
    db_session = AsyncMock()
    sid = str(uuid4())

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        upsert_mock = stack.enter_context(patch(_SELECTION_UPSERT, new_callable=AsyncMock))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.patch(
                f"/api/v1/sessions/{sid}/selection",
                json={"role": "primary", "deployment_key": "no_such_model_xyz"},
                headers=_AUTH_HEADERS,
            )

    assert resp.status_code == 422
    upsert_mock.assert_not_awaited()


def test_patch_selection_404_when_other_user_owns_it() -> None:
    """AC-6d — a PATCH from a different user's token returns 404 and stores nothing."""
    db_session = AsyncMock()
    sid = str(uuid4())

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=None))
        upsert_mock = stack.enter_context(patch(_SELECTION_UPSERT, new_callable=AsyncMock))
        stack.enter_context(patch(_EMIT_SELECTION, new_callable=AsyncMock))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.patch(
                f"/api/v1/sessions/{sid}/selection",
                json={"role": "primary", "deployment_key": "claude_sonnet"},
                headers=_AUTH_HEADERS,
            )

    assert resp.status_code == 404
    upsert_mock.assert_not_awaited()  # stored value unchanged


# ---------------------------------------------------------------------------
# GET /api/v1/sessions/{id}/config — picker/observe-view read API (ADR-0121 §3, FRE-918)
# ---------------------------------------------------------------------------

# Every cloud-hosted primary candidate that stays selectable with slm_local down. FRE-1625
# added gpt-6-luna, gpt-6.1-sol and claude_haiku_5_5 (pickable, bound to no role); FRE-1631
# added claude_sonnet_5_5 the same way; FRE-2044 added claude_sonnet_5_6, claude_opus_5_6 and gpt-6.2-sol.
_CLOUD_PRIMARY_CANDIDATES = {
    "claude_sonnet",
    "claude_sonnet_5_5",
    "claude_sonnet_5_6",
    "claude_opus_5_6",
    "gpt-6.2-sol",
    "claude_haiku",
    "claude_haiku_5_5",
    "gpt-5.4-mini",
    "gpt-6-luna",
    "gpt-6.1-sol",
    "qwen3.8-27b-ovh",
}

_CHECK_ALL_PROVIDERS = "personal_agent.llm_client.provider_health.check_all_providers"
_CHECK_LOCAL_SERVED_IDS = "personal_agent.llm_client.provider_health.check_local_served_ids"
_SELECTION_GET_ALL = (
    "personal_agent.service.repositories.session_model_selection_repository."
    "SessionModelSelectionRepository.get_all"
)

_ALL_PROVIDERS_UP = {
    "slm_local": True,
    "ovh": True,
    "ovhcloud": True,
    "openai": True,
    "anthropic": True,
    "voyage": True,
}
_LOCAL_DOWN = {**_ALL_PROVIDERS_UP, "slm_local": False}
# Every id `config/models.yaml` declares under slm_local (FRE-1415) — used
# wherever a test wants "the local host genuinely serves everything", so the
# served-id dimension doesn't change tests that aren't about it.
_ALL_LOCAL_SERVED = {
    "slm_local": frozenset(
        {"unsloth/qwen3.6-35-A3B", "unsloth/qwen4-35b-a3b", "Qwen/Qwen3-Reranker-4B-mxfp8"}
    )
}


def _served_ids_patch(return_value: dict = _ALL_LOCAL_SERVED):
    """Patch check_local_served_ids — every _CHECK_ALL_PROVIDERS site needs this too."""
    return patch(_CHECK_LOCAL_SERVED_IDS, new_callable=AsyncMock, return_value=return_value)


def test_get_session_config_basic_shape() -> None:
    """GET /sessions/{id}/config returns every declared role and every provider."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == sid
    for role in (
        "primary",
        "artifact_builder",
        "sub_agent",
        "entity_extraction",
        "embedding",
        "reranker",
    ):
        assert role in body["roles"], role
    provider_keys = {p["key"] for p in body["providers"]}
    # FRE-1680: `scaleway` is declared in the catalog but absent from the mocked availability
    # map, so it lists as unavailable. Adding it to _ALL_PROVIDERS_UP would change every
    # other test's expected candidate set.
    # FRE-2047: the two `nextbit` providers are in the same case.
    assert provider_keys == set(_ALL_PROVIDERS_UP) | {"scaleway", "nextbit", "nextbit_general"}


def test_get_session_config_ac5_candidates_exclude_down_provider_both_directions() -> None:
    """AC-5 — primary's candidate list equals {kind=llm} minus the down provider's deployments."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_LOCAL_DOWN)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    candidates = {c["key"] for c in resp.json()["roles"]["primary"]["candidates"]}
    # qwen3.8-27b-ovh is the same Qwen the local seat serves, hosted by OVH — a
    # cloud provider, so a down slm_local does not remove it. That is the point of
    # the deployment: it stays selectable exactly when the local model cannot serve.
    assert candidates == _CLOUD_PRIMARY_CANDIDATES
    assert "qwen4-35b-a3b" not in candidates
    assert "embedding" not in candidates
    assert "reranker" not in candidates


@pytest.mark.parametrize(
    ("served_ids", "qwen4_offered"),
    [
        (frozenset({"unsloth/qwen4-35b-a3b"}), True),
        (frozenset({"Qwen/Qwen3-Reranker-4B-mxfp8"}), False),
    ],
)
def test_get_session_config_fre1415_single_model_host_hides_unloaded_local_deployments(
    served_ids: frozenset[str], qwen4_offered: bool
) -> None:
    """FRE-1415 AC-1/AC-3 — a reachable local host offers only the ids it serves.

    slm_local is reachable. When the host serves the id of ``qwen4-35b-a3b``, that deployment
    is a candidate (AC-1). When the host serves another id only, it is not (AC-1). Cloud
    candidates are untouched either way (AC-3).

    FRE-1970 removed ``qwen3.8-flash-next``, the entry that this test used for the served arm.
    The id-versus-key matching of two keys on one id lives on synthetically in
    ``tests/personal_agent/config/test_role_candidates.py``.
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")
    single_model_served = {"slm_local": served_ids}

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch(single_model_served))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    candidates = {c["key"] for c in resp.json()["roles"]["primary"]["candidates"]}
    # AC-1: a served id keeps its deployment a candidate; an unserved id removes it,
    # despite slm_local being reachable.
    assert ("qwen4-35b-a3b" in candidates) is qwen4_offered
    # FRE-1970 AC-1: the removed entry is never offered, whatever the host serves.
    assert "qwen3.8-flash-next" not in candidates
    # AC-3: cloud candidates are unaffected by the local served-id filter.
    assert {"claude_sonnet", "claude_haiku", "gpt-5.4-mini"} <= candidates


def test_get_session_config_fre1816_unlisted_cloud_entry_is_not_a_candidate() -> None:
    """FRE-1816 AC-2 — a cloud entry that its provider's read list lacks is not offered.

    The provider's list was read and holds ``gpt-6.1-sol`` only, so the other openai
    entries drop. A provider whose list was never read (anthropic) keeps all its entries.
    """
    from personal_agent.llm_client import offered_models

    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")
    offered_models.clear_offered_models()
    offered_models.record_cloud_list("openai", {"gpt-6.1-sol"})
    try:
        with ExitStack() as stack:
            stack.enter_context(_patched_user_resolver())
            stack.enter_context(
                patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model)
            )
            stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
            stack.enter_context(
                patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
            )
            stack.enter_context(_served_ids_patch())
            app = _build_app_with_db_factory(db_session)
            with TestClient(app, raise_server_exceptions=True) as client:
                resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)
    finally:
        offered_models.clear_offered_models()

    candidates = {c["key"] for c in resp.json()["roles"]["primary"]["candidates"]}
    assert "gpt-6.1-sol" in candidates
    assert not {"gpt-5.4-mini", "gpt-6-luna"} & candidates
    assert {"claude_sonnet", "claude_haiku"} <= candidates


def test_get_session_config_fre1415_served_ids_probe_failure_excludes_all_local() -> None:
    """FRE-1415 AC-5 — a served-ids probe failure (empty frozenset) excludes every local candidate.

    Never falls through to "everything available"; cloud candidates are unaffected.
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch({"slm_local": frozenset()}))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    candidates = {c["key"] for c in resp.json()["roles"]["primary"]["candidates"]}
    assert candidates == _CLOUD_PRIMARY_CANDIDATES


def test_get_session_config_pinned_role_has_no_candidates() -> None:
    """A pinned role never carries a candidates list at all (§6 structural half)."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    entity_extraction = resp.json()["roles"]["entity_extraction"]
    assert entity_extraction["open"] is False
    assert "candidates" not in entity_extraction


def test_get_session_config_ac9_slice_reports_stored_selection_not_raw_default() -> None:
    """AC-9 slice — a stored selection wins over the raw binding default in the payload."""
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(
                _SELECTION_GET_ALL,
                new_callable=AsyncMock,
                return_value={"primary": "claude_sonnet"},
            )
        )
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    primary = resp.json()["roles"]["primary"]
    assert primary["resolved"] == "claude_sonnet"  # NOT the raw default qwen4-35b-a3b
    assert primary["provenance"] == "server-hydrated"


def test_get_session_config_ignores_a_stored_row_that_no_turn_reads() -> None:
    """FRE-1701 AC-3 — a legacy stored artifact_builder row does not show as the session's choice.

    The turn reads only the ``primary`` selection, so the payload shows the binding default.
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")
    default = resolve_role_model_key("artifact_builder")
    # A stored key that is not the binding default, so that showing it would be visible.
    stored = "claude_sonnet" if default != "claude_sonnet" else "claude_haiku"

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(
                _SELECTION_GET_ALL,
                new_callable=AsyncMock,
                return_value={"primary": "claude_sonnet", "artifact_builder": stored},
            )
        )
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    builder = resp.json()["roles"]["artifact_builder"]
    assert builder["provenance"] == "default"
    assert builder["resolved"] == default
    assert builder["resolved"] != stored
    assert builder["candidates"]  # the DecisionCard still reads the builder candidates


def test_get_session_config_inherit_role_shows_the_sessions_stored_primary() -> None:
    """FRE-1702 AC-6 — a role bound to `inherit` shows the session's resolved primary.

    `resolve_inherited_deployment` reads the in-turn selection, which is empty in a config
    request, so sub_agent fell back to the primary's YAML default (qwen3.8-flash-next).
    Turns were never affected. The payload must match what a turn would run.
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(
                _SELECTION_GET_ALL,
                new_callable=AsyncMock,
                return_value={"primary": "glm-5.3-scaleway"},
            )
        )
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        # FRE-2028: the real file binds sub_agent to Qwen4. This test states the `inherit` shape.
        stack.enter_context(sub_agent_inherits_primary())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    roles = resp.json()["roles"]
    assert roles["primary"]["resolved"] == "glm-5.3-scaleway"
    assert roles["sub_agent"]["resolved"] == "glm-5.3-scaleway"  # NOT qwen4-35b-a3b
    assert roles["sub_agent"]["provenance"] == "server-hydrated"


def test_get_session_config_no_selection_row_falls_back_to_binding_default() -> None:
    """ADR-0121 T5 (FRE-920): a row-less session falls back to the plain binding
    default for every role — the profile bridge FRE-918 relied on is retired,
    since legacy POST /chat now always writes a selection-store row itself
    (closing the gap the bridge used to paper over).
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="cloud")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    roles = resp.json()["roles"]
    assert roles["primary"]["resolved"] == resolve_role_model_key("primary")
    assert roles["artifact_builder"]["resolved"] == resolve_role_model_key("artifact_builder")
    # FRE-2028: sub_agent binds its own deployment, so the default is that binding's
    assert roles["sub_agent"]["resolved"] == resolve_role_model_key("sub_agent")


def test_get_session_config_selection_store_failure_logs_trace_id() -> None:
    """A selection-store read failure logs trace_id (ADR-0074) and degrades gracefully.

    Regression test for a finding from the code-review workflow: extracting the
    hydration logic into a shared helper dropped trace_id from this warning,
    breaking incident correlation across every role on this endpoint.
    """
    import structlog.testing

    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(
            patch(_SELECTION_GET_ALL, new_callable=AsyncMock, side_effect=RuntimeError("boom"))
        )
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with structlog.testing.capture_logs() as captured:
            with TestClient(app, raise_server_exceptions=True) as client:
                resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    assert resp.status_code == 200  # degrades to binding defaults, never 500s
    failure_log = next(e for e in captured if e.get("event") == "selection_store_hydration_failed")
    assert failure_log.get("trace_id")


def test_get_session_config_404_when_other_user_owns_it() -> None:
    """GET /sessions/{id}/config returns 404 (not 403) when another user owns the session."""
    db_session = AsyncMock()
    sid = str(uuid4())

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=None))
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get(f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS)

    assert resp.status_code == 404


def test_get_session_config_invalid_uuid_422() -> None:
    """GET /sessions/{id}/config returns 422 for a non-UUID session_id."""
    db_session = AsyncMock()
    app = _build_app_with_db_factory(db_session)

    with _patched_user_resolver():
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.get("/api/v1/sessions/not-a-uuid/config", headers=_AUTH_HEADERS)

    assert resp.status_code == 422


def test_get_session_config_401_without_cf_access_header() -> None:
    """GET /sessions/{id}/config returns 401 when the CF Access header is absent."""
    db_session = AsyncMock()
    sid = str(uuid4())
    app = _build_app_with_db_factory(db_session)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/v1/sessions/{sid}/config")

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/config — sessionless picker/observe-view read API (FRE-938)
# ---------------------------------------------------------------------------


def test_get_config_returns_resolved_default_for_every_role() -> None:
    """The sessionless config resolves a default deployment for every role.

    Open and pinned alike — AC-1. Before FRE-938 this endpoint omitted
    `resolved`/`provenance` entirely, which is what drove the Observe page's
    em-dash-for-every-role bug.
    """
    with (
        patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP),
        _served_ids_patch(),
    ):
        app = FastAPI()
        app.include_router(create_gateway_router())
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/config", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    roles = resp.json()["roles"]
    assert roles  # the catalog declares at least one role
    for role, entry in roles.items():
        assert "resolved" in entry, role
        assert entry["provenance"] == "default", role
    # At least one pinned role is covered (not silently skipped).
    assert any(not entry["open"] for entry in roles.values())


def test_get_config_resolved_matches_session_scoped_no_selection_default() -> None:
    """AC-2 — the two endpoints must not disagree about what the default is.

    Compares `GET /api/v1/config`'s per-role `resolved` value against
    `GET /sessions/{id}/config`'s value for a session with an empty selection
    store, for every declared role. Both route through the same pure helper
    (`_resolve_role_binding(role, config, None)`), so this holds by
    construction rather than coincidence — this test is the proof.
    """
    db_session = AsyncMock()
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        with TestClient(app, raise_server_exceptions=True) as client:
            sessionless_resp = client.get("/api/v1/config", headers=_AUTH_HEADERS)
            session_scoped_resp = client.get(
                f"/api/v1/sessions/{sid}/config", headers=_AUTH_HEADERS
            )

    sessionless_roles = sessionless_resp.json()["roles"]
    session_scoped_roles = session_scoped_resp.json()["roles"]
    assert sessionless_roles.keys() == session_scoped_roles.keys()
    for role in sessionless_roles:
        assert sessionless_roles[role]["resolved"] == session_scoped_roles[role]["resolved"], role
        assert sessionless_roles[role]["provenance"] == "default", role
        assert session_scoped_roles[role]["provenance"] == "default", role


# ---------------------------------------------------------------------------
# Session label + digest surfacing (ADR-0124 Phase 1, FRE-948)
# ---------------------------------------------------------------------------


def test_list_sessions_includes_label_and_digest_when_graph_has_them() -> None:
    """GET /sessions includes session_label/session_digest for sessions the graph has them for."""
    from personal_agent.memory.session_digest import SessionDigestView

    db_session = AsyncMock()
    sid_with_digest = str(uuid4())
    sid_without = str(uuid4())
    s1 = _make_session_model(session_id=sid_with_digest)
    s2 = _make_session_model(session_id=sid_without)

    mock_kg = AsyncMock()
    mock_kg.get_session_digest_views = AsyncMock(
        return_value={
            sid_with_digest: SessionDigestView(
                label="A generated label", digest_text="Established: \n- a fact"
            )
        }
    )

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[s1, s2],
            )
        )
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = mock_kg
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = {row["session_id"]: row for row in resp.json()}
    assert data[sid_with_digest]["session_label"] == "A generated label"
    assert data[sid_with_digest]["session_digest"] == "Established: \n- a fact"
    assert data[sid_without]["session_label"] is None
    assert data[sid_without]["session_digest"] is None


def test_list_sessions_no_digest_yet_renders_without_error() -> None:
    """A knowledge_graph present but with nothing generated yet degrades to None, not an error."""
    db_session = AsyncMock()
    s1 = _make_session_model()

    mock_kg = AsyncMock()
    mock_kg.get_session_digest_views = AsyncMock(return_value={})

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[s1],
            )
        )
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = mock_kg
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["session_label"] is None
    assert data[0]["session_digest"] is None


def test_list_sessions_knowledge_graph_none_skips_enrichment() -> None:
    """app.state.knowledge_graph is None (today's default) — unchanged 200, both fields None.

    Regression guard: every pre-existing test in this file builds the app with
    ``_build_app_with_db_factory``, which sets ``knowledge_graph = None`` — this
    proves that default keeps working after Phase 1's enrichment was wired in.
    """
    db_session = AsyncMock()
    s1 = _make_session_model()

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[s1],
            )
        )
        app = _build_app_with_db_factory(db_session)
        assert app.state.knowledge_graph is None
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["session_label"] is None
    assert data[0]["session_digest"] is None


def test_list_sessions_digest_hydration_failure_logs_trace_id_and_degrades() -> None:
    """A graph read failure degrades to no label/digest, logs trace_id, and stays 200."""
    import structlog.testing

    db_session = AsyncMock()
    s1 = _make_session_model()

    mock_kg = AsyncMock()
    mock_kg.get_session_digest_views = AsyncMock(side_effect=RuntimeError("boom"))

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[s1],
            )
        )
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = mock_kg
        with structlog.testing.capture_logs() as captured:
            with TestClient(app, raise_server_exceptions=True) as client:
                resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["session_label"] is None
    failure_log = next(
        e for e in captured if e.get("event") == "session_digest_view_hydration_failed"
    )
    assert failure_log.get("trace_id")


def test_list_sessions_digest_hydration_times_out_and_degrades() -> None:
    """A hung graph read degrades to no label/digest within the hydration timeout, not a hang."""
    import asyncio

    db_session = AsyncMock()
    s1 = _make_session_model()

    async def _hang(*_args: object, **_kwargs: object) -> dict[str, object]:
        await asyncio.sleep(10)
        return {}

    mock_kg = AsyncMock()
    mock_kg.get_session_digest_views = _hang

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(
            patch(
                "personal_agent.service.repositories.session_repository.SessionRepository.list_recent",
                new_callable=AsyncMock,
                return_value=[s1],
            )
        )
        stack.enter_context(
            patch("personal_agent.gateway.session_api._DIGEST_HYDRATION_TIMEOUT_SECONDS", 0.05)
        )
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = mock_kg
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get("/api/v1/sessions", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["session_label"] is None


def test_get_session_includes_label_and_digest_when_graph_has_them() -> None:
    """GET /sessions/{id} also enriches (Step 4 fold-in: same helper as list_sessions)."""
    from personal_agent.memory.session_digest import SessionDigestView

    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    mock_kg = AsyncMock()
    mock_kg.get_session_digest_views = AsyncMock(
        return_value={sid: SessionDigestView(label="A label", digest_text="Decisions: \n- x")}
    )

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = mock_kg
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_label"] == "A label"
    assert body["session_digest"] == "Decisions: \n- x"


def test_get_session_adapter_delegation_is_real() -> None:
    """Exercises the real _KnowledgeGraphAdapter.get_session_digest_views delegation.

    Every other test here mocks app.state.knowledge_graph directly (a mock standing
    in for the whole adapter). This test instead wires a real
    _KnowledgeGraphAdapter around a stub MemoryService, so the adapter's own
    delegating method is what actually runs.
    """
    from personal_agent.gateway.app import _KnowledgeGraphAdapter
    from personal_agent.memory.session_digest import SessionDigestView

    db_session = AsyncMock()
    db_session.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=0.0)))
    sid = str(uuid4())
    session_model = _make_session_model(session_id=sid, execution_profile="local")

    fake_memory_service = AsyncMock()
    fake_memory_service.get_session_digest_views = AsyncMock(
        return_value={sid: SessionDigestView(label="Adapter label", digest_text=None)}
    )
    real_adapter = _KnowledgeGraphAdapter(fake_memory_service)

    with ExitStack() as stack:
        stack.enter_context(_patched_user_resolver())
        stack.enter_context(patch(_SESSION_GET, new_callable=AsyncMock, return_value=session_model))
        stack.enter_context(patch(_SELECTION_GET_ALL, new_callable=AsyncMock, return_value={}))
        stack.enter_context(
            patch(_CHECK_ALL_PROVIDERS, new_callable=AsyncMock, return_value=_ALL_PROVIDERS_UP)
        )
        stack.enter_context(_served_ids_patch())
        app = _build_app_with_db_factory(db_session)
        app.state.knowledge_graph = real_adapter
        with TestClient(app, raise_server_exceptions=True) as client:
            resp = client.get(f"/api/v1/sessions/{sid}", headers=_AUTH_HEADERS)

    assert resp.status_code == 200
    assert resp.json()["session_label"] == "Adapter label"
    fake_memory_service.get_session_digest_views.assert_awaited_once()
