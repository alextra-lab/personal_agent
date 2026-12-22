"""FRE-1863 AC-3: a local primary has no spend card and a cap of 50; a paid one keeps 6 and 25.

"Local" is a fact of the deployment (local provider, no price), not a model name. The tests
pick the deployment through the per-turn selection, the way a session does, so a paid model in
the same session reads as paid.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import resolve_role_model_key, settings
from personal_agent.config.selection import set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import Dialect
from personal_agent.orchestrator import executor as ex
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.constraint_options import ConstraintDecision
from personal_agent.orchestrator.types import AttachmentRef, ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext

_LOCAL = "qwen4-35b-a3b"
_PAID = "claude_sonnet"


@pytest.fixture
def select() -> Iterator[Any]:
    """Select a primary deployment, as a session does. A test task has its own context copy."""

    def _select(key: str) -> None:
        set_current_selection({"primary": key})

    yield _select
    set_current_selection({})


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Iterator[None]:
    saved_registry = ex._tool_registry
    saved_layer = ex._tool_execution_layer
    yield
    ex._tool_registry = saved_registry
    ex._tool_execution_layer = saved_layer


def _ctx(**fields: Any) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="sess-limits",
        trace_id="trace-limits",
        user_message="hi",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "assistant", "content": "x", "tool_calls": []}],
    )
    for name, value in fields.items():
        setattr(ctx, name, value)
    return ctx


def _session() -> MagicMock:
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    return session


def _no_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    layer = MagicMock()
    layer.execute_batch = AsyncMock(return_value=[])
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: layer)


def _pause_spy(monkeypatch: pytest.MonkeyPatch, answer: str) -> AsyncMock:
    pause = AsyncMock(return_value=ConstraintDecision(answer, "user_choice"))
    monkeypatch.setattr(ex, "_maybe_pause_for_constraint", pause)
    return pause


def _constraints(pause: AsyncMock) -> list[str]:
    return [call.kwargs["constraint"] for call in pause.await_args_list]


_IMAGE = AttachmentRef(
    artifact_id="a1", content_type="image/png", title="screenshot.png", r2_key="k"
)


def test_the_bound_primary_is_local_and_its_cap_is_50(select: Any) -> None:
    assert settings.orchestrator_max_tool_iterations == 25
    assert settings.orchestrator_spend_threshold == 6
    ctx = _ctx()
    assert ex._resolve_max_iterations(ctx) == 50
    assert ctx.effective_tool_iteration_ceiling == 50


def test_a_paid_primary_in_the_same_session_keeps_the_cap_of_25(select: Any) -> None:
    select(_PAID)
    assert ex._resolve_max_iterations(_ctx()) == 25


def test_a_grant_still_adds_to_the_local_cap(select: Any) -> None:
    assert ex._resolve_max_iterations(_ctx(tool_iteration_bonus=10)) == 60


def test_an_unresolvable_deployment_keeps_the_paid_limits(select: Any) -> None:
    select("no-such-deployment")
    assert ex._resolve_max_iterations(_ctx()) == 25


@pytest.mark.asyncio
async def test_a_local_turn_raises_no_spend_card_at_round_6(
    monkeypatch: pytest.MonkeyPatch, select: Any
) -> None:
    pause = _pause_spy(monkeypatch, "continue_turn")
    _no_dispatch(monkeypatch)
    ctx = _ctx()
    ctx.tool_iteration_count = 5  # becomes round 6, the threshold

    await ex.step_tool_execution(ctx, _session(), TraceContext.new_trace())

    assert ctx.tool_iteration_count == 6
    assert pause.await_count == 0
    assert ctx.spend_pause_raised is False
    assert ctx.force_synthesis_from_limit is False


@pytest.mark.asyncio
async def test_a_local_turn_runs_to_round_50_and_asks_at_round_51(
    monkeypatch: pytest.MonkeyPatch, select: Any
) -> None:
    pause = _pause_spy(monkeypatch, "finish_now")
    _no_dispatch(monkeypatch)

    at_cap = _ctx()
    at_cap.tool_iteration_count = 49  # becomes 50: still inside the cap
    await ex.step_tool_execution(at_cap, _session(), TraceContext.new_trace())
    assert pause.await_count == 0

    over = _ctx()
    over.tool_iteration_count = 50  # becomes 51
    state = await ex.step_tool_execution(over, _session(), TraceContext.new_trace())
    assert _constraints(pause) == ["tool_iteration_limit"]
    assert state is TaskState.LLM_CALL
    assert over.force_synthesis_from_limit is True


@pytest.mark.asyncio
async def test_a_paid_turn_still_asks_at_round_6_and_stops_at_25(
    monkeypatch: pytest.MonkeyPatch, select: Any
) -> None:
    select(_PAID)
    pause = _pause_spy(monkeypatch, "continue_turn")
    _no_dispatch(monkeypatch)
    ctx = _ctx()
    ctx.tool_iteration_count = 5

    await ex.step_tool_execution(ctx, _session(), TraceContext.new_trace())
    assert _constraints(pause) == ["spend_threshold"]

    pause.reset_mock()
    pause.return_value = ConstraintDecision("finish_now", "user_choice")
    over = _ctx(spend_pause_raised=True)
    over.tool_iteration_count = 25  # becomes 26
    await ex.step_tool_execution(over, _session(), TraceContext.new_trace())
    assert _constraints(pause) == ["tool_iteration_limit"]


def _llm() -> MagicMock:
    client = MagicMock()
    client.respond = AsyncMock(
        return_value={
            "content": "ok",
            "tool_calls": [],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )
    client.model_configs = {}
    client.dialect_for_role.return_value = Dialect.LLAMACPP_QWEN
    return client


async def _sent_at_round(round_no: int) -> str:
    ctx = _ctx(
        messages=[
            {"role": "user", "content": "build it"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "RESULT"},
        ],
        turn_context_inlined=True,
    )
    ctx.tool_iteration_count = round_no
    client = _llm()
    with (
        patch("personal_agent.orchestrator.skills.assemble_skill_catalog", return_value=""),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
    ):
        await ex.step_llm_call(
            ctx, MagicMock(), TraceContext(trace_id=ctx.trace_id, session_id=ctx.session_id)
        )
    return str(client.respond.await_args.kwargs["messages"][-1]["content"])


@pytest.mark.asyncio
async def test_the_budget_warning_follows_the_local_cap(select: Any) -> None:
    """FRE-1524 delivers the warning at the ceiling minus 2; the ceiling is now 50."""
    assert "Tool budget" not in await _sent_at_round(25)  # the paid warning round
    assert "Tool budget" not in await _sent_at_round(47)
    at_48 = await _sent_at_round(48)
    assert at_48.startswith("RESULT")
    assert "2 tool round(s) remaining" in at_48


@pytest.mark.asyncio
async def test_the_budget_warning_of_a_paid_turn_stays_at_23(select: Any) -> None:
    select(_PAID)
    assert "Tool budget" not in await _sent_at_round(22)
    assert "2 tool round(s) remaining" in await _sent_at_round(23)


@pytest.mark.asyncio
async def test_the_emits_say_what_the_replaced_mechanisms_no_longer_do(
    monkeypatch: pytest.MonkeyPatch, select: Any
) -> None:
    """FRE-1136 rule: an emit must not read as acting when it did not act (AC-4)."""
    import structlog.testing

    _pause_spy(monkeypatch, "continue_turn")
    _no_dispatch(monkeypatch)
    ctx = _ctx()
    ctx.tool_iteration_count = 5

    with structlog.testing.capture_logs() as captured:
        await ex.step_tool_execution(ctx, _session(), TraceContext.new_trace())

    events = {e["event"]: e for e in captured}
    assert "spend_threshold_crossed" not in events
    skipped = events["spend_threshold_not_applicable"]
    assert skipped["reason"] == "answering_deployment_is_local"
    assert skipped["asked_user"] is False


# --- the deployment that ANSWERS decides, not the primary's (review of PR 1573) -------------


def test_a_local_primary_with_an_image_answers_from_the_vision_model_and_has_the_paid_cap(
    select: Any,
) -> None:
    """An image pins the turn to the ``vision`` role: a priced model."""
    select(_LOCAL)
    assert ex._resolve_max_iterations(_ctx()) == 50
    image_turn = _ctx(attachments=(_IMAGE,))
    assert ex._resolve_max_iterations(image_turn) == 25
    assert ex._answering_is_local(image_turn) is False
    assert (
        ex._resolve_answering_deployment(image_turn).deployment_key  # type: ignore[union-attr]
        == resolve_role_model_key("vision")
    )


@pytest.mark.asyncio
async def test_a_local_primary_with_an_image_still_asks_at_round_6(
    monkeypatch: pytest.MonkeyPatch, select: Any
) -> None:
    select(_LOCAL)
    pause = _pause_spy(monkeypatch, "continue_turn")
    _no_dispatch(monkeypatch)
    ctx = _ctx(attachments=(_IMAGE,))
    ctx.tool_iteration_count = 5

    await ex.step_tool_execution(ctx, _session(), TraceContext.new_trace())

    assert _constraints(pause) == ["spend_threshold"]


def test_the_key_that_answered_the_last_call_decides_once_it_is_known(select: Any) -> None:
    select(_PAID)
    local_answer = _ctx(answering_model_key=_LOCAL)
    assert ex._resolve_max_iterations(local_answer) == 50
    select(_LOCAL)
    paid_answer = _ctx(answering_model_key=_PAID)
    assert ex._resolve_max_iterations(paid_answer) == 25
