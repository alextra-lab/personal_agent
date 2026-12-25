"""FRE-1999 -- the model question comes at the build when the word rule missed.

ADR-0122 puts the card at the start of the turn, off the ``artifact_build_intent`` signal. A request
in the owner's own words carries no signal, so no card came and the default model built the page
(owner report, 2026-12-25). The fix: ``step_tool_execution`` asks before it dispatches an
``artifact_draft`` call, when the turn holds no builder choice yet. The wait is before the dispatch,
so it is outside the time limit of the tool, and Stop ends it.

The tests drive the real ``step_tool_execution``. The pause and the tool dispatch are fakes that
record their order. Nothing here calls a model.

Seeded negative: on the old code ``step_tool_execution`` never asks, so every test that expects a
card fails.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import structlog

import personal_agent.orchestrator.executor as ex
import personal_agent.transport.agui.transport as transport_mod
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.constraint_options import (
    ConstraintDecision,
    get_artifact_builder_resolution,
    reset_artifact_builder_resolution,
    set_artifact_builder_resolution,
)
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext

pytestmark = pytest.mark.asyncio

# A deployment key given as an explicit input (FRE-1920): the property under test is that the
# choice reaches the tool, not what any model is.
_CHOSEN = "qwen4-35b-a3b"


class _SeqBuffer:
    """``SessionEventBuffer`` stand-in: assigns an ascending seq, stores nothing."""

    counter = 0

    def __init__(self, db: Any) -> None:
        """Accept and ignore the db session."""

    async def append(self, session_id: Any, event_type: str, payload: dict[str, Any]) -> int:
        """Return the next seq."""
        type(self).counter += 1
        return type(self).counter


@asynccontextmanager
async def _fake_session() -> Any:
    yield None


class _Cancel:
    """The Stop flag that ``_is_turn_cancelled`` reads."""

    def __init__(self) -> None:
        self.requested = False


@pytest.fixture(autouse=True)
def _reset_builder_carrier() -> Iterator[None]:
    token = set_artifact_builder_resolution(None)
    try:
        yield
    finally:
        reset_artifact_builder_resolution(token)


@pytest.fixture
def cancel() -> _Cancel:
    """A Stop flag that a test can raise."""
    return _Cancel()


@pytest.fixture
def session_id(monkeypatch: pytest.MonkeyPatch, cancel: _Cancel) -> str:
    """A session with faked persistence and the executor's other seams stubbed."""
    _SeqBuffer.counter = 0
    monkeypatch.setattr(transport_mod, "SessionEventBuffer", _SeqBuffer)
    monkeypatch.setattr(transport_mod, "AsyncSessionLocal", lambda: _fake_session())
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: cancel.requested)

    async def _noop_progress(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(ex, "_report_turn_progress", _noop_progress)
    return str(uuid4())


def _ctx(session_id: str) -> ExecutionContext:
    return ExecutionContext(  # type: ignore[arg-type]
        session_id=session_id,
        trace_id="trace-fre1999",
        user_message="Prepare something I can open on my phone",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )


def _draft_call(call_id: str = "tc-1", tool: str = "artifact_draft") -> dict[str, Any]:
    return {
        "id": call_id,
        "function": {
            "name": tool,
            "arguments": json.dumps({"slug": "x", "title": "T", "summary": "S", "plan": "P"}),
        },
    }


def _message(*calls: dict[str, Any]) -> dict[str, Any]:
    return {"role": "assistant", "content": "", "tool_calls": list(calls)}


def _result(tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
    return {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "content": json.dumps({"ok": True}),
        "success": True,
        "latency_ms": 1.0,
        "output_hash": None,
        "gate_result": rest.get("gate_result"),
        "args_hash": rest.get("args_hash", ""),
        "loop_policy": rest.get("loop_policy"),
        "tool_layer_output": None,
        "tool_layer_error": None,
        "terminal": False,
        "terminal_reason": None,
        "terminal_next_step": None,
    }


class _Order:
    """The order of the pause and of each dispatch, and what each dispatch could read."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.carrier_at_dispatch: list[ConstraintDecision | None] = []


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch) -> _Order:
    """Record the order of the pause and the dispatches; the dispatch is a fake."""
    rec = _Order()

    async def _dispatch(*, tool_call_id: str, tool_name: str, **rest: Any) -> dict[str, Any]:
        rec.events.append(f"dispatch:{tool_name}")
        rec.carrier_at_dispatch.append(get_artifact_builder_resolution())
        return _result(tool_call_id, tool_name, **rest)

    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch)
    return rec


def _install_pause(
    monkeypatch: pytest.MonkeyPatch, order: _Order, decision: ConstraintDecision
) -> AsyncMock:
    async def _pause(**kwargs: Any) -> ConstraintDecision:
        order.events.append(f"pause:{kwargs['constraint']}")
        return decision

    pause = AsyncMock(side_effect=_pause)
    monkeypatch.setattr(ex, "_maybe_pause_for_constraint", pause)
    return pause


async def _step(ctx: ExecutionContext) -> TaskState:
    return await ex.step_tool_execution(ctx, MagicMock(), TraceContext(trace_id="t"))


async def test_ac1_a_turn_without_the_word_rule_asks_before_the_first_build_call(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the card shows before the dispatch of ``artifact_draft``, so before any builder call."""
    pause = _install_pause(monkeypatch, order, ConstraintDecision(_CHOSEN, "user_choice"))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    await _step(ctx)

    pause.assert_awaited_once()
    assert pause.await_args.kwargs["constraint"] == "artifact_builder"
    assert order.events == ["pause:artifact_builder", "dispatch:artifact_draft"]


async def test_ac2_the_choice_is_what_the_tool_reads_and_it_is_kept_on_the_context(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2 (executor half): the tool reads the choice from the carrier, set in the parent task."""
    decision = ConstraintDecision(_CHOSEN, "user_choice")
    _install_pause(monkeypatch, order, decision)
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    await _step(ctx)

    assert order.carrier_at_dispatch == [decision]
    assert ctx.artifact_builder_resolution == decision


async def test_ac3_a_card_at_the_start_means_no_second_card(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: when the turn-start card ran, the build asks nothing more."""
    pause = _install_pause(monkeypatch, order, ConstraintDecision("other", "user_choice"))
    ctx = _ctx(session_id)
    start_choice = ConstraintDecision(_CHOSEN, "user_choice")
    ctx.artifact_builder_resolution = start_choice
    set_artifact_builder_resolution(start_choice)
    ctx.messages = [_message(_draft_call())]

    await _step(ctx)

    pause.assert_not_awaited()
    assert order.carrier_at_dispatch == [start_choice]


async def test_one_card_for_two_builds_in_one_response_and_in_a_later_round(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One question for each turn at most: a second build uses the same choice."""
    pause = _install_pause(monkeypatch, order, ConstraintDecision(_CHOSEN, "user_choice"))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call("tc-1"), _draft_call("tc-2"))]
    await _step(ctx)
    ctx.messages.append(_message(_draft_call("tc-3")))
    await _step(ctx)

    pause.assert_awaited_once()
    assert [str(c) for c in order.carrier_at_dispatch] == [_CHOSEN] * 3


async def test_a_timeout_default_is_also_one_answer_for_the_turn(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4 (executor half): no answer in time is a decision; the next build does not ask again."""
    pause = _install_pause(monkeypatch, order, ConstraintDecision("default-key", "timeout_default"))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call("tc-1"))]
    await _step(ctx)
    ctx.messages.append(_message(_draft_call("tc-2")))
    await _step(ctx)

    pause.assert_awaited_once()
    assert ctx.artifact_builder_resolution is not None
    assert ctx.artifact_builder_resolution.resolution == "timeout_default"


async def test_no_card_for_a_round_without_artifact_draft(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a build asks. Other tools, including ``artifact_write``, dispatch with no question."""
    pause = _install_pause(monkeypatch, order, ConstraintDecision(_CHOSEN, "user_choice"))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call("tc-1", "web_search"), _draft_call("tc-2", "read"))]

    await _step(ctx)

    pause.assert_not_awaited()
    assert ctx.artifact_builder_resolution is None


async def test_a_stored_preference_applies_with_no_card(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored choice of the owner builds as today: the real pause path, no event pushed."""
    monkeypatch.setattr(ex, "_load_constraint_preference", AsyncMock(return_value=_CHOSEN))
    push = AsyncMock()
    monkeypatch.setattr(
        "personal_agent.transport.agui.transport.register_and_push_constraint", push
    )
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    await _step(ctx)

    push.assert_not_awaited()
    assert ctx.artifact_builder_resolution == ConstraintDecision(_CHOSEN, "preference_applied")
    assert order.events == ["dispatch:artifact_draft"]


async def test_stop_during_the_card_ends_the_turn_and_no_build_runs(
    session_id: str, order: _Order, cancel: _Cancel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop ends the wait and the turn. The paid build never starts."""

    async def _pause(**kwargs: Any) -> ConstraintDecision:
        order.events.append("pause:artifact_builder")
        cancel.requested = True  # the Stop arrives while the card waits
        return ConstraintDecision("default-key", "user_cancel")

    monkeypatch.setattr(ex, "_maybe_pause_for_constraint", AsyncMock(side_effect=_pause))
    monkeypatch.setattr(ex, "_emit_turn_cancelled", AsyncMock())
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    state = await _step(ctx)

    assert state == TaskState.SYNTHESIS
    assert ctx.turn_stopped_early is True
    assert order.events == ["pause:artifact_builder"]


async def test_the_lifetime_cap_during_the_card_ends_the_turn(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause marks the turn as stopped when the cap binds. No build runs."""

    async def _pause(**kwargs: Any) -> ConstraintDecision:
        order.events.append("pause:artifact_builder")
        kwargs["ctx"].turn_stopped_early = True
        return ConstraintDecision("default-key", "lifetime_cap_exceeded")

    monkeypatch.setattr(ex, "_maybe_pause_for_constraint", AsyncMock(side_effect=_pause))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    state = await _step(ctx)

    assert state == TaskState.SYNTHESIS
    assert order.events == ["pause:artifact_builder"]


async def test_the_miss_stays_a_signal_and_is_logged_once(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``artifact_build_intent_missed`` is logged at the late card, once, with names and counts."""
    _install_pause(monkeypatch, order, ConstraintDecision(_CHOSEN, "user_choice"))
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call("tc-1"))]

    with structlog.testing.capture_logs() as logs:
        await _step(ctx)
        ctx.messages.append(_message(_draft_call("tc-2")))
        await _step(ctx)

    missed = [e for e in logs if e.get("event") == "artifact_build_intent_missed"]
    assert len(missed) == 1
    assert missed[0]["trace_id"] == "trace-fre1999"
    assert "user_message" not in missed[0]
    assert "Prepare something" not in json.dumps(missed[0], default=str)


async def test_no_time_left_in_the_turn_means_no_card_and_the_default_builds(
    session_id: str, order: _Order, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no time left there is nothing to wait for: no card, no executor log of the miss.

    The build reads no choice and runs on the default. The tool logs the miss itself then, so the
    signal is written once.
    """
    pause = _install_pause(monkeypatch, order, ConstraintDecision(_CHOSEN, "user_choice"))
    monkeypatch.setattr(ex, "_turn_deadline_remaining", lambda _ctx: 0.0)
    ctx = _ctx(session_id)
    ctx.messages = [_message(_draft_call())]

    with structlog.testing.capture_logs() as logs:
        await _step(ctx)

    pause.assert_not_awaited()
    assert order.events == ["dispatch:artifact_draft"]
    assert order.carrier_at_dispatch == [None]
    assert not [e for e in logs if e.get("event") == "artifact_build_intent_missed"]
