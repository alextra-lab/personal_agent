"""FRE-2034 — the Stop of an earlier turn is cleared when a request is accepted, not at the executor.

The executor used to clear the flag when its state machine started. That deleted each Stop that
came after the send. Now the endpoint clears the old Stop when it accepts the request (and the
queue clears it when it starts a turn), so a later Stop stays until the turn reads it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from personal_agent.service import app as app_module
from personal_agent.service import queued_messages as queue
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.transport.agui import turn_hold, ws_endpoint

_USER = RequestUser(user_id=UUID("1f7cc4bc-3f83-4f21-88e5-96b4b08b116a"), email="o@example.test")
_OTHER = UUID("2a8dd5cd-4a94-4f32-99f6-a7c5c19c227b")
_MSG = "0f6c1d6e-6a52-4a7d-8a52-6e2a1d0a7c11"


def _client() -> TestClient:
    return TestClient(app_module.app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    queue._open_marks.clear()
    turn_hold._stopped_ids.clear()
    turn_hold._stopped_at.clear()
    ws_endpoint._session_cancel_events.clear()
    yield
    queue._open_marks.clear()
    turn_hold._stopped_ids.clear()
    turn_hold._stopped_at.clear()
    ws_endpoint._session_cancel_events.clear()
    for key in list(ws_endpoint._active_connections):
        ws_endpoint._active_connections.pop(key, None)


@pytest.fixture
def stream_stubs() -> Iterator[dict[str, Any]]:
    """Stub everything behind the guard of /chat/stream and record what the spawn saw."""
    session_holder: dict[str, str] = {}
    seen: dict[str, Any] = {"spawned": [], "flag_at_spawn": []}
    registry = MagicMock()

    def _spawn(coro: Any, *, trace_id: str, session_id: str) -> None:
        coro.close()
        session_holder["sid"] = session_id
        seen["spawned"].append(trace_id)
        # What a turn would read when it starts: the Stop flag at the moment of the spawn.
        seen["flag_at_spawn"].append(ws_endpoint.is_cancel_requested(session_id))
        registry.live.add(trace_id)

    registry.live = set()
    registry.spawn = _spawn
    registry.get = lambda trace_id: trace_id if trace_id in registry.live else None
    dedup = MagicMock()
    dedup.check_and_record.return_value = SimpleNamespace(is_duplicate=False)
    app_module.app.dependency_overrides[get_request_user] = lambda: _USER
    with (
        patch.object(app_module, "get_request_task_registry", return_value=registry),
        patch.object(queue, "get_request_task_registry", return_value=registry),
        patch.object(app_module, "get_deduplicator", return_value=dedup),
        patch.object(
            app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
        ),
        patch.object(
            app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
        ),
        patch.object(app_module, "_resolve_session_visibility", AsyncMock(return_value="private")),
    ):
        yield {**seen, "dedup": dedup, "registry": registry}
    app_module.app.dependency_overrides.pop(get_request_user, None)


def _connect(session_id: str) -> None:
    """A session that has connected: the real connect handler registers the event and the object."""
    ws_endpoint._active_connections[session_id] = ws_endpoint._ConnectionState(
        websocket=MagicMock(),
        user=_USER,
        session_id=session_id,
        outbound_queue=asyncio.Queue(),
    )
    ws_endpoint._get_or_create_cancel_event(session_id)


async def _stop(session_id: str, client_msg_id: str | None = None) -> None:
    """Deliver a USER_CANCEL through the real receiver."""
    import json

    from starlette.websockets import WebSocketDisconnect

    frames = [
        json.dumps(
            {"type": "USER_CANCEL", **({"client_msg_id": client_msg_id} if client_msg_id else {})}
        )
    ]

    class _Ws:
        async def receive_text(self) -> str:
            if not frames:
                raise WebSocketDisconnect()
            return frames.pop(0)

    conn = ws_endpoint._active_connections[session_id]
    conn.websocket = _Ws()  # type: ignore[assignment]
    with patch.object(ws_endpoint, "session_has_live_turn", return_value=True):
        await ws_endpoint._receiver(conn)


def _post(session_id: str, client_msg_id: str | None = None) -> int:
    data = {"message": "hello", "session_id": session_id}
    if client_msg_id:
        data["client_msg_id"] = client_msg_id
    return _client().post("/chat/stream", data=data).status_code


# ── Criterion 4: the Stop of an earlier turn does not stop the next turn ────


@pytest.mark.asyncio
async def test_a_stop_before_the_request_is_accepted_does_not_stop_this_turn(
    stream_stubs: dict[str, Any],
) -> None:
    """The old Stop is cleared at acceptance, so the new turn starts with no Stop."""
    sid = str(uuid4())
    _connect(sid)
    await _stop(sid)  # a Stop of the turn before
    assert ws_endpoint.is_cancel_requested(sid)

    assert await asyncio.to_thread(_post, sid) == 200

    assert stream_stubs["flag_at_spawn"] == [False]
    assert not ws_endpoint.is_cancel_requested(sid)


@pytest.mark.asyncio
async def test_a_stop_after_the_request_is_accepted_stays_until_the_turn_reads_it(
    stream_stubs: dict[str, Any],
) -> None:
    """Criterion 1: the turn has been accepted and has not started. Nothing clears the Stop."""
    sid = str(uuid4())
    _connect(sid)
    assert await asyncio.to_thread(_post, sid) == 200

    await _stop(sid)

    assert ws_endpoint.is_cancel_requested(sid)
    assert turn_hold.stopped_since(sid, 0.0)


# ── Criterion 2: a Stop with the id of a message that arrives later ─────────


@pytest.mark.asyncio
async def test_a_request_with_a_stopped_id_is_cancelled_after_it_is_spawned(
    stream_stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn is spawned, so that one path ends it. The Stop is set after the spawn.

    The Stop is set again after the spawn, so that the turn reads it at its first checkpoint, and
    the stamp that decides about the waiting messages (FRE-1997) is newer than the turn's start.
    """
    # A clock that the test moves, so that the stamp of the Stop before the request and the stamp
    # that the service sets after the spawn cannot be equal by chance.
    now = {"t": 100.0}
    monkeypatch.setattr(turn_hold, "_now", lambda: now["t"])
    sid = str(uuid4())
    _connect(sid)
    await _stop(sid, _MSG)
    stamp_before = turn_hold._stopped_at[sid]
    assert stamp_before == 100.0
    now["t"] = 200.0  # the request arrives later

    assert await asyncio.to_thread(_post, sid, _MSG) == 200

    assert stream_stubs["flag_at_spawn"] == [False]  # cleared at acceptance, set after the spawn
    assert ws_endpoint.is_cancel_requested(sid)
    # Without `note_stop` after the spawn the stamp stays at 100, older than the start of the turn.
    assert turn_hold._stopped_at[sid] > stamp_before
    assert turn_hold._stopped_at[sid] == 200.0
    assert len(stream_stubs["spawned"]) == 1


@pytest.mark.asyncio
async def test_a_stopped_id_of_another_user_does_not_stop_the_request(
    stream_stubs: dict[str, Any],
) -> None:
    """Test a stopped id of another user does not stop the request."""
    sid = str(uuid4())
    _connect(sid)
    turn_hold.note_stopped_message(_OTHER, sid, _MSG)

    assert await asyncio.to_thread(_post, sid, _MSG) == 200

    assert not ws_endpoint.is_cancel_requested(sid)


@pytest.mark.asyncio
async def test_a_request_with_another_id_is_not_stopped(stream_stubs: dict[str, Any]) -> None:
    """Test a request with another id is not stopped."""
    sid = str(uuid4())
    _connect(sid)
    await _stop(sid, _MSG)

    assert await asyncio.to_thread(_post, sid, "another-id") == 200

    assert not ws_endpoint.is_cancel_requested(sid)


# ── Criterion 4 for a queued turn ───────────────────────────────────────────


def _batch() -> list[queue.QueuedMessage]:
    from datetime import datetime, timezone

    return [
        queue.QueuedMessage(
            id=str(uuid4()),
            seq=1,
            client_msg_id="c1",
            content="a",
            attachments=(),
            state="waiting",
            created_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
        )
    ]


@pytest.mark.asyncio
async def test_a_queued_turn_starts_with_no_stop_of_the_turn_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test a queued turn starts with no stop of the turn before."""
    sid = str(uuid4())
    _connect(sid)
    await _stop(sid)  # a Stop of the turn that ended
    flag_at_spawn: list[bool] = []

    async def claim(_s: UUID, _u: UUID, _t: str) -> list[queue.QueuedMessage]:
        return _batch()

    registry = MagicMock()

    def _spawn(coro: Any, **_k: Any) -> None:
        coro.close()
        flag_at_spawn.append(ws_endpoint.is_cancel_requested(sid))

    registry.spawn = _spawn
    monkeypatch.setattr(app_module, "claim_waiting", claim)
    monkeypatch.setattr(app_module, "get_request_task_registry", lambda: registry)
    monkeypatch.setattr(
        app_module, "_resolve_session_selection", AsyncMock(return_value=("sel", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_effort", AsyncMock(return_value=("medium", "default"))
    )
    monkeypatch.setattr(
        app_module, "_resolve_session_visibility", AsyncMock(return_value="private")
    )
    launch = queue.TurnLaunch(
        session_id=sid,
        user_id=_USER.user_id,
        user_email=_USER.email,
        user_display_name=None,
        probe_turn=False,
        client_timezone=None,
    )

    assert await app_module._start_queued_turn(replace(launch)) is not None

    assert flag_at_spawn == [False]
    assert not ws_endpoint.is_cancel_requested(sid)
