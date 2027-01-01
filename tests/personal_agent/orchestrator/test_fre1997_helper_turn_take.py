"""FRE-1997 (stage 2, repair) — a message that the owner sends while the helpers run.

On a turn where the gateway starts helpers, the first call of the main model comes straight from
the expansion branch of ``step_init``. ``step_tool_execution`` did not run, so the safe point was
never marked. The block of the turn (the ``<turn_context>`` fence) is also not inlined yet at the
top of that call, and the inline step targets the newest user message. These tests drive the real
``step_init`` (the helpers are a fake) and the real ``step_llm_call`` (the model is a fake) and
read the exact messages that the client received.

* C1: the first request after the helpers ends with the message, after the helper reports.
* C2: the block of the turn joins the synthesis instruction, as without a message.
* C3: no take after a Stop, a pause, a composed reply, a planner that declined, or in any state that
  the present rules refuse. One take in the normal state proves the instrument.
* C4: a later step keeps the earlier bytes; the next turn shows each text one time, in order.
* C5: a turn without a waiting message sends the same request, byte for byte.

The text is synthetic.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.captains_log.turn_evidence import InlineOutcome
from personal_agent.config import settings
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.constraint_options import ConstraintDecision
from personal_agent.orchestrator.expansion_controller import ExpansionResult
from personal_agent.orchestrator.session_history import (
    MID_TURN_KEY,
    RetainedCall,
    capture_sent_turn,
    load_history,
    store_turn,
)
from personal_agent.orchestrator.sub_agent_types import SubAgentResult
from personal_agent.orchestrator.types import ExecutionContext, MidTurnBatch, TaskState
from personal_agent.request_gateway.types import (
    AssembledContext,
    Complexity,
    DecompositionResult,
    DecompositionStrategy,
    GatewayOutput,
    GovernanceContext,
    IntentResult,
    TaskType,
)
from personal_agent.telemetry.trace import TraceContext

_QUERY = "Compare the two trains and the flights to the coast."
_MID = "Only with parking."
_REPORT = "REPORT-MARKER: train A is cheaper."
_LOCAL_KEY = "qwen4-35b-a3b"
_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a command.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    },
}
_BATCH = MidTurnBatch(ids=("00000000-0000-4000-8000-0000000000b1",), text=_MID)
_TASK_ID = UUID("00000000-0000-4000-8000-0000000000c1")


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    saved_registry, saved_layer = ex._tool_registry, ex._tool_execution_layer
    ex._tool_registry = None
    token = set_current_selection({"primary": _LOCAL_KEY})
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    yield
    reset_current_selection(token)
    ex._tool_registry, ex._tool_execution_layer = saved_registry, saved_layer


def _sub_result(*, success: bool = True, report_kind: str = "synthesized") -> SubAgentResult:
    return SubAgentResult(
        task_id=_TASK_ID,
        spec_task="task_0",
        summary=_REPORT,
        full_output=_REPORT,
        tools_used=[],
        token_count=10,
        duration_ms=1.0,
        success=success,
        stop_reason="completed",
        report_kind=report_kind,  # type: ignore[arg-type]
        tool_iterations=3,
        tool_result_chars_absorbed=1000,
    )


def _expansion(*, results: int = 1, **kwargs: Any) -> ExpansionResult:
    return ExpansionResult(
        plan=MagicMock(is_fallback=False),
        sub_agent_results=[_sub_result() for _ in range(results)],
        synthesis_context=_REPORT if results else "",
        **kwargs,
    )


def _gateway_output() -> GatewayOutput:
    return GatewayOutput(
        intent=IntentResult(
            task_type=TaskType.CONVERSATIONAL,
            complexity=Complexity.SIMPLE,
            confidence=0.9,
            signals=[],
        ),
        governance=GovernanceContext(mode=Mode.NORMAL, expansion_permitted=True),
        decomposition=DecompositionResult(
            strategy=DecompositionStrategy.HYBRID,
            reason="test",
            constraints={"max_sub_agents": 2},
        ),
        context=AssembledContext(
            messages=[{"role": "user", "content": _QUERY}],
            memory_context=None,
            tool_definitions=None,
        ),
        session_id="s1",
        trace_id="t1",
    )


def _ctx(take: AsyncMock | None, confirm: AsyncMock | None = None) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="s1",
        trace_id="t1",
        user_message=_QUERY,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        gateway_output=_gateway_output(),
        user_id=UUID("00000000-0000-4000-8000-0000000000d1"),
        midturn_take=take,
        midturn_confirm=confirm,
    )
    ctx.turn_started_at = datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
    ctx.salient_highlights = "HIGHLIGHT-MARKER"
    return ctx


def _session_manager() -> MagicMock:
    session_manager = MagicMock()
    session_manager.get_session = MagicMock(return_value=None)
    return session_manager


async def _init_step(
    ctx: ExecutionContext,
    monkeypatch: pytest.MonkeyPatch,
    result: ExpansionResult | None,
) -> TaskState:
    """Run the real ``step_init`` with a fake expansion (``None`` means that Stop ended it)."""
    controller = MagicMock()
    controller.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(
        "personal_agent.orchestrator.expansion_controller.ExpansionController",
        lambda: controller,
    )
    monkeypatch.setattr(
        "personal_agent.llm_client.factory.get_llm_client",
        lambda role_name=None, mode=None: MagicMock(),
    )
    if result is None:
        monkeypatch.setattr(ex, "_run_expansion_unless_cancelled", AsyncMock(return_value=None))
        monkeypatch.setattr(ex, "_emit_turn_cancelled", AsyncMock())
    return await ex.step_init(ctx, _session_manager(), TraceContext(trace_id="t1", session_id="s1"))


def _client(log: list[str] | None = None) -> MagicMock:
    client = MagicMock()
    client.model_configs = {}
    client.dialect_for_role = MagicMock(return_value=None)
    requests: list[list[dict[str, Any]]] = []
    client.requests = requests
    counter = {"n": 0}

    async def respond(**kwargs: Any) -> dict[str, Any]:
        requests.append(copy.deepcopy(list(kwargs["messages"])))
        if log is not None:
            log.append("respond")
        counter["n"] += 1
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": f"c{counter['n']}",
                    "name": "bash",
                    "arguments": json.dumps({"command": "ls"}),
                }
            ],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    client.respond = AsyncMock(side_effect=respond)
    return client


async def _llm_step(ctx: ExecutionContext, client: MagicMock) -> TaskState:
    session = MagicMock()
    session.add_message = AsyncMock()
    session.get_messages = AsyncMock(return_value=[])
    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(
                get_tool_definitions_for_llm=MagicMock(return_value=[_TOOL_DEF])
            ),
        ),
    ):
        return await ex.step_llm_call(ctx, session, TraceContext.new_trace())


def _finish_round(ctx: ExecutionContext) -> None:
    """What ``step_tool_execution`` does at its normal exit, reduced to its shape."""
    for call in ctx.messages[-1].get("tool_calls") or []:
        ctx.messages.append(
            {"tool_call_id": call["id"], "role": "tool", "name": "bash", "content": "ok"}
        )
    ctx.tool_iteration_count += 1
    ctx.midturn_safe_point = True


async def _helper_turn(
    monkeypatch: pytest.MonkeyPatch,
    take: AsyncMock | None,
    confirm: AsyncMock | None = None,
    log: list[str] | None = None,
    result: ExpansionResult | None = None,
) -> tuple[ExecutionContext, MagicMock]:
    """Run ``step_init`` with helpers that return, then the first call of the main model."""
    ctx = _ctx(take, confirm)
    state = await _init_step(ctx, monkeypatch, result or _expansion())
    assert state == TaskState.LLM_CALL
    client = _client(log)
    await _llm_step(ctx, client)
    return ctx, client


def _is_prefix(earlier: list[dict[str, Any]], later: list[dict[str, Any]]) -> bool:
    return len(earlier) <= len(later) and later[: len(earlier)] == earlier


def _roles(request: list[dict[str, Any]]) -> list[str]:
    return [str(m["role"]) for m in request]


# -- C1 and C2 ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_message_is_the_newest_user_message_of_the_first_call_after_the_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1: after the helper reports and the request; the read event follows the call."""
    events: list[str] = []

    async def take(headroom: int) -> MidTurnBatch | None:
        events.append("take")
        assert headroom > 0
        return _BATCH

    async def confirm(batch: MidTurnBatch) -> None:
        events.append(f"read:{len(batch.ids)}")

    ctx, client = await _helper_turn(
        monkeypatch, AsyncMock(side_effect=take), AsyncMock(side_effect=confirm), events
    )

    request = client.requests[0]
    assert request[-1] == {"role": "user", "content": _MID}
    assert request[-2]["role"] == "tool"
    report_at = next(i for i, m in enumerate(request) if _REPORT in str(m.get("content")))
    query_at = next(i for i, m in enumerate(request) if _QUERY in str(m.get("content")))
    assert query_at < report_at < len(request) - 1
    assert json.dumps(request).count(_MID) == 1
    assert events == ["take", "respond", "read:1"]  # the read follows the call
    assert ctx.midturn_texts == [_MID]
    assert ctx.midturn_unread is None


@pytest.mark.asyncio
async def test_the_block_of_the_turn_joins_the_instruction_not_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2: the fence sits where it sits without a message, one time, and never on the message."""
    ctx, client = await _helper_turn(monkeypatch, AsyncMock(return_value=_BATCH), AsyncMock())
    _, base_client = await _helper_turn(monkeypatch, None)

    request, base = client.requests[0], base_client.requests[0]
    assert request[:-1] == base  # the message is appended; nothing before it moved
    fenced = [i for i, m in enumerate(request) if "<turn_context>" in str(m.get("content"))]
    assert fenced == [next(i for i, m in enumerate(base) if "<turn_context>" in str(m["content"]))]
    assert request[fenced[0]]["role"] == "user"
    assert json.dumps(request).count("<turn_context>") == 1
    assert "<turn_context>" not in request[-1]["content"]
    assert "HIGHLIGHT-MARKER" in request[fenced[0]]["content"]
    assert ctx.turn_context_inlined is True


@pytest.mark.asyncio
async def test_the_final_message_order_of_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request, as the client received it: the roles in order."""
    _, client = await _helper_turn(monkeypatch, AsyncMock(return_value=_BATCH), AsyncMock())
    request = client.requests[0]
    # The request and the instruction are one user message after the role fixer (the fence sits on
    # the instruction part). Then the worker_reports call and result, the memory_recall call and
    # result that the harness adds, and last the message of the owner. The system prompt is not a
    # message of the request: the client takes it as its own argument.
    assert _roles(request) == ["user", "assistant", "tool", "assistant", "tool", "user"]
    assert _QUERY in request[0]["content"]
    assert request[0]["content"].index(_QUERY) < request[0]["content"].index("<turn_context>")
    assert _REPORT in request[2]["content"]
    assert request[-1]["content"] == _MID


# -- C3 -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stop_while_the_helpers_run_leaves_the_mark_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop ends the turn in ``step_init``; nothing reaches a model call."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    state = await _init_step(ctx, monkeypatch, None)
    assert state == TaskState.SYNTHESIS
    assert ctx.midturn_safe_point is False
    assert take.await_count == 0


@pytest.mark.asyncio
async def test_a_composed_reply_after_a_pause_leaves_the_mark_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed landing, and the owner chose "stop and show": the reply is composed, no call."""
    monkeypatch.setattr(
        ex,
        "_maybe_pause_for_constraint",
        AsyncMock(return_value=ConstraintDecision("stop_and_show", "user_choice")),
    )
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    failed = ExpansionResult(
        plan=MagicMock(is_fallback=False),
        sub_agent_results=[_sub_result(success=False, report_kind="ledger")],
        synthesis_context=_REPORT,
    )
    state = await _init_step(ctx, monkeypatch, failed)
    assert state == TaskState.SYNTHESIS
    assert ctx.turn_stopped_early is True
    assert ctx.midturn_safe_point is False
    assert take.await_count == 0


@pytest.mark.asyncio
async def test_a_planner_that_declines_returns_to_the_tool_loop_with_no_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No worker ran and none was skipped: no report joins the request, so the mark stays clear."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    state = await _init_step(ctx, monkeypatch, _expansion(results=0))
    assert state == TaskState.LLM_CALL
    assert ctx.synthesis_appended is False
    assert ctx.midturn_safe_point is False
    client = _client()
    await _llm_step(ctx, client)
    assert take.await_count == 0
    assert _MID not in json.dumps(client.requests[0])


def _state_stop(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(ex, "_is_turn_cancelled", lambda _sid: True)


def _state_stopped_early(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.turn_stopped_early = True


def _state_no_time(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.turn_started_monotonic -= settings.orchestrator_turn_lifetime_seconds + 1


def _state_compaction_gave_up(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.compaction_gave_up = True


def _state_kept_results_off(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(settings, "conversation_keep_tool_results", False)


def _state_no_think_suffix(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(settings, "llm_append_no_think_to_tool_prompts", True)


def _state_no_headroom(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(ex, "_midturn_headroom_tokens", lambda _c: 0)


def _state_forced_limit(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.force_synthesis_from_limit = True


def _state_cite_only(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.grounding_retry_pending = True


def _state_inline_fails(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    """The inline step finds no target: the block is not in a message, so nothing is taken."""
    mp.setattr(
        ex,
        "_inline_volatile_with_outcome",
        lambda messages, _block: (messages, InlineOutcome.NO_TARGET),
    )


def _state_no_mark(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.midturn_safe_point = False


_REFUSED = {
    "stop_requested": _state_stop,
    "stopped_early": _state_stopped_early,
    "no_time_left": _state_no_time,
    "compaction_gave_up": _state_compaction_gave_up,
    "kept_results_off": _state_kept_results_off,
    "no_think_suffix": _state_no_think_suffix,
    "no_headroom": _state_no_headroom,
    "forced_limit": _state_forced_limit,
    "cite_only_retry": _state_cite_only,
    "inline_fails": _state_inline_fails,
    "no_mark": _state_no_mark,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(_REFUSED))
async def test_no_take_after_the_helpers_in_a_state_that_the_rules_refuse(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3: the present rules hold on the first call after the helpers."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    assert await _init_step(ctx, monkeypatch, _expansion()) == TaskState.LLM_CALL
    assert ctx.midturn_safe_point is True  # the instrument: the mark is there before the state
    _REFUSED[state](ctx, monkeypatch)
    client = _client()

    await _llm_step(ctx, client)

    assert take.await_count == 0
    # no_time_left sends no request at all: the deadline ends the call first
    assert all(_MID not in json.dumps(r) for r in client.requests)
    assert ctx.midturn_texts == []
    assert ctx.midturn_safe_point is False  # used up: a retry never sees it


@pytest.mark.asyncio
async def test_the_normal_state_takes_one_message_which_proves_the_instrument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same run as the states above, with no state set: one take."""
    take = AsyncMock(return_value=_BATCH)
    ctx, client = await _helper_turn(monkeypatch, take, AsyncMock())
    assert take.await_count == 1
    assert client.requests[-1][-1] == {"role": "user", "content": _MID}


# -- C4 -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_later_step_keeps_the_earlier_bytes_of_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next round is a forward extension: the message is not taken twice, the block not again."""
    batches = iter([_BATCH, None])
    ctx, client = await _helper_turn(
        monkeypatch, AsyncMock(side_effect=lambda _h: next(batches)), AsyncMock()
    )
    _finish_round(ctx)
    await _llm_step(ctx, client)

    first, second = client.requests
    assert _is_prefix(first, second)
    assert json.dumps(second).count(_MID) == 1
    assert json.dumps(second).count("<turn_context>") == 1
    assert second[-1]["role"] == "tool"  # the second call takes nothing new


_TRACE = "t0000000000000000000000000000002"


def _rows(*, answer: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"role": "user", "content": _QUERY, "trace_id": _TRACE},
        {
            "role": "user",
            "content": _MID,
            "trace_id": _TRACE,
            MID_TURN_KEY: True,
            "metadata": {"queued_message_ids": ["q1"]},
        },
    ]
    if answer:
        rows.append({"role": "assistant", "content": "Train A with parking.", "trace_id": _TRACE})
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("with_round", [False, True])
async def test_the_next_turn_shows_each_text_one_time_in_order(
    with_round: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4: the turn with helpers and a message, read back by ``load_history``.

    ``capture_sent_turn`` finds the fence on the synthesis instruction, not on the request, so it
    captures nothing on a turn with helpers. The turn is stored in the plain form. The reports of
    the helpers are untrusted and are not stored; the rows hold the request and the message.
    """
    ctx, client = await _helper_turn(monkeypatch, AsyncMock(return_value=_BATCH), AsyncMock())
    rounds: list[list[RetainedCall]] = []
    if with_round:
        _finish_round(ctx)
        rounds = [[RetainedCall("bash", {"command": "ls"}, "ok", "c1")]]
        await _llm_step(ctx, client)
    sent = capture_sent_turn(ctx.messages, ctx.turn_request_index, ctx.noted_call_ids, (_MID,))
    assert sent is None  # the head of the request has no fence on this path

    exchanges = [e for e in [store_turn(rounds, _TRACE, sent)] if e is not None]
    for exchanges_in in (exchanges, []):
        loaded = load_history(_rows(), exchanges_in, limit_tokens=100_000)
        users = [str(m["content"]) for m in loaded.messages if m["role"] == "user"]
        assert users == [_QUERY, _MID]
        roles = [m["role"] for m in loaded.messages]
        assert loaded.messages[-1]["role"] == "assistant"
        assert loaded.messages[-1]["content"] == "Train A with parking."
        assert roles.count("user") == 2
        assert _REPORT not in json.dumps(loaded.messages)
    # The turn that crashed before its answer reads the same.
    crashed = load_history(_rows(answer=False), exchanges, limit_tokens=100_000)
    assert [str(m["content"]) for m in crashed.messages if m["role"] == "user"] == [_QUERY, _MID]


# -- C5 -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_without_a_waiting_message_sends_the_request_of_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C5: a taker that finds nothing, and no taker at all, send the same bytes."""
    empty = AsyncMock(return_value=None)
    ctx_a, client_a = await _helper_turn(monkeypatch, empty, AsyncMock())
    _, client_b = await _helper_turn(monkeypatch, None)

    assert empty.await_count == 1  # the instrument: the take ran and found nothing
    assert json.dumps(client_a.requests[0], sort_keys=True) == json.dumps(
        client_b.requests[0], sort_keys=True
    )
    assert ctx_a.midturn_texts == []


@pytest.mark.asyncio
async def test_a_failing_taker_never_fails_the_turn_and_sends_the_request_of_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fault of the take leaves the message waiting; the call goes on as before."""
    broken = AsyncMock(side_effect=RuntimeError("database down"))
    _, client_a = await _helper_turn(monkeypatch, broken, AsyncMock())
    _, client_b = await _helper_turn(monkeypatch, None)
    assert json.dumps(client_a.requests[0], sort_keys=True) == json.dumps(
        client_b.requests[0], sort_keys=True
    )
