"""FRE-2034 — a Stop between the acceptance of a request and the start of the turn ends the turn.

``execute_task`` used to clear the Stop flag when the state machine started. That deleted a Stop
that came after the send. Now the executor leaves the flag alone, and ``step_init`` is a
checkpoint: with a Stop set, the turn ends with ``CANCELLED`` and no model call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.transport.agui import ws_endpoint

_SESSION = "sess-fre2034-start"


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    yield
    ws_endpoint._session_cancel_events.clear()
    ws_endpoint._active_connections.pop(_SESSION, None)


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        session_id=_SESSION,
        trace_id="trace-fre2034",
        user_message="a question",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": "a question"}],
    )


def _stopped_session() -> None:
    """A session with a connection whose owner pressed Stop."""
    ws_endpoint._active_connections[_SESSION] = ws_endpoint._ConnectionState(
        websocket=MagicMock(),
        user=MagicMock(),
        session_id=_SESSION,
        outbound_queue=asyncio.Queue(),
    )
    ws_endpoint._get_or_create_cancel_event(_SESSION)
    ws_endpoint.request_cancel(_SESSION)


@pytest.mark.asyncio
async def test_step_init_with_a_stop_ends_the_turn_with_cancelled_and_no_model_call() -> None:
    """Test step init with a stop ends the turn with cancelled and no model call."""
    _stopped_session()
    ctx = _ctx()
    session_manager = MagicMock()
    llm_respond = AsyncMock()
    llm = MagicMock(respond=llm_respond)

    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=llm),
        patch("personal_agent.orchestrator.executor._emit_turn_cancelled", new=AsyncMock()) as emit,
    ):
        state = await ex.step_init(ctx, session_manager, TraceContext.new_trace())

    assert state == TaskState.SYNTHESIS
    assert emit.await_count == 1
    assert ctx.turn_stopped_early is True
    assert ctx.final_reply is not None and "stopped" in ctx.final_reply.lower()
    llm_respond.assert_not_awaited()
    session_manager.get_session.assert_not_called()  # nothing was loaded for a stopped turn


@pytest.mark.asyncio
async def test_execute_task_does_not_clear_a_stop_that_came_before_it_started() -> None:
    """The old code cleared the flag here, which deleted a Stop that came after the send."""
    _stopped_session()
    seen: list[bool] = []

    async def probe(_ctx: ExecutionContext, _sm: object, _trace: TraceContext) -> TaskState:
        seen.append(ws_endpoint.is_cancel_requested(_SESSION))
        return TaskState.COMPLETED

    with (
        patch.object(ex, "step_init", probe),
        patch.object(settings, "request_monitoring_enabled", False),
    ):
        try:
            await asyncio.wait_for(ex.execute_task(_ctx(), MagicMock()), timeout=10)
        except Exception:  # noqa: BLE001 — the tail of execute_task needs a full substrate
            pass

    assert seen == [True]
