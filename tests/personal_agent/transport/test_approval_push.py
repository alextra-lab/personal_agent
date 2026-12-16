"""One owner push per pending tool approval (FRE-1817), after a delay (FRE-1821).

The phone can be asleep when the card is sent. The push tells the owner that a card waits. It
holds the tool name, the window and the session link. It never holds the arguments.

The push waits ``approval_push_delay_seconds`` after the card, and goes only if the approval is
still pending then. The tests drive the clock: the patched sleep records the delay and waits for
``clock.release()``, which stands for the delay having passed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.config import settings
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.transport import AGUITransport

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
MARKER = "ARG-MARKER-7f3a91c4"
ORIGIN = "https://pwa.test.invalid"


class _Clock:
    """A fake clock for the push delay: the wait ends when the test calls ``release``."""

    def __init__(self) -> None:
        self.requested: list[float] = []
        self._gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        await self._gate.wait()

    def release(self) -> None:
        """The delay has passed."""
        self._gate.set()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    """Drive the push delay with a fake clock and keep the card event off the wire."""
    fake = _Clock()
    monkeypatch.setattr(transport_mod, "_approval_push_sleep", fake.sleep, raising=False)
    monkeypatch.setattr(transport_mod, "_push_event", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    yield fake
    ws_endpoint._session_cancel_events.pop(SESSION, None)
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)


def _connected_before() -> None:
    """Make the session look like one that has opened a socket (a card waits for it)."""
    ws_endpoint._get_or_create_cancel_event(SESSION)


async def _ask(timeout_seconds: float = 0.05) -> Any:
    return await AGUITransport().request_tool_approval(
        request_id="req-1",
        trace_id="trace-1",
        session_id=SESSION,
        tool="start_dev_job",
        args={"task": MARKER, "path": f"/x/{MARKER}"},
        risk_level="high",
        reason="coding agent",
        timeout_seconds=timeout_seconds,
    )


async def _let_tasks_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _start(window: float) -> asyncio.Task[Any]:
    """Send the card and wait for it to be pending. The caller owns the task."""
    return asyncio.create_task(_ask(timeout_seconds=window))


def _answer(decision: str) -> None:
    """Answer the pending card as the owner would."""
    waiter = ws_endpoint._session_approval_waiters[SESSION]["req-1"]
    waiter.payload = {"decision": decision}
    waiter.event.set()


def _mock_push(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> AsyncMock:
    push = AsyncMock(**kwargs) if kwargs else AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)
    return push


async def _drain() -> None:
    """Let the push task, and any task it starts, run to its end."""
    for _ in range(3):
        await asyncio.gather(*list(transport_mod._approval_push_tasks), return_exceptions=True)
        await _let_tasks_run()


class TestThePushWaitsForTheDelay:
    """The push goes only for a card that is still unanswered when the delay ends."""

    @pytest.mark.asyncio
    async def test_the_delay_is_the_setting_and_defaults_to_60(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """The wait is ``approval_push_delay_seconds``, 60 by default."""
        assert type(settings).model_fields["approval_push_delay_seconds"].default == 60.0
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        _answer("approve")
        await task
        await _drain()

        assert clock.requested == [settings.approval_push_delay_seconds]
        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_card_answered_before_the_delay_sends_no_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """AC-1: answered at 30 s, then the 60 s pass: no push."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        push.assert_not_awaited()  # the card is out, the push has not gone
        _answer("approve")
        decision = await asyncio.wait_for(task, timeout=2.0)
        clock.release()  # the 60 s pass
        await _drain()

        assert decision.decision == "approve"
        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_denied_card_sends_no_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """A deny is an answer too."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        _answer("deny")
        await task
        clock.release()
        await _drain()

        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unanswered_card_sends_exactly_one_push_at_the_delay(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """AC-1: not answered at 60 s: one push with the tool, the window and the link."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        push.assert_not_awaited()  # nothing at the moment of the card
        clock.release()  # the 60 s pass, the card is still pending
        await _drain()

        assert push.await_count == 1
        assert push.await_args is not None
        message = push.await_args.args[0]
        assert "start_dev_job" in message
        assert "2 minutes" in message  # a 180 s card, pushed at 60 s: 120 s are left
        assert f"{ORIGIN}/c/{SESSION}" in message
        assert not task.done()  # the approval still waits for the owner
        _answer("approve")
        decision = await asyncio.wait_for(task, timeout=2.0)
        assert decision.decision == "approve"
        assert push.await_count == 1

    @pytest.mark.asyncio
    async def test_the_push_holds_no_argument_value(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """A seeded argument value never reaches the push."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        clock.release()
        await _drain()
        _answer("deny")
        await task

        assert push.await_count == 1
        assert push.await_args is not None
        sent = " ".join(str(a) for a in push.await_args.args) + str(push.await_args.kwargs)
        assert MARKER not in sent

    @pytest.mark.asyncio
    async def test_a_card_that_times_out_sends_no_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """AC-2: the card times out before the delay: no push."""
        push = _mock_push(monkeypatch)
        _connected_before()

        decision = await asyncio.wait_for(_ask(timeout_seconds=0.05), timeout=2.0)
        clock.release()
        await _drain()

        assert decision.decision == "timeout"
        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_card_that_loses_its_connection_sends_no_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """AC-2: the approval ends with connection_lost before the delay: no push."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        _answer("connection_lost")
        decision = await asyncio.wait_for(task, timeout=2.0)
        clock.release()
        await _drain()

        assert decision.decision == "connection_lost"
        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_cancelled_turn_sends_no_push(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """The turn is cancelled while the card waits: the wait ends, no push."""
        push = _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _drain()
        clock.release()
        await _drain()

        push.assert_not_awaited()
        assert not transport_mod._approval_push_tasks

    @pytest.mark.asyncio
    async def test_the_wait_ends_with_the_approval(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """The wait task does not outlive the approval, even if the clock never runs."""
        _mock_push(monkeypatch)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        assert len(transport_mod._approval_push_tasks) == 1
        _answer("approve")
        await task
        await _drain()

        assert not transport_mod._approval_push_tasks

    @pytest.mark.asyncio
    async def test_no_push_when_no_client_ever_connected(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """Eval and /chat callers have no PWA: the call is refused at once, nobody waits."""
        push = _mock_push(monkeypatch)

        decision = await _ask()
        clock.release()
        await _drain()

        assert decision.decision == "connection_lost"
        assert clock.requested == []
        push.assert_not_awaited()


class TestAPushFailureNeverTouchesTheApproval:
    """The push is fire and forget."""

    @pytest.mark.asyncio
    async def test_a_raising_push_is_logged_and_leaves_the_decision_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """A push that raises is logged. The approval still resolves on its own terms."""
        push = _mock_push(monkeypatch, side_effect=RuntimeError("ntfy down"))
        warn = MagicMock()
        monkeypatch.setattr(transport_mod.log, "warning", warn)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        clock.release()
        await _drain()
        assert not task.done()
        _answer("approve")
        decision = await asyncio.wait_for(task, timeout=2.0)

        assert decision.decision == "approve"
        assert push.await_count == 1
        warn.assert_called_once()
        assert warn.call_args.args[0] == "transport.approval_push_failed"

    @pytest.mark.asyncio
    async def test_a_hanging_push_does_not_delay_the_approval(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """A push that never ends does not delay the decision."""

        async def _hang(*_a: Any, **_k: Any) -> bool:
            await asyncio.sleep(30)
            return True

        monkeypatch.setattr(transport_mod, "push_to_owner", _hang, raising=False)
        _connected_before()

        task = _start(window=180.0)
        await _let_tasks_run()
        clock.release()
        await _let_tasks_run()  # the push is now hanging
        _answer("approve")
        decision = await asyncio.wait_for(task, timeout=2.0)
        await _drain()

        assert decision.decision == "approve"

    @pytest.mark.asyncio
    async def test_the_wait_never_delays_the_decision(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock
    ) -> None:
        """The clock never runs, and a timeout still resolves the card at its own time."""
        _mock_push(monkeypatch)
        _connected_before()

        decision = await asyncio.wait_for(_ask(), timeout=2.0)

        assert decision.decision == "timeout"


class TestThePushWordsFollowTheCard:
    """FRE-1874: the card of ask_owner is a question, so the push does not ask for an approval."""

    def test_an_ask_owner_card_says_a_question_waits(self) -> None:
        """The line names a question, not an approval, and not the tool."""
        message = transport_mod._approval_push_message(
            tool="ask_owner", session_id=SESSION, timeout_seconds=120.0
        )

        assert message.startswith("Seshat has a question for you.")
        assert "approval" not in message
        assert "ask_owner" not in message
        assert "2 minutes" in message
        assert f"{ORIGIN}/c/{SESSION}" in message

    def test_any_other_card_still_asks_for_an_approval(self) -> None:
        """Another tool keeps the approval wording."""
        message = transport_mod._approval_push_message(
            tool="start_dev_job", session_id=SESSION, timeout_seconds=120.0
        )

        assert message.startswith("Seshat needs your approval for start_dev_job.")
