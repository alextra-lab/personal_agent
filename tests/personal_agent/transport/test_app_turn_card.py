# ruff: noqa: D101, D102, D103
"""FRE-1998 part C: a turn that the app started has an owner behind it, with no socket open.

The owner's live test failed: a new conversation, the phone locked before the app opened its
socket. The approval was refused at once (``never_connected``), with no push. A turn that the
app started through ``/chat/stream`` now marks itself, so its cards wait and the push goes out.
An eval, a ``/chat`` turn and a probe turn keep the refusal, and a probe turn never pushes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from personal_agent.app_turn_context import bind_app_turn, reset_app_turn
from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode, ToolPolicy
from personal_agent.governance.session_rules import clear_session_rules
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.transport.agui import transport as transport_mod
from personal_agent.transport.agui import ws_endpoint
from personal_agent.transport.agui.phone_approval import PhoneApprovalRegistry
from personal_agent.transport.agui.transport import AGUITransport, register_and_push_constraint
from personal_agent.transport.agui.ws_endpoint import WaiterMetadata
from personal_agent.transport.events import ConstraintPauseEvent
from tests._helpers.permissions import use_rules

SESSION = "6d1b0c52-31b0-4e55-a2c8-2f6a3f1a9b12"
ORIGIN = "https://pwa.test.invalid"
REPLY = "https://ntfy.test.invalid/reply-topic-secret"
PUSH_URL = "https://ntfy.test.invalid/push-topic-secret"
TOOL = "create_linear_issue"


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
    monkeypatch.setattr(settings, "owner_ntfy_url", PUSH_URL)
    monkeypatch.setattr(settings, "owner_ntfy_reply_url", REPLY)
    monkeypatch.setattr(settings, "approval_push_delay_seconds", 60.0)
    yield fake
    ws_endpoint._session_cancel_events.pop(SESSION, None)
    ws_endpoint._approval_gap_expired.discard(SESSION)
    ws_endpoint._session_approval_waiters.pop(SESSION, None)
    ws_endpoint._session_constraint_waiters.pop(SESSION, None)


@pytest_asyncio.fixture
async def registry(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PhoneApprovalRegistry]:
    reg = PhoneApprovalRegistry()

    async def _idle() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(reg, "_run", _idle)
    monkeypatch.setattr(transport_mod, "phone_approvals", reg)
    yield reg
    await reg.stop()


@pytest.fixture
def push(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(transport_mod, "push_to_owner", mock, raising=False)
    return mock


@contextmanager
def _app_turn() -> Iterator[None]:
    token = bind_app_turn()
    try:
        yield
    finally:
        reset_app_turn(token)


@contextmanager
def _probe_turn() -> Iterator[None]:
    token = bind_probe_turn(True)
    try:
        yield
    finally:
        reset_probe_turn(token)


async def _let_run() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _drain() -> None:
    for _ in range(3):
        await asyncio.gather(*list(transport_mod._approval_push_tasks), return_exceptions=True)
        await _let_run()


def _ask(window: float = 180.0) -> asyncio.Task[Any]:
    return asyncio.create_task(
        AGUITransport().request_tool_approval(
            request_id="req-1",
            trace_id="trace-1",
            session_id=SESSION,
            tool=TOOL,
            args={"title": "x"},
            risk_level="high",
            reason="r",
            timeout_seconds=window,
        )
    )


# -- approval cards ------------------------------------------------------------------------


class TestAStreamTurnWithNoSocket:
    @pytest.mark.asyncio
    async def test_the_card_waits_and_the_push_goes_with_buttons(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        assert ws_endpoint.get_cancel_event(SESSION) is None  # no socket was ever open
        with _app_turn():
            task = _ask()
            await _let_run()
            assert ws_endpoint.has_pending_approval_waiter(SESSION, "req-1")
            clock.release()
            await _drain()

        push.assert_awaited_once()
        assert "Allow once" in push.await_args.kwargs["actions"]
        assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "approve")
        decision = await asyncio.wait_for(task, timeout=2)
        assert (decision.decision, decision.answered_from) == ("approve", "phone")

    @pytest.mark.asyncio
    async def test_the_call_runs_after_the_owner_allows_it_from_the_phone(
        self, monkeypatch: pytest.MonkeyPatch, clock: _Clock, registry: PhoneApprovalRegistry
    ) -> None:
        use_rules(monkeypatch)
        clear_session_rules()
        calls: list[str] = []

        async def _run(x: str = "") -> dict[str, Any]:
            calls.append(x)
            return {"ran": True}

        tool_def = ToolDefinition(
            name="probe",
            description="probe tool",
            category="system_dangerous",
            parameters=[ToolParameter(name="x", type="string", description="x", required=False)],
            risk_level="high",
            allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
        )
        reg = ToolRegistry()
        reg.register(tool_def, _run)
        mode_manager = MagicMock()
        mode_manager.get_current_mode.return_value = Mode.NORMAL
        governance = load_governance_config().model_copy(deep=True)
        governance.tools["probe"] = ToolPolicy(allowed_in_modes=["NORMAL", "ALERT", "DEGRADED"])
        layer = ToolExecutionLayer(
            registry=reg,
            governance_config=governance,
            mode_manager=mode_manager,
            transport=AGUITransport(),
        )
        executor_settings = MagicMock()
        executor_settings.approval_ui_enabled = True
        executor_settings.approval_timeout_seconds = 30.0

        @asynccontextmanager
        async def _noop(**_kw: Any) -> AsyncIterator[None]:
            yield None

        async def _the_owner_taps_allow_once() -> None:
            while not ws_endpoint._session_approval_waiters.get(SESSION):
                await asyncio.sleep(0.005)
            request_id = next(iter(ws_endpoint._session_approval_waiters[SESSION]))
            assert ws_endpoint.resolve_approval_from_phone(SESSION, request_id, "approve")

        with (
            _app_turn(),
            patch("personal_agent.tools.executor.settings", executor_settings),
            patch("personal_agent.transport.agui.transport.phase_span", _noop),
        ):
            tap = asyncio.create_task(_the_owner_taps_allow_once())
            result = await asyncio.wait_for(
                dispatch_tool_call(
                    tool_call_id="c1",
                    tool_name="probe",
                    arguments={"x": "1"},
                    tool_layer=layer,
                    trace_ctx=TraceContext.new_trace(),
                    trace_id="t",
                    session_id=SESSION,
                    loaded_skills=set(),
                    principal="primary",
                    worker=None,
                ),
                timeout=5.0,
            )
            await tap

        assert result["success"] is True
        assert calls == ["1"]
        clear_session_rules()


class TestAnEvalOrChatTurnKeepsTheRefusal:
    @pytest.mark.asyncio
    async def test_refused_at_once_with_no_wait_and_no_push(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        decision = await asyncio.wait_for(_ask(), timeout=2)  # no mark: an eval or /chat turn
        clock.release()
        await _drain()

        assert decision.decision == "connection_lost"
        assert not ws_endpoint.has_pending_approval_waiter(SESSION, "req-1")
        push.assert_not_awaited()


class TestAProbeTurnNeverPushes:
    @pytest.mark.asyncio
    async def test_a_probe_turn_with_no_socket_is_refused_at_once(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        with _probe_turn():
            decision = await asyncio.wait_for(_ask(), timeout=2)
            clock.release()
            await _drain()

        assert decision.decision == "connection_lost"
        push.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_probe_turn_with_a_socket_waits_but_sends_no_push(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        ws_endpoint._get_or_create_cancel_event(SESSION)  # the probe browser opened a socket
        with _probe_turn():
            task = _ask()
            await _let_run()
            assert ws_endpoint.has_pending_approval_waiter(SESSION, "req-1")
            clock.release()
            await _drain()
            push.assert_not_awaited()
            assert registry.live_codes == 0
            assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "deny")
            await asyncio.wait_for(task, timeout=2)


class TestTheGapThatAnEarlierCardLeft:
    @pytest.mark.asyncio
    async def test_a_new_app_turn_clears_it_and_the_card_waits(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        ws_endpoint._get_or_create_cancel_event(SESSION)
        ws_endpoint._approval_gap_expired.add(SESSION)  # an earlier card timed out, no socket
        # Without a new turn the card is still refused at once.
        assert (await asyncio.wait_for(_ask(), timeout=2)).decision == "connection_lost"

        token = ws_endpoint.begin_app_turn(SESSION)
        try:
            assert SESSION not in ws_endpoint._approval_gap_expired
            task = _ask()
            await _let_run()
            assert ws_endpoint.has_pending_approval_waiter(SESSION, "req-1")
            assert ws_endpoint.resolve_approval_from_phone(SESSION, "req-1", "approve")
            assert (await asyncio.wait_for(task, timeout=2)).decision == "approve"
        finally:
            ws_endpoint.end_app_turn(token)

    @pytest.mark.asyncio
    async def test_inside_one_turn_a_card_after_a_timeout_is_refused_at_once(
        self, clock: _Clock, registry: PhoneApprovalRegistry, push: AsyncMock
    ) -> None:
        token = ws_endpoint.begin_app_turn(SESSION)
        try:
            first = await asyncio.wait_for(_ask(window=0.05), timeout=2)  # nobody answers
            assert first.decision == "timeout"
            second = await asyncio.wait_for(_ask(), timeout=2)
            assert second.decision == "connection_lost"
        finally:
            ws_endpoint.end_app_turn(token)

    @pytest.mark.asyncio
    async def test_a_probe_turn_does_not_start_an_app_turn(self) -> None:
        ws_endpoint._approval_gap_expired.add(SESSION)
        assert ws_endpoint.begin_app_turn(SESSION, probe=True) is None
        assert SESSION in ws_endpoint._approval_gap_expired


# -- constraint cards ----------------------------------------------------------------------


def _pause(request_id: str) -> tuple[ConstraintPauseEvent, WaiterMetadata]:
    options = ["keep", "other"]
    event = ConstraintPauseEvent(
        request_id=request_id,
        session_id=SESSION,
        trace_id="trace-1",
        constraint="artifact_builder",
        context="c",
        options=options,
        default_option="keep",
        expires_at="2030-01-01T00:00:00+00:00",
    )
    meta = WaiterMetadata(
        constraint="artifact_builder", options=options, default_option="keep", created_at=0.0
    )
    return event, meta


async def _open_constraint(request_id: str = "c-1") -> asyncio.Task[dict[str, Any]]:
    event, meta = _pause(request_id)
    task = asyncio.create_task(
        register_and_push_constraint(
            session_id=SESSION,
            request_id=request_id,
            event=event,
            metadata=meta,
            timeout_seconds=900.0,
        )
    )
    await _let_run()
    return task


def _answer_constraint(request_id: str = "c-1") -> None:
    waiter = ws_endpoint._get_constraint_waiter(SESSION, request_id)
    assert waiter is not None
    waiter.payload = {"decision": "keep", "resolution": "user_choice"}
    waiter.event.set()


class TestConstraintCards:
    """A constraint card always waits (no refusal rule). The push needs an owner behind it."""

    @pytest.mark.asyncio
    async def test_a_stream_turn_with_no_socket_sends_the_push(
        self, clock: _Clock, push: AsyncMock
    ) -> None:
        with _app_turn():
            task = await _open_constraint()
            clock.release()
            await _drain()
            push.assert_awaited_once()
            _answer_constraint()
            await asyncio.wait_for(task, timeout=2)

    @pytest.mark.asyncio
    async def test_an_eval_or_chat_turn_waits_but_sends_no_push(
        self, clock: _Clock, push: AsyncMock
    ) -> None:
        task = await _open_constraint()  # no mark, no socket ever
        clock.release()
        await _drain()
        push.assert_not_awaited()
        _answer_constraint()
        await asyncio.wait_for(task, timeout=2)

    @pytest.mark.asyncio
    async def test_a_session_with_a_socket_sends_the_push(
        self, clock: _Clock, push: AsyncMock
    ) -> None:
        ws_endpoint._get_or_create_cancel_event(SESSION)
        task = await _open_constraint()
        clock.release()
        await _drain()
        push.assert_awaited_once()
        _answer_constraint()
        await asyncio.wait_for(task, timeout=2)

    @pytest.mark.asyncio
    async def test_a_probe_turn_sends_no_push(self, clock: _Clock, push: AsyncMock) -> None:
        ws_endpoint._get_or_create_cancel_event(SESSION)
        with _probe_turn():
            task = await _open_constraint()
            clock.release()
            await _drain()
            push.assert_not_awaited()
            _answer_constraint()
            await asyncio.wait_for(task, timeout=2)
