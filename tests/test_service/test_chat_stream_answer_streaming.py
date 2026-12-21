"""FRE-675: ``_process_chat_stream_background`` sends the rest of the reply, once.

The answer streams from inside the orchestrator (the user-facing primary call feeds the turn's
``AnswerStream``). The service then sends only what the client does not show yet, records the
first token once, and saves the canonical reply.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from tests._helpers.request_tasks import run_turn

from personal_agent.events.bus import NoOpBus, get_event_bus, set_global_event_bus
from personal_agent.transport.agui.live_stream import current_answer_stream
from personal_agent.transport.events import TextDeltaEvent, TextSnapshotEvent

_TEST_USER_ID = uuid4()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )
    original = get_event_bus()
    set_global_event_bus(NoOpBus())
    yield
    set_global_event_bus(original)


@asynccontextmanager
async def _fake_db_session(_mock_db: MagicMock) -> AsyncIterator[MagicMock]:
    yield _mock_db


def _orchestrator(streamed: list[str], reply: str) -> MagicMock:
    """An orchestrator whose primary call streams ``streamed`` and whose turn returns ``reply``."""
    session_manager = MagicMock()
    session_manager.get_session.return_value = None
    orchestrator = MagicMock()
    orchestrator.session_manager = session_manager

    async def _handle(**_kwargs: object) -> dict[str, str]:
        answer = current_answer_stream()
        assert answer is not None, "the service binds the turn's answer stream"
        answer.begin_generation()
        for piece in streamed:
            answer.feed(piece)
        answer.end_generation(ends_in_tool_call=False)
        return {"reply": reply, "trace_id": "trace-1"}

    orchestrator.handle_user_request = AsyncMock(side_effect=_handle)
    return orchestrator


async def _turn(streamed: list[str], reply: str) -> tuple[Any, AsyncMock, AsyncMock]:
    session_id = uuid4()
    session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)
    pushed = AsyncMock(return_value=True)
    first_token = AsyncMock()
    with (
        patch("personal_agent.service.app._validate_attachments", AsyncMock(return_value=[])),
        patch("personal_agent.transport.agui.transport.emit_done", AsyncMock()),
        patch("personal_agent.transport.agui.transport._push_event", pushed),
        patch("personal_agent.service.app._record_first_token", first_token),
        patch(
            "personal_agent.orchestrator.Orchestrator", return_value=_orchestrator(streamed, reply)
        ),
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch(
            "personal_agent.service.app.AsyncSessionLocal",
            side_effect=lambda: _fake_db_session(MagicMock()),
        ),
    ):
        await run_turn(
            session_id=str(session_id),
            message="hello",
            user_id=_TEST_USER_ID,
            trace_id="trace-1",
        )
    return repo, pushed, first_token


def _text_events(pushed: AsyncMock) -> list[Any]:
    return [
        call.args[0]
        for call in pushed.await_args_list
        if isinstance(call.args[0], (TextDeltaEvent, TextSnapshotEvent))
    ]


def _saved_reply(repo: MagicMock) -> str:
    saved = [c for c in repo.append_message.await_args_list if c.args[1].get("role") == "assistant"]
    assert len(saved) == 1
    return str(saved[0].args[1]["content"])


@pytest.mark.asyncio
async def test_a_streamed_reply_sends_only_the_remainder_and_saves_the_canonical_text() -> None:
    repo, pushed, first_token = await _turn(["The answer", " is 42."], "The answer is 42.\n\nNote.")

    events = _text_events(pushed)
    assert all(isinstance(e, TextDeltaEvent) for e in events)
    assert len(events) >= 2  # streamed in pieces, then the remainder
    assert "".join(e.text for e in events) == "The answer is 42.\n\nNote."
    assert events[-1].text == "\n\nNote."
    assert _saved_reply(repo) == "The answer is 42.\n\nNote."
    del first_token


@pytest.mark.asyncio
async def test_a_streamed_text_that_differs_from_the_reply_gets_a_snapshot() -> None:
    repo, pushed, _ = await _turn(["The answer [1]."], "The answer.")

    events = _text_events(pushed)
    assert isinstance(events[-1], TextSnapshotEvent)
    assert events[-1].text == "The answer."
    assert _saved_reply(repo) == "The answer."


@pytest.mark.asyncio
async def test_a_reply_that_never_streamed_goes_out_whole_once() -> None:
    repo, pushed, _ = await _turn([], "A cloud reply.")

    events = _text_events(pushed)
    assert [type(e).__name__ for e in events] == ["TextDeltaEvent"]
    assert events[0].text == "A cloud reply."
    assert _saved_reply(repo) == "A cloud reply."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("streamed", "reply"),
    [(["a", "b", "c"], "abc and more"), ([], "never streamed"), (["x [1]"], "x")],
)
async def test_the_first_token_is_recorded_exactly_once(streamed: list[str], reply: str) -> None:
    _repo, _pushed, first_token = await _turn(streamed, reply)

    first_token.assert_awaited_once()
    kwargs = first_token.await_args.kwargs if first_token.await_args else {}
    assert kwargs["delivered"] is True
    assert kwargs["first_token_monotonic"] is not None
