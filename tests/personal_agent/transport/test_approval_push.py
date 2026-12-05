"""One owner push per pending tool approval (FRE-1817).

The phone can be asleep when the card is sent. The push tells the owner that a card waits. It
holds the tool name, the window and the session link. It never holds the arguments.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from personal_agent.config import settings
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.transport import AGUITransport

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b10"
MARKER = "ARG-MARKER-7f3a91c4"
ORIGIN = "https://pwa.test.invalid"


@pytest.fixture(autouse=True)
def _wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(transport_mod, "_push_event", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "pwa_public_origin", ORIGIN)
    yield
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


async def _ask_and_approve(window: float) -> Any:
    """Ask with ``window`` seconds, then answer approve as the owner would."""
    task = asyncio.create_task(_ask(timeout_seconds=window))
    await _let_tasks_run()
    waiter = ws_endpoint._session_approval_waiters[SESSION]["req-1"]
    waiter.payload = {"decision": "approve"}
    waiter.event.set()
    return await asyncio.wait_for(task, timeout=2.0)


class TestOnePushPerPendingApproval:
    """A waiting card sends one push, and only a card that someone waits on."""

    @pytest.mark.asyncio
    async def test_a_pending_approval_sends_exactly_one_push(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One push names the tool, the window and the session link."""
        push = AsyncMock(return_value=True)
        monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)
        _connected_before()

        decision = await _ask_and_approve(window=180.0)
        await _let_tasks_run()

        assert decision.decision == "approve"
        assert push.await_count == 1
        assert push.await_args is not None
        message = push.await_args.args[0]
        assert "start_dev_job" in message
        assert "3 minutes" in message
        assert f"{ORIGIN}/c/{SESSION}" in message

    @pytest.mark.asyncio
    async def test_the_push_holds_no_argument_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A seeded argument value never reaches the push."""
        push = AsyncMock(return_value=True)
        monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)
        _connected_before()

        await _ask()
        await _let_tasks_run()

        assert push.await_count == 1
        assert push.await_args is not None
        sent = " ".join(str(a) for a in push.await_args.args) + str(push.await_args.kwargs)
        assert MARKER not in sent

    @pytest.mark.asyncio
    async def test_no_push_when_no_client_ever_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Eval and /chat callers have no PWA: the call is refused at once, nobody waits."""
        push = AsyncMock(return_value=True)
        monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)

        decision = await _ask()
        await _let_tasks_run()

        assert decision.decision == "connection_lost"
        push.assert_not_awaited()


class TestAPushFailureNeverTouchesTheApproval:
    """The push is fire and forget."""

    @pytest.mark.asyncio
    async def test_a_raising_push_leaves_the_decision_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A push that raises changes nothing in the decision."""
        push = AsyncMock(side_effect=RuntimeError("ntfy down"))
        monkeypatch.setattr(transport_mod, "push_to_owner", push, raising=False)
        _connected_before()

        decision = await _ask()
        await _let_tasks_run()

        assert decision.decision == "timeout"
        assert push.await_count == 1

    @pytest.mark.asyncio
    async def test_a_hanging_push_does_not_delay_the_approval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A push that never ends does not delay the decision."""

        async def _hang(*_a: Any, **_k: Any) -> bool:
            await asyncio.sleep(30)
            return True

        monkeypatch.setattr(transport_mod, "push_to_owner", _hang, raising=False)
        _connected_before()

        decision = await asyncio.wait_for(_ask(), timeout=2.0)

        assert decision.decision == "timeout"

    @pytest.mark.asyncio
    async def test_a_user_answer_still_resolves_the_card(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The owner answer resolves the card while the push fails."""
        monkeypatch.setattr(
            transport_mod,
            "push_to_owner",
            AsyncMock(side_effect=RuntimeError("ntfy down")),
            raising=False,
        )
        _connected_before()

        decision = await _ask_and_approve(window=5.0)

        assert decision.decision == "approve"
