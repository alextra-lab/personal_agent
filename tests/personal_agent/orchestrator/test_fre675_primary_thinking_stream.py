"""FRE-675 — the user-facing primary call streams its reasoning to the client, and only it.

The thinking goes to the live queue. It never reaches the answer, the saved history, the
turn's call history or the persisted events.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.transport.agui import ws_endpoint

SID = "00000000-0000-4000-8000-000000000675"


def _ctx(**overrides: object) -> ExecutionContext:
    defaults: dict[str, object] = {
        "session_id": SID,
        "trace_id": "trace-think-675",
        "user_message": "hello",
        "mode": Mode.NORMAL,
        "channel": Channel.CHAT,
        "messages": [{"role": "user", "content": "hello"}],
    }
    defaults.update(overrides)
    return ExecutionContext(**defaults)  # type: ignore[arg-type]


@pytest.fixture
def live_client() -> Any:
    ws_endpoint._session_queues.pop(SID, None)
    queue = ws_endpoint.get_event_queue(SID)
    ws_endpoint._active_connections[SID] = ws_endpoint._ConnectionState(
        websocket=MagicMock(), user=MagicMock(), session_id=SID, outbound_queue=queue
    )
    yield queue
    ws_endpoint._active_connections.pop(SID, None)
    ws_endpoint._session_queues.pop(SID, None)
    ws_endpoint._session_cancel_events.clear()


def _patches(mock_llm: MagicMock) -> Any:
    import contextlib

    stack = contextlib.ExitStack()
    stack.enter_context(
        patch("personal_agent.orchestrator.skills.assemble_skill_catalog", return_value="")
    )
    stack.enter_context(
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=mock_llm)
    )
    stack.enter_context(
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        )
    )
    return stack


def _session() -> MagicMock:
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    return session


def _response(content: str) -> dict[str, object]:
    return {
        "content": content,
        "tool_calls": [],
        "response_id": None,
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.mark.asyncio
async def test_primary_call_streams_reasoning_to_the_live_queue_and_not_to_the_answer(
    live_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    seen_kwargs: dict[str, Any] = {}

    async def respond(**kwargs: Any) -> dict[str, object]:
        seen_kwargs.update(kwargs)
        sink = kwargs["delta_sink"]
        sink("reasoning", "weighing the options")
        sink("content", "the answer")
        return _response("the answer")

    mock_llm = MagicMock(respond=AsyncMock(side_effect=respond), model_configs={})
    ctx = _ctx()

    persisted: list[str] = []
    recorded: list[str] = []

    class _Buffer:
        def __init__(self, _db: object) -> None:
            pass

        async def append(self, session_id: object, event_type: str, payload: object) -> int:
            persisted.append(event_type)
            return len(persisted)

    with (
        _patches(mock_llm),
        patch("personal_agent.transport.agui.transport.AsyncSessionLocal", MagicMock()),
        patch("personal_agent.transport.agui.transport.SessionEventBuffer", _Buffer),
        patch(
            "personal_agent.transport.agui.transport.record_turn_event",
            side_effect=lambda envelope: recorded.append(envelope["type"]),
        ),
    ):
        state = await ex.step_llm_call(ctx, _session(), TraceContext.new_trace())

    assert state == TaskState.SYNTHESIS
    assert callable(seen_kwargs["delta_sink"])
    assert ctx.final_reply == "the answer"
    assert "weighing" not in ctx.final_reply
    assert all("weighing" not in str(m.get("content")) for m in ctx.messages)
    queued = []
    while not live_client.empty():
        queued.append(live_client.get_nowait())
    thinking = [e for e in queued if e["type"] == "THINKING_DELTA"]
    assert [e["data"]["text"] for e in thinking] == ["weighing the options"]
    assert all(e["seq"] is None for e in thinking)
    assert not [e for e in queued if e["type"] == "TEXT_DELTA"]
    # Not persisted and not recorded for the turn's call history.
    # The phase events persist as before. The thinking is neither persisted nor recorded.
    assert "THINKING_DELTA" not in persisted
    assert "THINKING_DELTA" not in recorded
    assert "PHASE_START" in persisted


@pytest.mark.asyncio
async def test_a_turn_with_no_session_id_passes_no_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    respond = AsyncMock(return_value=_response("answer"))
    mock_llm = MagicMock(respond=respond, model_configs={})

    with _patches(mock_llm):
        await ex.step_llm_call(_ctx(session_id=None), _session(), TraceContext.new_trace())

    assert respond.await_args is not None
    assert "delta_sink" not in respond.await_args.kwargs


@pytest.mark.asyncio
async def test_thinking_held_at_a_stop_is_sent_before_the_call_unwinds(
    live_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    ws_endpoint._get_or_create_cancel_event(SID)
    cancel = ws_endpoint.get_cancel_event(SID)
    assert cancel is not None

    async def respond(**kwargs: Any) -> dict[str, object]:
        sink = kwargs["delta_sink"]
        sink("reasoning", "first")  # flushed at once
        sink("reasoning", "second")  # held for the interval
        cancel.set()
        await asyncio.sleep(5)
        return _response("never")

    mock_llm = MagicMock(respond=AsyncMock(side_effect=respond), model_configs={})
    with (
        _patches(mock_llm),
        patch("personal_agent.orchestrator.executor._emit_turn_cancelled", new=AsyncMock()),
    ):
        state = await asyncio.wait_for(
            ex.step_llm_call(_ctx(), _session(), TraceContext.new_trace()),
            timeout=5,
        )

    assert state == TaskState.SYNTHESIS
    texts = []
    while not live_client.empty():
        texts.append(live_client.get_nowait()["data"]["text"])
    assert "".join(texts) == "firstsecond"
