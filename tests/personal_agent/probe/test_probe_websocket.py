"""FRE-1887: the probe identity receives its own answers over the WebSocket.

``/chat/stream`` only starts a turn. The answer comes over ``/ws/{session_id}``, after
``POST /api/ws-ticket``. The probe may mint a ticket for its own session and use it there, and
for nothing else.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.config import settings
from personal_agent.service import app as app_module
from personal_agent.service import ws_ticket
from personal_agent.service.auth import RequestUser
from personal_agent.service.database import get_db_session
from personal_agent.transport.agui import ws_endpoint

_PROBE = "probe@example.invalid"
_OWNER = "owner@example.invalid"
_PROBE_ID = uuid4()
_OWNER_ID = uuid4()
_OWNER_SESSION = uuid4()
_PROBE_SESSION = uuid4()


@pytest.fixture(autouse=True)
def _posture(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Posture."""
    monkeypatch.setattr(settings, "agent_owner_email", _OWNER)
    monkeypatch.setattr(settings, "probe_user_email", _PROBE)
    ws_ticket._pending_tickets.clear()
    yield
    ws_ticket._pending_tickets.clear()


class _Repo:
    """Session repository stand-in: each session belongs to one user."""

    owners = {_OWNER_SESSION: _OWNER_ID, _PROBE_SESSION: _PROBE_ID}

    def __init__(self, db: Any) -> None:
        """Init."""
        pass

    async def get(self, session_id: UUID, *, user_id: UUID) -> Any:
        """Get."""
        return object() if self.owners.get(session_id) == user_id else None


def _client() -> TestClient:
    """Client."""
    app = FastAPI()
    for route in app_module.app.routes:
        app.router.routes.append(route)

    async def _db() -> Any:
        """Db."""
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = _db
    return TestClient(app, raise_server_exceptions=False)


def _mint(email: str, user_id: UUID, session_id: UUID) -> Any:
    """Mint."""
    with (
        patch(
            "personal_agent.service.auth._get_user_with_display_name",
            new_callable=AsyncMock,
            return_value=(user_id, None),
        ),
        patch("personal_agent.service.auth._get_db_session") as db,
        patch.object(app_module, "SessionRepository", _Repo),
        patch.object(settings, "gateway_auth_enabled", False),
    ):
        db.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        db.return_value.__aexit__ = AsyncMock(return_value=False)
        with _client() as client:
            return client.post(
                "/api/ws-ticket",
                headers={"cf-access-authenticated-user-email": email},
                json={"session_id": str(session_id)},
            )


def test_the_probe_gets_a_ticket_for_its_own_session() -> None:
    """The probe gets a ticket for its own session."""
    resp = _mint(_PROBE, _PROBE_ID, _PROBE_SESSION)
    assert resp.status_code == 200
    assert resp.json()["ticket"]


def test_the_probe_gets_404_for_a_session_of_another_user() -> None:
    """The probe gets 404 for a session of another user."""
    resp = _mint(_PROBE, _PROBE_ID, _OWNER_SESSION)
    assert resp.status_code == 404
    assert ws_ticket._pending_tickets == {}


def test_the_owner_still_gets_a_ticket_and_the_probe_session_is_not_the_owners() -> None:
    """The owner still gets a ticket and the probe session is not the owners."""
    assert _mint(_OWNER, _OWNER_ID, _OWNER_SESSION).status_code == 200
    assert _mint(_OWNER, _OWNER_ID, _PROBE_SESSION).status_code == 404


def _ws(ticket: str) -> Any:
    """Ws."""
    return SimpleNamespace(query_params={"ticket": ticket})


@pytest.mark.asyncio
async def test_a_probe_ticket_is_accepted_on_its_own_session_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe ticket is accepted on its own session only."""
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    probe = RequestUser(user_id=_PROBE_ID, email=_PROBE)
    on_b = ws_ticket.mint_ws_ticket(probe, _PROBE_SESSION)
    # The ticket for session A is refused on /ws/B, and it is spent by the attempt.
    assert await ws_endpoint._authenticate_ws(_ws(on_b), str(_OWNER_SESSION)) is None
    assert await ws_endpoint._authenticate_ws(_ws(on_b), str(_PROBE_SESSION)) is None
    # A fresh ticket for the right session admits the probe, once.
    ticket = ws_ticket.mint_ws_ticket(probe, _PROBE_SESSION)
    user = await ws_endpoint._authenticate_ws(_ws(ticket), str(_PROBE_SESSION))
    assert user is not None and user.is_probe
    assert await ws_endpoint._authenticate_ws(_ws(ticket), str(_PROBE_SESSION)) is None


def _conn(session_id: UUID, email: str, user_id: UUID) -> Any:
    """Conn."""
    return ws_endpoint._ConnectionState(
        websocket=MagicMock(),
        user=RequestUser(user_id=user_id, email=email),
        session_id=str(session_id),
        outbound_queue=asyncio.Queue(),
    )


def test_an_answer_on_the_socket_of_one_session_resolves_no_waiter_of_another() -> None:
    """Approval and constraint answers are looked up by the socket's own session."""
    approval = ws_endpoint._ApprovalWaiter(event=asyncio.Event(), payload={})
    ws_endpoint._session_approval_waiters[str(_OWNER_SESSION)] = {"r1": approval}
    try:
        probe_conn = _conn(_PROBE_SESSION, _PROBE, _PROBE_ID)
        ws_endpoint._resolve_waiter(probe_conn, "r1", {"decision": "allow"})
        assert not approval.event.is_set()
        # Seeded negative: the owner's own socket does resolve it.
        ws_endpoint._resolve_waiter(_conn(_OWNER_SESSION, _OWNER, _OWNER_ID), "r1", {"d": 1})
        assert approval.event.is_set()
    finally:
        ws_endpoint._session_approval_waiters.pop(str(_OWNER_SESSION), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("email", "acted"), [(_PROBE, False), (_OWNER, True)])
async def test_a_dev_job_budget_decision_is_refused_for_the_probe(email: str, acted: bool) -> None:
    """The budget answer of a dev-agent job is an owner control. A probe has none."""
    answer = AsyncMock(return_value=SimpleNamespace())
    conn = _conn(_PROBE_SESSION, email, _PROBE_ID)
    msg = {"job_id": str(uuid4()), "step": 1, "decision": "extend"}
    with (
        patch("personal_agent.dev_agent.gateway.running_pool", return_value=MagicMock()),
        patch("personal_agent.dev_agent.budget.answer_step", answer),
        patch.object(ws_endpoint, "_send_current_card", AsyncMock()),
    ):
        await ws_endpoint.handle_budget_decision(conn, msg)
    assert answer.await_count == (1 if acted else 0)
