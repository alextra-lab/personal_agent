# ruff: noqa: D101, D103
"""FRE-1998 part C: the server tells every screen that a card was answered, and from where.

Before this, an answer from the phone (``resolve_approval_from_phone``) left the card open in the
app. The event is persisted like the other card events, so a reload is right too.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.transport import AGUITransport
from personal_agent.transport.events import ToolApprovalResolvedEvent

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b11"


@pytest.fixture(autouse=True)
def _clean_session_state() -> Iterator[None]:
    yield
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)


@pytest.fixture(autouse=True)
def stored_event(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "_push_event", mock)
    monkeypatch.setattr(transport_mod, "_notify_owner_of_approval", lambda **_: None)
    return mock


def _resolved(stored_event: AsyncMock) -> list[ToolApprovalResolvedEvent]:
    return [
        call.args[0]
        for call in stored_event.await_args_list
        if isinstance(call.args[0], ToolApprovalResolvedEvent)
    ]


def _start(window: float = 180.0) -> asyncio.Task[Any]:
    ws_endpoint._get_or_create_cancel_event(SESSION)  # the session has opened a socket
    return asyncio.create_task(
        AGUITransport().request_tool_approval(
            request_id="req-1",
            trace_id="trace-1",
            session_id=SESSION,
            tool="probe",
            args={},
            risk_level="high",
            reason="r",
            timeout_seconds=window,
        )
    )


async def _let_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_the_phone_answer_event_holds_the_request_the_decision_and_the_source(
    stored_event: AsyncMock, decision: str
) -> None:
    task = _start()
    await _let_run()
    assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", decision)  # type: ignore[arg-type]
    await asyncio.wait_for(task, timeout=2)

    events = _resolved(stored_event)
    assert events == [
        ToolApprovalResolvedEvent(
            request_id="req-1",
            session_id=SESSION,
            decision=decision,
            answered_from="phone",  # type: ignore[arg-type]
        )
    ]
    assert stored_event.await_args_list[-1].args[1] == SESSION


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "approve_session", "deny"])
async def test_an_answer_in_the_app_sends_the_event_with_app(
    stored_event: AsyncMock, decision: str
) -> None:
    task = _start()
    await _let_run()
    conn = SimpleNamespace(session_id=SESSION)
    ws_endpoint._resolve_waiter(conn, "req-1", {"decision": decision})  # type: ignore[arg-type]
    await asyncio.wait_for(task, timeout=2)

    (event,) = _resolved(stored_event)
    assert (event.request_id, event.decision, event.answered_from) == ("req-1", decision, "app")


@pytest.mark.asyncio
async def test_the_client_cannot_name_the_source(stored_event: AsyncMock) -> None:
    task = _start()
    await _let_run()
    conn = SimpleNamespace(session_id=SESSION)
    ws_endpoint._resolve_waiter(
        conn,  # type: ignore[arg-type]
        "req-1",
        {"decision": "approve", "answered_from": "phone"},
    )
    await asyncio.wait_for(task, timeout=2)

    (event,) = _resolved(stored_event)
    assert event.answered_from == "app"


@pytest.mark.asyncio
async def test_a_card_that_timed_out_sends_no_event(stored_event: AsyncMock) -> None:
    timed_out = _start(window=0.05)
    decision = await asyncio.wait_for(timed_out, timeout=2)
    assert decision.decision == "timeout"
    assert _resolved(stored_event) == []


@pytest.mark.asyncio
async def test_a_cancelled_card_sends_no_event(stored_event: AsyncMock) -> None:
    task = _start()
    await _let_run()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _resolved(stored_event) == []


@pytest.mark.asyncio
async def test_a_second_answer_sends_no_second_event(stored_event: AsyncMock) -> None:
    task = _start()
    await _let_run()
    assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "approve")
    assert not ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "deny")
    await asyncio.wait_for(task, timeout=2)
    assert len(_resolved(stored_event)) == 1


def test_the_wire_shape_is_flat_like_the_request() -> None:
    envelope = to_agui_event(
        ToolApprovalResolvedEvent(
            request_id="req-1", session_id=SESSION, decision="deny", answered_from="phone"
        ),
        seq=7,
    )
    assert envelope == {
        "type": "tool_approval_resolved",
        "request_id": "req-1",
        "decision": "deny",
        "answered_from": "phone",
        "session_id": SESSION,
        "seq": 7,
    }


def test_a_replay_keeps_the_resolved_event() -> None:
    """Only a request with no waiter is left out of a replay. The resolved event always goes."""
    envelope = to_agui_event(
        ToolApprovalResolvedEvent(
            request_id="req-1", session_id=SESSION, decision="approve", answered_from="app"
        ),
        seq=8,
    )
    assert ws_endpoint._is_answered_request(SESSION, envelope) is False
