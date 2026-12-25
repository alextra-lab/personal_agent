# ruff: noqa: D101, D103
"""FRE-1998 part C: a constraint card sends the same delayed owner push, with "Open" only.

Before this, only approval cards sent a push. The model question ran out unseen, and the paid
default built. The tests drive the clock like ``test_budget_push.py``: the patched sleep stands for
the push delay. The push is a mock; nothing goes to a real topic.
"""

from __future__ import annotations

import asyncio
import typing
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from personal_agent.config import settings
from personal_agent.orchestrator.constraint_options import CONSTRAINT_OPTIONS
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.constraint_push import (
    CONSTRAINT_PUSH_SENTENCES,
    constraint_push_message,
)
from personal_agent.transport.agui.transport import register_and_push_constraint
from personal_agent.transport.agui.ws_endpoint import WaiterMetadata
from personal_agent.transport.events import ConstraintName, ConstraintPauseEvent

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
ORIGIN = "https://pwa.test.invalid"
LINK = f"{ORIGIN}/c/{SESSION}"
REPLY = "https://ntfy.test.invalid/reply-topic-secret"
CARD_TEXT_MARKER = "CARD-TEXT-MARKER-5d0c71"
OPTION_MARKER = "option-marker-3c8e"


class _Clock:
    def __init__(self) -> None:
        self.requested: list[float] = []
        self._gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        await self._gate.wait()

    def release(self) -> None:
        self._gate.set()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    fake = _Clock()
    monkeypatch.setattr(transport_mod, "_approval_push_sleep", fake.sleep, raising=False)
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    monkeypatch.setattr(settings, "approval_push_delay_seconds", 60.0)
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", REPLY)
    monkeypatch.setattr(settings, "owner_ntfy_url", "https://ntfy.test.invalid/push-topic-secret")
    # The owner is behind the card: the app has opened a socket for this session before.
    ws_endpoint._get_or_create_cancel_event(SESSION)
    yield fake
    ws_endpoint._session_cancel_events.pop(SESSION, None)


@pytest.fixture
def push(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "push_to_owner", mock, raising=False)
    return mock


@pytest.fixture(autouse=True)
def stored_event(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The card event goes nowhere: the test is about the push."""
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "_push_event", mock)
    return mock


async def _drain() -> None:
    for _ in range(3):
        await asyncio.gather(*list(transport_mod._approval_push_tasks), return_exceptions=True)
        for _ in range(5):
            await asyncio.sleep(0)


def _pause(constraint: str, request_id: str) -> tuple[ConstraintPauseEvent, WaiterMetadata]:
    options = ["keep", OPTION_MARKER]
    event = ConstraintPauseEvent(
        request_id=request_id,
        session_id=SESSION,
        trace_id="trace-1",
        constraint=constraint,  # type: ignore[arg-type]
        context=CARD_TEXT_MARKER,
        options=options,
        default_option=options[0],
        expires_at="2030-01-01T00:00:00+00:00",
    )
    meta = WaiterMetadata(
        constraint=constraint, options=options, default_option="keep", created_at=0.0
    )
    return event, meta


async def _open_card(
    constraint: str, request_id: str, timeout: float = 900.0
) -> asyncio.Task[dict[str, typing.Any]]:
    event, meta = _pause(constraint, request_id)
    task = asyncio.create_task(
        register_and_push_constraint(
            session_id=SESSION,
            request_id=request_id,
            event=event,
            metadata=meta,
            timeout_seconds=timeout,
        )
    )
    for _ in range(5):
        await asyncio.sleep(0)
    return task


def _answer(request_id: str) -> None:
    waiter = ws_endpoint._get_constraint_waiter(SESSION, request_id)
    assert waiter is not None
    waiter.payload = {"decision": "keep", "resolution": "user_choice"}
    waiter.event.set()


# -- the table ---------------------------------------------------------------------------------


def test_every_constraint_has_a_fixed_sentence() -> None:
    names = set(typing.get_args(ConstraintName))
    assert names == set(CONSTRAINT_PUSH_SENTENCES)
    # A computed constraint (the model question) is not in the static table of options.
    assert set(CONSTRAINT_OPTIONS) <= names
    assert "artifact_builder" in names


@pytest.mark.parametrize("constraint", sorted(CONSTRAINT_PUSH_SENTENCES))
def test_the_message_is_the_sentence_the_time_and_the_link_only(constraint: str) -> None:
    text = constraint_push_message(constraint, SESSION, 840.0)
    assert text == (
        f"{CONSTRAINT_PUSH_SENTENCES[constraint]} The card stays open for 14 minutes. {LINK}"
    )


def test_an_unknown_constraint_gets_a_generic_sentence_and_no_name() -> None:
    text = constraint_push_message("something; new", SESSION, 30.0)
    assert "something" not in text
    assert text.endswith(f"The card stays open for 30 s. {LINK}")


# -- the push ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("constraint", sorted(CONSTRAINT_PUSH_SENTENCES))
async def test_an_unanswered_card_sends_one_push_with_open_only(
    constraint: str, clock: _Clock, push: AsyncMock
) -> None:
    task = await _open_card(constraint, "req-1")
    clock.release()
    await _drain()

    push.assert_awaited_once()
    args, kwargs = push.await_args.args, push.await_args.kwargs
    assert args[0] == constraint_push_message(constraint, SESSION, 900.0 - 60.0)
    assert kwargs["actions"] == f"view, Open, {LINK}"
    assert clock.requested == [60.0]
    sent = repr(push.await_args)
    for hidden in (CARD_TEXT_MARKER, OPTION_MARKER, "req-1", REPLY):
        assert hidden not in sent
    _answer("req-1")
    await task


@pytest.mark.asyncio
async def test_a_card_answered_in_the_delay_sends_no_push(clock: _Clock, push: AsyncMock) -> None:
    task = await _open_card("artifact_builder", "req-2")
    _answer("req-2")
    await task
    clock.release()
    await _drain()

    push.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_cancelled_turn_ends_the_wait_for_the_push(clock: _Clock, push: AsyncMock) -> None:
    task = await _open_card("attachment_cost", "req-3")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    clock.release()
    await _drain()

    push.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_card_with_no_time_left_after_the_delay_sends_no_push(
    clock: _Clock, push: AsyncMock
) -> None:
    task = await _open_card("tool_iteration_limit", "req-4", timeout=45.0)
    clock.release()
    await _drain()

    push.assert_not_awaited()
    assert clock.requested == []
    _answer("req-4")
    await task


@pytest.mark.asyncio
async def test_without_a_reply_url_the_push_is_plain(
    clock: _Clock, push: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", None)
    task = await _open_card("spend_threshold", "req-5")
    clock.release()
    await _drain()

    push.assert_awaited_once()
    assert "actions" not in push.await_args.kwargs
    _answer("req-5")
    await task
