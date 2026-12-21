"""FRE-675 — the user-facing primary call streams the answer text, and corrects it.

The stream is the turn's ``AnswerStream``. These tests bind one with a recording push, run
``step_llm_call`` with a model stand-in that writes through the delta sink, and read what
the client would have shown.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.transport.agui.live_stream import (
    AnswerStream,
    bind_answer_stream,
    reset_answer_stream,
)
from personal_agent.transport.events import InternalEvent, TextDeltaEvent, TextSnapshotEvent

SID = "00000000-0000-4000-8000-000000000676"


class _Wire:
    def __init__(self) -> None:
        self.events: list[InternalEvent] = []

    async def __call__(self, event: InternalEvent, session_id: str) -> bool:
        self.events.append(event)
        return True

    def shown(self) -> str:
        text = ""
        for event in self.events:
            if isinstance(event, TextDeltaEvent):
                text += event.text
            elif isinstance(event, TextSnapshotEvent):
                text = event.text
        return text


@pytest.fixture
def stream() -> Iterator[tuple[AnswerStream, _Wire]]:
    wire = _Wire()
    answer = AnswerStream(SID, push=wire)
    token = bind_answer_stream(answer)
    yield answer, wire
    reset_answer_stream(token)


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        session_id=SID,
        trace_id="trace-answer-675",
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": "hello"}],
    )


def _patches(mock_llm: MagicMock) -> contextlib.ExitStack:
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
    # The phase and state events of the step are not under test, and they need a database.
    stack.enter_context(
        patch("personal_agent.transport.agui.transport._persist_and_enqueue", AsyncMock())
    )
    return stack


def _session() -> MagicMock:
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    return session


def _usage() -> dict[str, int]:
    return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


async def _run_step(respond: Any) -> tuple[TaskState, ExecutionContext]:
    mock_llm = MagicMock(respond=AsyncMock(side_effect=respond), model_configs={})
    ctx = _ctx()
    with _patches(mock_llm):
        state = await ex.step_llm_call(ctx, _session(), TraceContext.new_trace())
    return state, ctx


@pytest.mark.asyncio
async def test_the_answer_streams_in_pieces_and_ends_equal_to_the_reply(
    stream: tuple[AnswerStream, _Wire], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire = stream
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> dict[str, object]:
        sink = kwargs["delta_sink"]
        sink("reasoning", "thinking about it")
        sink("content", "The answer ")
        sink("content", "is 42.")
        return {"content": "The answer is 42.", "tool_calls": [], "usage": _usage()}

    state, ctx = await _run_step(respond)
    assert ctx.final_reply is not None
    await answer.finish(ctx.final_reply)

    assert state == TaskState.SYNTHESIS
    assert all(isinstance(e, TextDeltaEvent) for e in wire.events)
    assert wire.shown() == ctx.final_reply == "The answer is 42."
    assert "thinking" not in wire.shown()


@pytest.mark.asyncio
async def test_a_generation_that_ends_in_a_tool_call_takes_its_preface_back(
    stream: tuple[AnswerStream, _Wire], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire = stream
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> dict[str, object]:
        kwargs["delta_sink"]("content", "Let me look that up.")
        return {
            "content": "Let me look that up.",
            "tool_calls": [{"id": "c1", "name": "web_search", "arguments": "{}"}],
            "usage": _usage(),
        }

    state, _ctx_after = await _run_step(respond)
    await answer.settle()

    assert state == TaskState.TOOL_EXECUTION
    snapshots = [e for e in wire.events if isinstance(e, TextSnapshotEvent)]
    assert [s.text for s in snapshots] == [""]
    assert wire.shown() == ""
    assert answer.text == ""


@pytest.mark.asyncio
async def test_no_text_streams_when_grounding_is_in_enforce_mode(
    stream: tuple[AnswerStream, _Wire], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire = stream
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "enforce")
    seen: dict[str, Any] = {}

    async def respond(**kwargs: Any) -> dict[str, object]:
        seen.update(kwargs)
        kwargs["delta_sink"]("reasoning", "thinking")
        kwargs["delta_sink"]("content", "Draft that enforce may rewrite.")
        return {"content": "Draft that enforce may rewrite.", "tool_calls": [], "usage": _usage()}

    _state, ctx = await _run_step(respond)
    assert ctx.final_reply is not None
    await answer.finish(ctx.final_reply)

    # The sink is still passed (the thinking line works), but no answer text streams: the
    # whole reply goes out once, at the end.
    assert callable(seen["delta_sink"])
    assert len(wire.events) == 1
    assert isinstance(wire.events[0], TextDeltaEvent)
    assert wire.shown() == ctx.final_reply


@pytest.mark.asyncio
async def test_a_turn_with_no_answer_stream_streams_no_answer_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI and ``/chat`` bind no stream: the reply is returned whole, as before."""
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> dict[str, object]:
        kwargs["delta_sink"]("content", "The answer.")
        return {"content": "The answer.", "tool_calls": [], "usage": _usage()}

    state, ctx = await _run_step(respond)

    assert state == TaskState.SYNTHESIS
    assert ctx.final_reply == "The answer."
