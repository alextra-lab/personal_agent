"""FRE-1997 (stage 2) — how a running turn takes a message, as the service wires it. No database.

``_midturn_feed`` builds the two callables that the orchestrator gets. The tests fake the store
and the transport, and read what the callables do: who gets no taker, when a take is refused, what
the client hears after a take and after a call that never returned.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from personal_agent.config import settings
from personal_agent.orchestrator.types import MidTurnBatch
from personal_agent.service import app as app_module
from personal_agent.service.queued_messages import TurnLaunch
from personal_agent.transport.agui import turn_hold

_SESSION = str(uuid4())
_USER = uuid4()
_BATCH = MidTurnBatch(ids=("q1", "q2"), text="one\n\ntwo")


@pytest.fixture(autouse=True)
def _switches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "queued_messages_enabled", True)
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    yield


def _feed(probe: bool = False) -> tuple[object, object]:
    return app_module._midturn_feed(
        session_id=_SESSION, user_id=_USER, trace_id="trace-1", started_at=100.0, probe_turn=probe
    )


def test_the_probe_identity_gets_no_taker() -> None:
    """The probe identity reaches no queue route, so its turn takes nothing."""
    assert _feed(probe=True) == (None, None)


@pytest.mark.parametrize("switch", ["queued_messages_enabled", "conversation_keep_tool_results"])
def test_a_switch_that_is_off_gives_no_taker(switch: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the queue off, or with the kept results off, no message reaches the running turn."""
    monkeypatch.setattr(settings, switch, False)
    assert _feed() == (None, None)


@pytest.mark.asyncio
async def test_a_take_stores_lists_and_tells_the_client() -> None:
    """After a take the client hears the new list, so Edit and Delete leave the screen."""
    store = AsyncMock(return_value=_BATCH)
    snapshot = AsyncMock()
    with (
        patch.object(app_module, "take_running_turn", store),
        patch.object(app_module, "list_open", AsyncMock(return_value=["list"])),
        patch.object(app_module, "snapshot_to_client", snapshot),
        patch.object(turn_hold, "stopped_since", lambda *_a: False),
        patch.object(turn_hold, "card_unanswered_since", lambda *_a: False),
    ):
        take, _ = _feed()
        assert take is not None
        got = await take(2000)  # type: ignore[operator]
    assert got == _BATCH
    store.assert_awaited_once_with(UUID(_SESSION), _USER, "trace-1", 2000)
    snapshot.assert_awaited_once_with(_SESSION, ["list"])


@pytest.mark.asyncio
async def test_a_failing_list_event_never_fails_the_take() -> None:
    """The take is stored already. A fault of the best-effort event must not lose it."""
    with (
        patch.object(app_module, "take_running_turn", AsyncMock(return_value=_BATCH)),
        patch.object(app_module, "list_open", AsyncMock(side_effect=RuntimeError("down"))),
        patch.object(app_module, "snapshot_to_client", AsyncMock()),
        patch.object(turn_hold, "stopped_since", lambda *_a: False),
        patch.object(turn_hold, "card_unanswered_since", lambda *_a: False),
    ):
        take, _ = _feed()
        assert await take(2000) == _BATCH  # type: ignore[operator]


@pytest.mark.asyncio
@pytest.mark.parametrize("fact", ["stopped_since", "card_unanswered_since"])
async def test_no_take_after_stop_or_an_unanswered_card(fact: str) -> None:
    """The messages stay waiting and become drafts at the end of the turn, as in stage 1."""
    store = AsyncMock(return_value=_BATCH)
    facts = {"stopped_since": False, "card_unanswered_since": False, fact: True}
    with (
        patch.object(app_module, "take_running_turn", store),
        patch.object(turn_hold, "stopped_since", lambda *_a: facts["stopped_since"]),
        patch.object(
            turn_hold, "card_unanswered_since", lambda *_a: facts["card_unanswered_since"]
        ),
    ):
        take, _ = _feed()
        assert await take(2000) is None  # type: ignore[operator]
    store.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_confirm_marks_the_rows_read_and_tells_the_client_that_the_call_returned() -> (
    None
):
    """The call that held the messages returned: the bubble may say that Seshat read it."""
    mark = AsyncMock(return_value=2)
    emit = AsyncMock(return_value=True)
    with (
        patch.object(app_module, "mark_read", mark),
        patch("personal_agent.transport.agui.transport.emit_queued_message_read", emit),
    ):
        _, confirm = _feed()
        assert confirm is not None
        await confirm(_BATCH)  # type: ignore[operator]
    mark.assert_awaited_once_with(UUID(_SESSION), _USER, _BATCH.ids)
    emit.assert_awaited_once_with(
        session_id=_SESSION, trace_id="trace-1", message_ids=_BATCH.ids, text=_BATCH.text
    )


def _launch() -> TurnLaunch:
    return TurnLaunch(
        session_id=_SESSION,
        user_id=_USER,
        user_email="x@example.invalid",
        user_display_name=None,
        probe_turn=False,
        client_timezone=None,
    )


@pytest.mark.asyncio
async def test_the_end_of_a_turn_closes_a_message_that_no_call_returned_for_and_tells_the_client() -> (
    None
):
    """Stop, an error or a time-out during the call: the bubble comes, and says only "sent"."""
    emit = AsyncMock(return_value=True)
    snapshot = AsyncMock()
    with (
        patch.object(app_module, "settle_unread", AsyncMock(return_value=[_BATCH])),
        patch.object(app_module, "list_open", AsyncMock(return_value=[])),
        patch.object(app_module, "snapshot_to_client", snapshot),
        patch.object(app_module, "end_of_turn", AsyncMock()),
        patch("personal_agent.transport.agui.transport.emit_queued_message_read", emit),
    ):
        await app_module._settle_queue_at_turn_end(
            launch=_launch(),
            trace_id="trace-1",
            request_record_started_at=100.0,
            outcome_clean=False,
            error_category=None,
            event_types=frozenset(),
        )
    emit.assert_awaited_once_with(
        session_id=_SESSION,
        trace_id="trace-1",
        message_ids=_BATCH.ids,
        text=_BATCH.text,
        read=False,
    )
    snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_turn_with_nothing_left_unread_sends_no_extra_event() -> None:
    """The normal case: every call returned, so nothing is closed and nothing is sent."""
    emit = AsyncMock(return_value=True)
    with (
        patch.object(app_module, "settle_unread", AsyncMock(return_value=[])),
        patch.object(app_module, "end_of_turn", AsyncMock()),
        patch("personal_agent.transport.agui.transport.emit_queued_message_read", emit),
    ):
        await app_module._settle_queue_at_turn_end(
            launch=_launch(),
            trace_id="trace-1",
            request_record_started_at=100.0,
            outcome_clean=True,
            error_category=None,
            event_types=frozenset(),
        )
    emit.assert_not_awaited()
