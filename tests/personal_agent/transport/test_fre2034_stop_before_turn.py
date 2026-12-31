"""FRE-2034 — a Stop must reach the turn that the owner meant, also when it comes early.

The transport side: the Stop flag belongs to the session (a reconnect must not lose it), the ids
of stopped messages are remembered with a bound in time and number and belong to the user, and a
Stop that finds no turn gets an answer.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from starlette.websockets import WebSocketDisconnect

from personal_agent.service.auth import RequestUser
from personal_agent.transport.agui import turn_hold, ws_endpoint

_SESSION = "7b6d5a3e-1c0f-4a43-9d58-0f4a4e3c1b10"
_USER = UUID("1f7cc4bc-3f83-4f21-88e5-96b4b08b116a")
_OTHER_USER = UUID("2a8dd5cd-4a94-4f32-99f6-a7c5c19c227b")
_MSG = "0f6c1d6e-6a52-4a7d-8a52-6e2a1d0a7c11"


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    for target in (turn_hold._stopped_ids, ws_endpoint._session_cancel_events):
        target.clear()
    ws_endpoint._active_connections.pop(_SESSION, None)
    yield
    for target in (turn_hold._stopped_ids, ws_endpoint._session_cancel_events):
        target.clear()
    ws_endpoint._active_connections.pop(_SESSION, None)


class _Clock:
    """A clock that the test moves."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Clock."""
    fake = _Clock()
    monkeypatch.setattr(turn_hold, "_clock", fake)
    return fake


# ── The remembered ids of stopped messages ───────────────────────────────────


def test_a_stopped_id_is_remembered_for_its_user_and_session() -> None:
    """Test a stopped id is remembered for its user and session."""
    turn_hold.note_stopped_message(_USER, _SESSION, _MSG)
    assert turn_hold.is_message_stopped(_USER, _SESSION, _MSG)


def test_a_stopped_id_does_not_match_another_user_or_another_session_or_another_id() -> None:
    """Test a stopped id does not match another user or another session or another id."""
    turn_hold.note_stopped_message(_USER, _SESSION, _MSG)
    assert not turn_hold.is_message_stopped(_OTHER_USER, _SESSION, _MSG)
    assert not turn_hold.is_message_stopped(_USER, "another-session", _MSG)
    assert not turn_hold.is_message_stopped(_USER, _SESSION, "another-id")
    assert not turn_hold.is_message_stopped(_USER, _SESSION, None)


def test_a_stopped_id_is_forgotten_after_its_time(clock: _Clock) -> None:
    """Test a stopped id is forgotten after its time."""
    turn_hold.note_stopped_message(_USER, _SESSION, _MSG)
    clock.now += turn_hold.STOPPED_ID_TTL_SECONDS - 1
    assert turn_hold.is_message_stopped(_USER, _SESSION, _MSG)
    clock.now += 2
    assert not turn_hold.is_message_stopped(_USER, _SESSION, _MSG)


def test_a_session_keeps_a_bounded_number_of_ids_and_drops_the_oldest(clock: _Clock) -> None:
    """Test a session keeps a bounded number of ids and drops the oldest."""
    ids = [f"id-{n}" for n in range(turn_hold.STOPPED_IDS_PER_SESSION + 3)]
    for one in ids:
        turn_hold.note_stopped_message(_USER, _SESSION, one)
        clock.now += 0.001
    kept = [one for one in ids if turn_hold.is_message_stopped(_USER, _SESSION, one)]
    assert kept == ids[3:]


def test_the_number_of_remembered_sessions_is_bounded() -> None:
    """Test the number of remembered sessions is bounded."""
    for n in range(turn_hold.STOPPED_SESSIONS_MAX + 5):
        turn_hold.note_stopped_message(_USER, f"session-{n}", _MSG)
    assert len(turn_hold._stopped_ids) == turn_hold.STOPPED_SESSIONS_MAX
    assert not turn_hold.is_message_stopped(_USER, "session-0", _MSG)
    assert turn_hold.is_message_stopped(
        _USER, f"session-{turn_hold.STOPPED_SESSIONS_MAX + 4}", _MSG
    )


@pytest.mark.parametrize("bad", [None, 7, "", "x" * 200, "has\nnewline", {"a": 1}, ["a"]])
def test_an_id_that_is_not_a_short_printable_string_is_not_remembered(bad: Any) -> None:
    """Test an id that is not a short printable string is not remembered."""
    turn_hold.note_stopped_message(_USER, _SESSION, bad)
    assert turn_hold._stopped_ids == {}


# ── The flag belongs to the session ──────────────────────────────────────────


class _FakeSocket:
    """A socket that delivers the given frames, then disconnects."""

    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self._frames = [json.dumps(f) for f in frames]

    async def receive_text(self) -> str:
        if not self._frames:
            raise WebSocketDisconnect()
        return self._frames.pop(0)

    async def close(self, **_k: Any) -> None:
        return None


def _conn(frames: list[dict[str, Any]], user_id: UUID = _USER) -> ws_endpoint._ConnectionState:
    conn = ws_endpoint._ConnectionState(
        websocket=_FakeSocket(frames),  # type: ignore[arg-type]
        user=RequestUser(user_id=user_id, email="o@example.test"),
        session_id=_SESSION,
        outbound_queue=asyncio.Queue(),
    )
    ws_endpoint._active_connections[_SESSION] = conn
    return conn


@pytest.mark.asyncio
async def test_a_stop_survives_a_reconnect() -> None:
    """The phone reconnected 0.4 s after the first Stop. The new connection is a new object."""
    await ws_endpoint._receiver(_conn([{"type": "USER_CANCEL"}]))
    assert ws_endpoint.is_cancel_requested(_SESSION)

    ws_endpoint._active_connections[_SESSION] = ws_endpoint._ConnectionState(
        websocket=MagicMock(),
        user=RequestUser(user_id=_USER, email="o@example.test"),
        session_id=_SESSION,
        outbound_queue=asyncio.Queue(),
    )

    assert ws_endpoint.is_cancel_requested(_SESSION)
    ws_endpoint.clear_cancel_flag(_SESSION)
    assert not ws_endpoint.is_cancel_requested(_SESSION)


@pytest.mark.asyncio
async def test_a_stop_with_an_id_remembers_the_id_for_the_authenticated_user() -> None:
    """Test a stop with an id remembers the id for the authenticated user."""
    await ws_endpoint._receiver(_conn([{"type": "USER_CANCEL", "client_msg_id": _MSG}]))
    assert turn_hold.is_message_stopped(_USER, _SESSION, _MSG)
    assert not turn_hold.is_message_stopped(_OTHER_USER, _SESSION, _MSG)
    assert ws_endpoint.is_cancel_requested(_SESSION)


@pytest.mark.asyncio
async def test_an_old_app_sends_a_stop_without_an_id_and_it_still_stops() -> None:
    """Test an old app sends a stop without an id and it still stops."""
    await ws_endpoint._receiver(_conn([{"type": "USER_CANCEL"}]))
    assert ws_endpoint.is_cancel_requested(_SESSION)
    assert turn_hold._stopped_ids == {}


@pytest.mark.asyncio
async def test_a_stop_that_finds_no_turn_gets_the_state_back() -> None:
    """Test a stop that finds no turn gets the state back."""
    conn = _conn([{"type": "USER_CANCEL"}])
    with patch.object(ws_endpoint, "session_has_live_turn", return_value=False):
        await ws_endpoint._receiver(conn)
    assert conn.outbound_queue.get_nowait() == {
        "type": "TURN_STATE",
        "seq": None,
        "turn_running": False,
    }


@pytest.mark.asyncio
async def test_a_stop_that_finds_a_turn_sends_no_state() -> None:
    """Test a stop that finds a turn sends no state."""
    conn = _conn([{"type": "USER_CANCEL"}])
    with patch.object(ws_endpoint, "session_has_live_turn", return_value=True):
        await ws_endpoint._receiver(conn)
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize("running", [True, False])
def test_a_reconnect_with_a_watermark_is_told_whether_a_turn_runs(
    monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    """``REPLAY_COMPLETE`` carries ``turn_running``, a new name: an old app reads ``turn_in_flight``."""
    from fastapi.testclient import TestClient

    from tests.personal_agent.transport.ws_harness import build_ws_test_app, ws_connect

    app, _buf = build_ws_test_app(monkeypatch)
    monkeypatch.setattr(ws_endpoint, "session_has_live_turn", lambda _sid: running)
    with TestClient(app, raise_server_exceptions=False) as client:
        with ws_connect(client, _SESSION, last_seq=1) as ws:
            frame: dict[str, Any] = {}
            for _ in range(20):
                frame = ws.receive_json()
                if frame["type"] == "REPLAY_COMPLETE":
                    break
    assert frame["type"] == "REPLAY_COMPLETE"
    assert frame["turn_running"] is running
    assert "turn_in_flight" not in frame


def test_the_registry_knows_a_live_turn_of_a_session() -> None:
    """Test the registry knows a live turn of a session."""
    from personal_agent.service.request_tasks import RequestTaskRegistry

    async def _run() -> None:
        registry = RequestTaskRegistry()

        async def _body() -> None:
            await asyncio.sleep(10)

        record = registry.spawn(_body(), trace_id="t1", session_id=_SESSION)
        assert registry.has_live_for_session(_SESSION)
        assert not registry.has_live_for_session("another-session")
        assert record.task is not None
        record.task.cancel()
        await asyncio.gather(record.task, return_exceptions=True)
        await asyncio.sleep(0)
        assert not registry.has_live_for_session(_SESSION)

    asyncio.run(_run())
