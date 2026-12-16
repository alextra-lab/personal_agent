# ruff: noqa: D101, D102, D103
"""A question card's answers cross the approval waiter (FRE-1874).

Back: ``APPROVAL_DECISION`` may carry ``answers``, and the waiter hands them on untouched. The
tool that asked the questions checks them.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from personal_agent.transport.agui.ws_endpoint import (
    _active_connections,
    _ConnectionState,
    _resolve_waiter,
    _session_approval_waiters,
    register_waiter,
)


def _conn(session_id: str) -> _ConnectionState:
    return _ConnectionState(
        websocket=None,  # type: ignore[arg-type]
        user=None,  # type: ignore[arg-type]
        session_id=session_id,
        outbound_queue=asyncio.Queue(maxsize=10),
    )


async def _decide(payload: dict[str, object]) -> object:
    sid = f"answers-{uuid4()}"
    conn = _conn(sid)
    _active_connections[sid] = conn

    async def answer() -> None:
        await asyncio.sleep(0.01)
        _resolve_waiter(conn, "req-a", payload)

    try:
        task = asyncio.create_task(answer())
        decision = await register_waiter(sid, "req-a", 5.0)
        await task
    finally:
        _active_connections.pop(sid, None)
        _session_approval_waiters.pop(sid, None)
    return decision


class TestTheDecisionCarriesTheAnswers:
    @pytest.mark.asyncio
    async def test_the_waiter_hands_on_the_answers(self) -> None:
        answers = [{"selected": ["January"], "other": "x"}]
        decision = await _decide({"decision": "approve", "answers": answers})

        assert decision.decision == "approve"  # type: ignore[attr-defined]
        assert decision.answers == answers  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_a_decision_with_no_answers_holds_none(self) -> None:
        decision = await _decide({"decision": "approve"})

        assert decision.answers is None  # type: ignore[attr-defined]
