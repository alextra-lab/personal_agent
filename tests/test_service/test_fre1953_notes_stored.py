"""FRE-1953 — the notes of a turn are stored on its assistant message, on every write path.

The four writers are the Redis consumer (``request.completed``), the direct write of
``/chat/stream`` (no bus), and the two writes of ``/chat``. A turn that the user stopped, or
that ended in an error, keeps the notes that the model wrote. Every text is invented.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import orjson
import pytest
import redis.asyncio as aioredis
from tests._helpers.request_tasks import run_turn

from personal_agent.events.bus import NoOpBus, get_event_bus, set_global_event_bus
from personal_agent.events.models import RequestCompletedEvent
from personal_agent.events.redis_backend import RedisStreamBus
from personal_agent.events.request_completed_handlers import build_session_writer_handler
from personal_agent.service.app import _append_assistant_message_background, chat
from personal_agent.service.auth import RequestUser
from personal_agent.transport.turn_summary import (
    TurnNote,
    record_turn_event,
    record_turn_note,
)

_USER = RequestUser(user_id=uuid4(), email="test@example.com")


@pytest.fixture(autouse=True)
def _no_turn_registry_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )


@pytest.fixture(autouse=True)
def _restore_event_bus() -> Iterator[None]:
    original = get_event_bus()
    yield
    set_global_event_bus(original)


@pytest.fixture(autouse=True)
def _no_transport_io(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "personal_agent.service.app._validate_attachments", AsyncMock(return_value=[])
    )
    for name in ("emit_done", "_push_event", "emit_session_selection"):
        monkeypatch.setattr(f"personal_agent.transport.agui.transport.{name}", AsyncMock())


@asynccontextmanager
async def _fake_db_session(_mock_db: MagicMock) -> AsyncIterator[MagicMock]:
    yield _mock_db


def _repo() -> MagicMock:
    session = SimpleNamespace(session_id=uuid4(), messages=[], execution_profile="local")
    repo = MagicMock()
    repo.get = AsyncMock(return_value=session)
    repo.create = AsyncMock(return_value=session)
    repo.append_message = AsyncMock(return_value=None)
    return repo


def _assistant_message(repo: MagicMock) -> dict[str, Any]:
    appends = [
        c.args[1]
        for c in repo.append_message.await_args_list
        if c.args[1].get("role") == "assistant"
    ]
    assert len(appends) == 1
    message: dict[str, Any] = appends[0]
    return message


def _orchestrator(*, then_raise: bool = False) -> MagicMock:
    """A turn that keeps two notes, with one tool call started between them."""

    async def _handle(**_kwargs: object) -> dict[str, str]:
        assert record_turn_note("I will check the cache first.") is not None
        record_turn_event({"type": "TOOL_CALL_START", "data": {"tool_name": "web_search"}})
        assert record_turn_note("The cache is cold, so I will read the source.") is not None
        if then_raise:
            raise RuntimeError("the provider failed")
        return {"reply": "It was the cache.", "trace_id": "trace-1"}

    orchestrator = MagicMock()
    orchestrator.session_manager = MagicMock(get_session=MagicMock(return_value=None))
    orchestrator.handle_user_request = AsyncMock(side_effect=_handle)
    return orchestrator


_NOTES = [
    {"text": "I will check the cache first.", "tools_before": 0},
    {"text": "The cache is cold, so I will read the source.", "tools_before": 1},
]


async def _stream_turn(repo: MagicMock, orchestrator: MagicMock) -> None:
    with (
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch(
            "personal_agent.service.app.AsyncSessionLocal",
            side_effect=lambda: _fake_db_session(MagicMock()),
        ),
        patch("personal_agent.orchestrator.Orchestrator", return_value=orchestrator),
    ):
        await run_turn(
            session_id=str(uuid4()),
            message="hello",
            user_id=_USER.user_id,
            trace_id="trace-1",
        )


@pytest.mark.asyncio
async def test_the_direct_write_of_the_stream_turn_stores_the_notes() -> None:
    set_global_event_bus(NoOpBus())
    repo = _repo()

    await _stream_turn(repo, _orchestrator())

    message = _assistant_message(repo)
    assert message["content"] == "It was the cache."
    assert message["notes"] == _NOTES


@pytest.mark.asyncio
async def test_the_request_completed_event_carries_the_notes() -> None:
    redis_client = AsyncMock(spec=aioredis.Redis)
    redis_client.xadd = AsyncMock(return_value="1-0")
    set_global_event_bus(RedisStreamBus(redis_client))
    repo = _repo()

    await _stream_turn(repo, _orchestrator())

    payload = orjson.loads(redis_client.xadd.call_args[0][1]["data"])
    assert payload["notes"] == _NOTES
    assert payload["assistant_response"] == "It was the cache."


@pytest.mark.asyncio
async def test_a_turn_that_ended_in_an_error_keeps_the_notes_the_user_saw() -> None:
    set_global_event_bus(NoOpBus())
    repo = _repo()

    await _stream_turn(repo, _orchestrator(then_raise=True))

    message = _assistant_message(repo)
    assert message["content"].startswith("An error occurred")
    assert message["notes"] == _NOTES


@pytest.mark.asyncio
async def test_a_turn_without_notes_stores_no_key() -> None:
    set_global_event_bus(NoOpBus())
    repo = _repo()
    orchestrator = _orchestrator()
    orchestrator.handle_user_request = AsyncMock(return_value={"reply": "plain", "trace_id": "t"})

    await _stream_turn(repo, orchestrator)

    assert "notes" not in _assistant_message(repo)


# ── the consumer and the older path ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("with_notes", [True, False])
async def test_the_session_writer_stores_the_notes_of_the_event(with_notes: bool) -> None:
    repo = _repo()
    event = RequestCompletedEvent(
        trace_id="trace-1",
        session_id=str(uuid4()),
        assistant_response="answer",
        source_component="service.app",
        notes=[TurnNote(text="Checking.", tools_before=2)] if with_notes else None,
    )
    # The notes go through the same serialisation as the bus.
    event = RequestCompletedEvent.model_validate(
        orjson.loads(orjson.dumps(event.model_dump(mode="json")))
    )

    with (
        patch(
            "personal_agent.events.request_completed_handlers.AsyncSessionLocal",
            side_effect=lambda: _fake_db_session(MagicMock()),
        ),
        patch(
            "personal_agent.events.request_completed_handlers.SessionRepository",
            return_value=repo,
        ),
    ):
        await build_session_writer_handler()(event)

    stored = _assistant_message(repo)
    if with_notes:
        assert stored["notes"] == [{"text": "Checking.", "tools_before": 2}]
    else:
        assert "notes" not in stored


def test_an_event_of_an_older_publisher_has_no_notes() -> None:
    event = RequestCompletedEvent.model_validate(
        {
            "trace_id": "t",
            "session_id": "s",
            "assistant_response": "a",
            "source_component": "service.app",
        }
    )

    assert event.notes is None


@pytest.mark.asyncio
@patch("personal_agent.service.app.SessionRepository")
@patch("personal_agent.service.app.AsyncSessionLocal")
async def test_the_background_append_of_chat_stores_the_notes(
    mock_session_local: MagicMock, mock_repo_cls: MagicMock
) -> None:
    repo = _repo()
    mock_repo_cls.return_value = repo
    mock_session_local.side_effect = lambda: _fake_db_session(MagicMock())

    await asyncio.create_task(
        _append_assistant_message_background(
            uuid4(), "answer", "trace-1", notes=[TurnNote(text="Checking.", tools_before=0)]
        )
    )

    assert _assistant_message(repo)["notes"] == [{"text": "Checking.", "tools_before": 0}]


async def _chat_turn(repo: MagicMock) -> None:
    with (
        patch("personal_agent.service.app.SessionRepository", return_value=repo),
        patch("personal_agent.service.app.run_gateway_pipeline", new=AsyncMock()),
        patch("personal_agent.orchestrator.Orchestrator", return_value=_orchestrator()),
        patch(
            "personal_agent.service.app._resolve_session_selection",
            new=AsyncMock(return_value=("qwen3.8-flash-next", "stored")),
        ),
        patch(
            "personal_agent.service.repositories.session_model_selection_repository."
            "SessionModelSelectionRepository.upsert",
            new_callable=AsyncMock,
        ),
    ):
        await chat(
            message="hello",
            session_id=None,
            model=None,
            channel="CHAT",
            seshat_effort=None,
            request_user=_USER,
            db=AsyncMock(),
        )


@pytest.mark.asyncio
async def test_chat_hands_the_notes_to_its_background_write() -> None:
    set_global_event_bus(NoOpBus())
    repo = _repo()
    with patch(
        "personal_agent.service.app._append_assistant_message_background",
        new_callable=AsyncMock,
    ) as background:
        await _chat_turn(repo)
        await asyncio.sleep(0)

    notes = background.call_args.kwargs["notes"]
    assert [(n.text, n.tools_before) for n in notes] == [
        ("I will check the cache first.", 0),
        ("The cache is cold, so I will read the source.", 1),
    ]


@pytest.mark.asyncio
async def test_chat_publishes_the_notes_on_the_bus() -> None:
    redis_client = AsyncMock(spec=aioredis.Redis)
    redis_client.xadd = AsyncMock(return_value="1-0")
    set_global_event_bus(RedisStreamBus(redis_client))

    await _chat_turn(_repo())

    payload = orjson.loads(redis_client.xadd.call_args[0][1]["data"])
    assert payload["notes"] == _NOTES
