# ruff: noqa: D103
"""FRE-1998 part C: the conversation list names what each conversation does.

The server already knows it: a turn that runs, a card that waits for the owner, and the time of
the last answer. ``activity`` is ``waits`` (a card is open), ``works`` (a turn runs) or ``idle``.
``last_answer_at`` is the time of the last assistant message, or ``None``. "New answer since the
last visit" is the app's comparison, because only the app knows the last visit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from personal_agent.gateway.session_api import _session_to_dict
from personal_agent.transport.agui import turn_state, ws_endpoint
from personal_agent.transport.agui.ws_endpoint import session_has_pending_card


def _session(session_id: str, messages: list[dict[str, Any]]) -> Any:
    return SimpleNamespace(
        session_id=session_id,
        created_at=None,
        last_active_at=None,
        mode="NORMAL",
        channel="CHAT",
        messages=messages,
    )


@pytest.fixture
def sid() -> Iterator[str]:
    session_id = str(uuid4())
    yield session_id
    turn_state._inflight.pop(session_id, None)
    ws_endpoint._session_approval_waiters.pop(session_id, None)
    ws_endpoint._session_constraint_waiters.pop(session_id, None)


def test_a_quiet_session_is_idle_and_has_the_time_of_its_last_answer(sid: str) -> None:
    out = _session_to_dict(
        _session(
            sid,
            [
                {"role": "user", "content": "q1", "timestamp": "2026-12-25T10:00:00+00:00"},
                {"role": "assistant", "content": "a1", "timestamp": "2026-12-25T10:00:05+00:00"},
                {"role": "user", "content": "q2", "timestamp": "2026-12-25T10:05:00+00:00"},
                {"role": "assistant", "content": "a2", "timestamp": "2026-12-25T10:05:09+00:00"},
                {"role": "tool", "content": "t", "timestamp": "2026-12-25T10:06:00+00:00"},
            ],
        )
    )
    assert out["activity"] == "idle"
    assert out["last_answer_at"] == "2026-12-25T10:05:09+00:00"


def test_a_session_with_no_answer_or_no_timestamp_has_none(sid: str) -> None:
    assert (
        _session_to_dict(_session(sid, [{"role": "user", "content": "q"}]))["last_answer_at"]
        is None
    )
    assert (
        _session_to_dict(_session(sid, [{"role": "assistant", "content": "a"}]))["last_answer_at"]
        is None
    )


def test_a_running_turn_works(sid: str) -> None:
    turn_state.turn_started(sid, 0)
    assert _session_to_dict(_session(sid, []))["activity"] == "works"
    turn_state.turn_ended(sid)
    assert _session_to_dict(_session(sid, []))["activity"] == "idle"


@pytest.mark.asyncio
async def test_an_open_card_waits_and_wins_over_a_running_turn(sid: str) -> None:
    turn_state.turn_started(sid, 0)
    meta = ws_endpoint.WaiterMetadata(
        constraint="artifact_builder", options=["a"], default_option="a", created_at=0.0
    )
    task = asyncio.create_task(ws_endpoint.register_constraint_waiter(sid, "req-1", 30.0, meta))
    await asyncio.sleep(0)
    assert session_has_pending_card(sid) is True
    assert _session_to_dict(_session(sid, []))["activity"] == "waits"

    waiter = ws_endpoint._get_constraint_waiter(sid, "req-1")
    assert waiter is not None
    waiter.payload = {"decision": "a", "resolution": "user_choice"}
    waiter.event.set()
    await task
    assert session_has_pending_card(sid) is False
    assert _session_to_dict(_session(sid, []))["activity"] == "works"
