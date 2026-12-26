"""FRE-2007: the approval push goes to the owner's phone, so only a turn of the owner sends it.

The push carries "Allow once". A card of a second user must not reach the owner's phone, and no
code must exist that a push reply could answer such a card with. A card of the owner still sends
its push (FRE-1998), also when the turn goes on in a task that it started. With identities not
checked (dev, the eval stack) the push goes as before.
"""

# ruff: noqa: D103

from __future__ import annotations

import asyncio
import typing
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from personal_agent.config import settings
from personal_agent.owner_context import bind_owner_turn, reset_owner_turn
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.transport import AGUITransport, register_and_push_constraint
from personal_agent.transport.agui.ws_endpoint import WaiterMetadata
from personal_agent.transport.events import ConstraintPauseEvent

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
ORIGIN = "https://pwa.test.invalid"
REPLY = "https://ntfy.test.invalid/reply-topic-secret"


class _Clock:
    def __init__(self) -> None:
        self._gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        await self._gate.wait()

    def release(self) -> None:
        self._gate.set()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    fake = _Clock()
    monkeypatch.setattr(transport_mod, "_approval_push_sleep", fake.sleep, raising=False)
    monkeypatch.setattr(transport_mod, "_push_event", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    monkeypatch.setattr(settings, "approval_push_delay_seconds", 60.0)
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", REPLY)
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    ws_endpoint._get_or_create_cancel_event(SESSION)  # the app has opened a socket
    yield fake
    ws_endpoint._session_cancel_events.pop(SESSION, None)
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)


@pytest.fixture
def push(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "push_to_owner", mock, raising=False)
    return mock


async def _drain() -> None:
    for _ in range(3):
        await asyncio.gather(*list(transport_mod._approval_push_tasks), return_exceptions=True)
        for _ in range(5):
            await asyncio.sleep(0)


async def _ask() -> typing.Any:
    return await AGUITransport().request_tool_approval(
        request_id="req-1",
        trace_id="trace-1",
        session_id=SESSION,
        tool="bash",
        args={"command": "ls"},
        risk_level="high",
        reason="x",
        timeout_seconds=180.0,
    )


def _pause() -> tuple[ConstraintPauseEvent, WaiterMetadata]:
    options = ["keep", "other"]
    event = ConstraintPauseEvent(
        request_id="req-c",
        session_id=SESSION,
        trace_id="trace-1",
        constraint="artifact_builder",  # type: ignore[arg-type]
        context="c",
        options=options,
        default_option="keep",
        expires_at="2030-01-01T00:00:00+00:00",
    )
    return event, WaiterMetadata(
        constraint="artifact_builder", options=options, default_option="keep", created_at=0.0
    )


async def _card(kind: str, *, owner: bool, background: bool = False) -> asyncio.Task[typing.Any]:
    """Open a card of an approval or a constraint inside a turn that is, or is not, the owner's."""

    async def _open() -> typing.Any:
        if kind == "approval":
            return await _ask()
        event, meta = _pause()
        return await register_and_push_constraint(
            session_id=SESSION,
            request_id="req-c",
            event=event,
            metadata=meta,
            timeout_seconds=900.0,
        )

    token = bind_owner_turn(owner)
    try:
        if background:
            # The turn goes on in a task that it started, after the turn function moved on.
            async def _starter() -> asyncio.Task[typing.Any]:
                return asyncio.create_task(_open())

            task = await asyncio.create_task(_starter())
        else:
            task = asyncio.create_task(_open())
    finally:
        reset_owner_turn(token)
    for _ in range(5):
        await asyncio.sleep(0)
    return task


def _resolve(kind: str) -> None:
    if kind == "approval":
        waiter = ws_endpoint._session_approval_waiters[SESSION]["req-1"]
        waiter.payload = {"decision": "approve"}
    else:
        waiter = ws_endpoint._get_constraint_waiter(SESSION, "req-c")
        assert waiter is not None
        waiter.payload = {"decision": "keep", "resolution": "user_choice"}
    waiter.event.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "constraint"])
async def test_a_card_of_a_second_user_sends_no_push(
    kind: str, push: AsyncMock, clock: _Clock
) -> None:
    task = await _card(kind, owner=False)
    clock.release()  # the delay passes with the card still unanswered
    await _drain()
    push.assert_not_awaited()
    _resolve(kind)
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "constraint"])
@pytest.mark.parametrize("background", [False, True])
async def test_a_card_of_the_owner_still_sends_its_push(
    kind: str, background: bool, push: AsyncMock, clock: _Clock
) -> None:
    """The owner relies on the push (FRE-1998). A turn that goes on in a task keeps the mark."""
    task = await _card(kind, owner=True, background=background)
    clock.release()
    await _drain()
    push.assert_awaited_once()
    _resolve(kind)
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
async def test_a_card_of_a_second_user_issues_no_code_for_a_push_reply(
    push: AsyncMock, clock: _Clock
) -> None:
    """No push, so no code: a reply from the phone cannot answer the card."""
    from personal_agent.transport.agui import phone_approval

    issued: list[typing.Any] = []
    real = phone_approval.phone_approvals.issue

    def _spy(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        issued.append(args)
        return real(*args, **kwargs)

    phone_approval.phone_approvals.issue = _spy  # type: ignore[method-assign]
    try:
        task = await _card("approval", owner=False)
        clock.release()
        await _drain()
    finally:
        phone_approval.phone_approvals.issue = real  # type: ignore[method-assign]
    assert issued == []
    _resolve("approval")
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "constraint"])
async def test_with_identities_not_checked_the_push_goes_as_before(
    kind: str, push: AsyncMock, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "gateway_auth_enabled", False)
    task = await _card(kind, owner=False)
    clock.release()
    await _drain()
    push.assert_awaited_once()
    _resolve(kind)
    await asyncio.wait_for(task, timeout=2.0)
