"""FRE-1997 (stage 1) — the chat turn body, for a turn that the server started with waiting messages.

The body is run through the request-task registry with its collaborators replaced (the pattern of
``tests/test_service/test_chat_stream_request_completed.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.events.bus import NoOpBus, get_event_bus, set_global_event_bus
from personal_agent.service import app as app_module
from tests._helpers.request_tasks import run_turn

_USER_ID = uuid4()


@asynccontextmanager
async def _fake_db(_db: MagicMock) -> AsyncIterator[MagicMock]:
    yield _db


@pytest.fixture(autouse=True)
def _isolation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    original = get_event_bus()
    set_global_event_bus(NoOpBus())
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.open_turn", AsyncMock(return_value=None)
    )
    yield
    set_global_event_bus(original)


def _orchestrator(reply: dict[str, Any]) -> MagicMock:
    session_manager = MagicMock()
    session_manager.get_session.return_value = None
    orchestrator = MagicMock()
    orchestrator.session_manager = session_manager
    orchestrator.handle_user_request = AsyncMock(return_value=reply)
    return orchestrator


class _Harness:
    """Patches around one run of the turn body, and what they saw."""

    def __init__(self, reply: dict[str, Any], append_error: Exception | None = None) -> None:
        self.reply = reply
        self.append_error = append_error
        self.announce = AsyncMock()
        self.revert = AsyncMock(return_value=2)
        self.snapshot = AsyncMock()
        self.settle = AsyncMock()
        self.repo = MagicMock()

    async def run(self, **kwargs: Any) -> None:
        """Run."""
        session_id = uuid4()
        session = SimpleNamespace(session_id=session_id, messages=[], execution_profile="local")
        self.repo.get = AsyncMock(return_value=session)

        async def append(_sid: Any, message: dict[str, Any]) -> None:
            """Append."""
            if self.append_error is not None and message.get("role") == "user":
                raise self.append_error

        self.repo.append_message = AsyncMock(side_effect=append)
        with (
            patch(
                "personal_agent.service.app._validate_attachments", new=AsyncMock(return_value=[])
            ),
            patch("personal_agent.transport.agui.transport.emit_done", new=AsyncMock()),
            patch("personal_agent.transport.agui.transport._push_event", new=AsyncMock()),
            patch("personal_agent.transport.agui.transport.emit_queue_turn_started", self.announce),
            patch(
                "personal_agent.orchestrator.Orchestrator", return_value=_orchestrator(self.reply)
            ),
            patch("personal_agent.service.app.SessionRepository", return_value=self.repo),
            patch("personal_agent.service.app.AsyncSessionLocal") as local,
            patch.object(app_module, "list_open", AsyncMock(return_value=[])),
            patch.object(app_module, "revert_claim", self.revert),
            patch.object(app_module, "snapshot_to_client", self.snapshot),
            patch.object(app_module, "_settle_queue_at_turn_end", self.settle),
        ):
            local.side_effect = lambda: _fake_db(MagicMock())
            await run_turn(
                session_id=str(session_id),
                user_id=_USER_ID,
                trace_id=uuid4().hex,
                **kwargs,
            )


@pytest.mark.asyncio
async def test_a_queued_turn_tells_the_client_its_user_message_and_the_ids_it_took() -> None:
    """A queued turn tells the client its user message and the ids it took."""
    harness = _Harness({"reply": "done"})
    await harness.run(message="first\n\nsecond", queued_message_ids=("m1", "m2"))
    harness.announce.assert_awaited_once()
    kwargs = harness.announce.await_args.kwargs
    assert kwargs["text"] == "first\n\nsecond"
    assert list(kwargs["message_ids"]) == ["m1", "m2"]
    harness.revert.assert_not_awaited()  # the message was stored, so nothing goes back to drafts


@pytest.mark.asyncio
async def test_an_ordinary_turn_announces_nothing() -> None:
    """An ordinary turn announces nothing."""
    harness = _Harness({"reply": "done"})
    await harness.run(message="hello")
    harness.announce.assert_not_awaited()
    harness.revert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_queued_turn_that_cannot_store_its_message_gives_the_rows_back_as_drafts() -> None:
    """A queued turn that cannot store its message gives the rows back as drafts."""
    harness = _Harness({"reply": "done"}, append_error=RuntimeError("database down"))
    await harness.run(message="lost?", queued_message_ids=("m1",))
    harness.revert.assert_awaited_once()
    harness.snapshot.assert_awaited_once()  # the client is told, so that it shows the drafts
    harness.announce.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_end_of_every_turn_hands_its_facts_to_the_queue() -> None:
    """The end of every turn hands its facts to the queue."""
    harness = _Harness({"reply": "sorry", "error_category": "provider_error"})
    await harness.run(message="hello")
    harness.settle.assert_awaited_once()
    kwargs = harness.settle.await_args.kwargs
    assert kwargs["error_category"] == "provider_error"
    assert kwargs["launch"].user_id == _USER_ID
    assert kwargs["launch"].client_timezone is None  # a position or a zone is never invented


@pytest.mark.asyncio
async def test_a_turn_that_failed_hands_over_an_unclean_outcome() -> None:
    """A turn that failed hands over an unclean outcome."""
    harness = _Harness({"reply": "x"})
    harness.append_error = RuntimeError("boom")
    await harness.run(message="hello")
    assert harness.settle.await_args.kwargs["outcome_clean"] is False


def test_the_switch_is_off_by_default() -> None:
    """The switch is off by default."""
    assert type(settings).model_fields["queued_messages_enabled"].default is False
