# ruff: noqa: D101, D103
"""One owner push per unanswered budget question, after a delay (ADR-0159 A5, AC-15; FRE-1826).

The budget question of a dev-agent job uses the same helper as the approval card (FRE-1821). The
tests drive the clock: the patched sleep records the delay and waits for ``clock.release()``,
which stands for the delay having passed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from personal_agent.config import settings
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui.transport import notify_owner_of_budget_question

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
TASK_MARKER = "TASK-MARKER-91c4"
ORIGIN = "https://pwa.test.invalid"


class _Clock:
    def __init__(self) -> None:
        self.requested: list[float] = []
        self._gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        await self._gate.wait()

    def release(self) -> None:
        self._gate.set()


class _Question:
    """The question of a job: pending until the owner answers."""

    def __init__(self) -> None:
        self.pending = True
        self.reads = 0

    async def still_pending(self) -> bool:
        self.reads += 1
        return self.pending


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    fake = _Clock()
    monkeypatch.setattr(transport_mod, "_approval_push_sleep", fake.sleep, raising=False)
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    yield fake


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


def _ask(question: _Question) -> asyncio.Task[None]:
    return notify_owner_of_budget_question(
        session_id=SESSION,
        step=2,
        extend_usd="5.00",
        window_seconds=900.0,
        trace_id="trace-1",
        still_pending=question.still_pending,
    )


@pytest.mark.asyncio
async def test_the_push_waits_the_delay_of_the_setting(clock: _Clock, push: AsyncMock) -> None:
    _ask(_Question())
    for _ in range(5):
        await asyncio.sleep(0)
    assert clock.requested == [settings.approval_push_delay_seconds]
    assert settings.approval_push_delay_seconds == 60.0
    push.assert_not_awaited()
    clock.release()
    await _drain()


@pytest.mark.asyncio
async def test_a_question_answered_inside_the_delay_sends_no_push(
    clock: _Clock, push: AsyncMock
) -> None:
    question = _Question()
    _ask(question)
    for _ in range(5):
        await asyncio.sleep(0)
    question.pending = False  # the owner answers at second 59
    clock.release()
    await _drain()
    push.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unanswered_question_sends_exactly_one_push(
    clock: _Clock, push: AsyncMock
) -> None:
    question = _Question()
    _ask(question)
    for _ in range(5):
        await asyncio.sleep(0)
    clock.release()
    await _drain()
    await _drain()
    push.assert_awaited_once()
    assert question.reads == 1  # it reads the question once: no second check, no second push


@pytest.mark.asyncio
async def test_the_push_names_the_amount_the_window_and_the_session_but_no_task_text(
    clock: _Clock, push: AsyncMock
) -> None:
    _ask(_Question())
    for _ in range(5):
        await asyncio.sleep(0)
    clock.release()
    await _drain()
    [(message,), kwargs] = push.await_args  # type: ignore[misc]
    assert "5.00" in message
    assert f"{ORIGIN}/c/{SESSION}" in message
    assert "14 minutes" in message  # 900 s window, 60 s delay: 840 s left
    assert TASK_MARKER not in message
    assert kwargs == {"trace_id": "trace-1"}


@pytest.mark.asyncio
async def test_a_failed_read_of_the_question_sends_no_push_and_raises_nothing(
    clock: _Clock, push: AsyncMock
) -> None:
    async def broken() -> bool:
        raise RuntimeError("database down")

    task = notify_owner_of_budget_question(
        session_id=SESSION,
        step=1,
        extend_usd="5.00",
        window_seconds=900.0,
        trace_id="trace-1",
        still_pending=broken,
    )
    for _ in range(5):
        await asyncio.sleep(0)
    clock.release()
    await _drain()
    assert task.done() and task.exception() is None
    push.assert_not_awaited()
