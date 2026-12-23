"""FRE-1953 — a text before a tool call becomes a note, and only an accepted reply makes one.

The tests drive the primary call (``step_llm_call``) and its result handler
(``_finalize_llm_call_success``) with a model stand-in. They bind a turn recorder and an answer
stream with a recording push, and read what the client would have received. Every text is
invented.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import ToolCallingStrategy
from personal_agent.llm_client.types import ModelRole
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext
from personal_agent.transport.agui.live_stream import (
    AnswerStream,
    bind_answer_stream,
    reset_answer_stream,
)
from personal_agent.transport.events import (
    InternalEvent,
    TextDeltaEvent,
    TextNoteEvent,
    TextSnapshotEvent,
)
from personal_agent.transport.turn_summary import (
    TurnRecorder,
    record_turn_event,
    start_turn_recording,
    stop_turn_recording,
)
from tests._helpers.trace import make_test_ctx

SID = "00000000-0000-4000-8000-000000001953"
_CALL = {"id": "c1", "name": "web_search", "arguments": "{}"}


class _Wire:
    def __init__(self) -> None:
        self.events: list[InternalEvent] = []

    async def __call__(self, event: InternalEvent, session_id: str) -> bool:
        self.events.append(event)
        return True

    def kinds(self) -> list[str]:
        return [type(e).__name__ for e in self.events]

    def notes(self) -> list[tuple[str, int]]:
        return [(e.text, e.tools_before) for e in self.events if isinstance(e, TextNoteEvent)]


@pytest.fixture
def turn() -> Iterator[tuple[AnswerStream, _Wire, TurnRecorder]]:
    wire = _Wire()
    answer = AnswerStream(SID, push=wire)
    token = bind_answer_stream(answer)
    recorder = start_turn_recording()
    yield answer, wire, recorder
    stop_turn_recording()
    reset_answer_stream(token)


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        session_id=SID,
        trace_id="trace-notes-1953",
        user_message="hello",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": "hello"}],
    )


def _usage() -> dict[str, int]:
    return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


def _response(
    content: str,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "tool_calls",
) -> Any:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [_CALL] if tool_calls is None else tool_calls,
        "reasoning_trace": None,
        "usage": _usage(),
        "response_id": None,
        "raw": {},
        "finish_reason": finish_reason,
    }


async def _finalize(
    ctx: ExecutionContext,
    response: Any,
    *,
    cite_only_retry: bool = False,
    generation_bound: int | None = None,
    output_cap: int | None = None,
) -> TaskState:
    with patch.object(ex, "_report_turn_progress", AsyncMock()):
        return await ex._finalize_llm_call_success(
            ctx,
            response,
            model_role=ModelRole.PRIMARY,
            trace_ctx=make_test_ctx("fre1953"),
            span_id="span-fre1953",
            cite_only_retry=cite_only_retry,
            tool_strategy=ToolCallingStrategy.NATIVE,
            step_start_time=time.time(),
            generation_bound=generation_bound,
            output_cap=output_cap,
        )


async def _generation(answer: AnswerStream, text: str) -> None:
    """The streamed text of one generation, as the forwarder would feed it."""
    answer.begin_generation()
    answer.feed(text)


@pytest.mark.asyncio
async def test_a_text_before_a_tool_call_becomes_a_note_before_the_answer_is_taken_back(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "Let me look that up.")

    state = await _finalize(_ctx(), _response("Let me look that up."))

    assert state == TaskState.TOOL_EXECUTION
    assert wire.kinds() == ["TextDeltaEvent", "TextNoteEvent", "TextSnapshotEvent"]
    assert wire.notes() == [("Let me look that up.", 0)]
    assert [(n.text, n.tools_before) for n in recorder.notes] == [("Let me look that up.", 0)]
    assert answer.text == ""


@pytest.mark.asyncio
async def test_the_note_is_on_the_wire_before_the_call_returns(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    """The tool step starts after the call returns, so the note comes first."""
    answer, wire, _recorder = turn
    await _generation(answer, "Checking the config.")

    await _finalize(_ctx(), _response("Checking the config."))

    assert wire.notes() == [("Checking the config.", 0)]  # no drain by the test


@pytest.mark.asyncio
async def test_the_note_counts_the_tool_calls_that_the_turn_started_before_it(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    for call_id in ("a", "b"):
        record_turn_event(
            {
                "type": "TOOL_CALL_START",
                "data": {"tool_name": "web_search", "tool_call_id": call_id},
            }
        )
    await _generation(answer, "Now the second source.")

    await _finalize(_ctx(), _response("Now the second source."))

    assert wire.notes() == [("Now the second source.", 2)]
    assert recorder.notes[0].tools_before == 2


@pytest.mark.asyncio
async def test_the_note_text_passes_the_filter_of_the_answer(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    raw = (
        "<think>he wants the logs</think>I will read the logs.\n"
        '<tool_call>{"name": "web_search", "arguments": {}}</tool_call>'
    )
    await _generation(answer, "I will read the logs.")

    await _finalize(_ctx(), _response(raw))

    assert wire.notes() == [("I will read the logs.", 0)]
    assert "think" not in recorder.notes[0].text
    assert "tool_call" not in recorder.notes[0].text


@pytest.mark.asyncio
async def test_a_reply_of_only_markup_or_blank_text_makes_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    for content in ("", "   ", "<think>only thoughts</think>"):
        await _generation(answer, "")
        await _finalize(_ctx(), _response(content))

    assert recorder.notes == []
    assert wire.notes() == []


@pytest.mark.asyncio
async def test_an_exact_repeat_of_the_previous_note_is_dropped(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    for text in ("Trying again.", "Trying again.", "A new thing."):
        await _generation(answer, text)
        await _finalize(_ctx(), _response(text))

    assert [n.text for n in recorder.notes] == ["Trying again.", "A new thing."]
    assert [t for t, _ in wire.notes()] == ["Trying again.", "A new thing."]


@pytest.mark.asyncio
async def test_a_reply_without_tool_calls_is_the_answer_and_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "The answer.")

    state = await _finalize(_ctx(), _response("The answer.", tool_calls=[], finish_reason="stop"))

    assert state == TaskState.SYNTHESIS
    assert recorder.notes == [] and wire.notes() == []
    assert answer.text == "The answer."


@pytest.mark.asyncio
async def test_a_reply_that_a_length_cut_discarded_leaves_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "Let me try something")

    await _finalize(
        _ctx(),
        _response("Let me try something", finish_reason="length"),
        generation_bound=1000,
    )

    await answer.drain()
    assert recorder.notes == [] and wire.notes() == []
    assert wire.kinds()[-1] == "TextSnapshotEvent"
    assert answer.text == ""


@pytest.mark.asyncio
async def test_a_cut_tool_call_on_the_cloud_path_leaves_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "I will draft it.")

    await _finalize(
        _ctx(),
        _response("I will draft it.", finish_reason="length"),
        output_cap=1000,
    )

    assert recorder.notes == [] and wire.notes() == []


@pytest.mark.asyncio
async def test_a_cite_only_retry_never_makes_a_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "Here is the cited answer.")

    await _finalize(_ctx(), _response("Here is the cited answer."), cite_only_retry=True)

    assert recorder.notes == [] and wire.notes() == []


@pytest.mark.asyncio
async def test_a_broken_call_that_is_only_markup_leaves_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder],
) -> None:
    answer, wire, recorder = turn
    await _generation(answer, "<tool_call>web_search")

    await _finalize(_ctx(), _response("<tool_call>web_search", tool_calls=[]))

    assert recorder.notes == [] and wire.notes() == []


@pytest.mark.asyncio
async def test_a_turn_without_a_recorder_keeps_no_note_and_changes_nothing_else() -> None:
    wire = _Wire()
    answer = AnswerStream(SID, push=wire)
    token = bind_answer_stream(answer)
    try:
        await _generation(answer, "Let me look that up.")
        await _finalize(_ctx(), _response("Let me look that up."))
    finally:
        reset_answer_stream(token)

    await answer.drain()
    assert wire.kinds() == ["TextDeltaEvent", "TextSnapshotEvent"]


@pytest.mark.asyncio
async def test_without_an_answer_stream_the_note_still_goes_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grounding in ``enforce`` mode streams no answer text, and the note is still a note."""
    pushed: list[InternalEvent] = []

    async def _push(event: InternalEvent, session_id: str) -> bool:
        pushed.append(event)
        return True

    monkeypatch.setattr("personal_agent.transport.agui.transport._push_event", _push)
    recorder = start_turn_recording()
    try:
        await _finalize(_ctx(), _response("I will check the cache."))
    finally:
        stop_turn_recording()

    assert [(e.text, e.tools_before) for e in pushed if isinstance(e, TextNoteEvent)] == [
        ("I will check the cache.", 0)
    ]
    assert [n.text for n in recorder.notes] == ["I will check the cache."]


@pytest.mark.asyncio
async def test_a_stream_with_no_open_generation_still_sends_the_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grounding in enforce mode streams no text: the generation never opens."""
    answer, wire, recorder = turn
    pushed: list[InternalEvent] = []

    async def _push(event: InternalEvent, session_id: str) -> bool:
        pushed.append(event)
        return True

    monkeypatch.setattr("personal_agent.transport.agui.transport._push_event", _push)

    await _finalize(_ctx(), _response("I will check the cache."))

    assert wire.notes() == []
    assert [(e.text, e.tools_before) for e in pushed if isinstance(e, TextNoteEvent)] == [
        ("I will check the cache.", 0)
    ]
    assert [n.text for n in recorder.notes] == ["I will check the cache."]


# ── the whole primary call ───────────────────────────────────────────────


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
    stack.enter_context(
        patch("personal_agent.transport.agui.transport._persist_and_enqueue", AsyncMock())
    )
    return stack


def _session() -> MagicMock:
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    return session


async def _run_step(respond: Any) -> tuple[TaskState, ExecutionContext]:
    mock_llm = MagicMock(respond=AsyncMock(side_effect=respond), model_configs={})
    ctx = _ctx()
    with _patches(mock_llm):
        state = await ex.step_llm_call(ctx, _session(), TraceContext.new_trace())
    return state, ctx


@pytest.mark.asyncio
async def test_the_primary_call_streams_a_note_and_keeps_it(
    turn: tuple[AnswerStream, _Wire, TurnRecorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire, recorder = turn
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> Any:
        kwargs["delta_sink"]("content", "Let me look ")
        kwargs["delta_sink"]("content", "that up.")
        return _response("Let me look that up.")

    state, _ = await _run_step(respond)

    assert state == TaskState.TOOL_EXECUTION
    assert wire.notes() == [("Let me look that up.", 0)]
    assert [n.text for n in recorder.notes] == ["Let me look that up."]
    assert answer.text == ""
    shown = ""
    for event in wire.events:
        if isinstance(event, TextDeltaEvent):
            shown += event.text
        elif isinstance(event, TextSnapshotEvent):
            shown = event.text
    assert shown == ""


@pytest.mark.asyncio
async def test_a_call_that_failed_leaves_no_note(
    turn: tuple[AnswerStream, _Wire, TurnRecorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire, recorder = turn
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> Any:
        kwargs["delta_sink"]("content", "I will start by")
        raise RuntimeError("provider closed the stream")

    state, _ = await _run_step(respond)

    assert state == TaskState.FAILED
    assert recorder.notes == [] and wire.notes() == []
    await answer.settle()
    assert answer.text == ""


@pytest.mark.asyncio
async def test_a_restarted_attempt_leaves_only_the_note_of_the_attempt_that_stood(
    turn: tuple[AnswerStream, _Wire, TurnRecorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, wire, recorder = turn
    monkeypatch.setattr(settings, "orchestrator_task_timeout_seconds", 30)
    monkeypatch.setattr(settings, "grounding_verification_mode", "off")

    async def respond(**kwargs: Any) -> Any:
        kwargs["delta_sink"]("content", "The first att")
        kwargs["delta_sink"]("restart", "")
        kwargs["delta_sink"]("content", "Looking it up now.")
        return _response("Looking it up now.")

    await _run_step(respond)

    assert wire.notes() == [("Looking it up now.", 0)]
    assert [n.text for n in recorder.notes] == ["Looking it up now."]
