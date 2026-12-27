"""FRE-1997 (stage 2) — a message that the owner sent during a turn reaches the running turn.

The turn takes the message at one safe point of ``step_llm_call``: after a tool round, before the
next request is built. It becomes the newest ``user`` message. These tests drive the real
``step_llm_call`` and ``step_tool_execution`` and read the exact messages that the client received.

* AC1: the request of round 2 holds the message after the last tool result; the read event comes
  after that call returned.
* The prefix: each request is a prefix of the next one, byte for byte. A seeded negative (a second
  inline of the turn block into the new message) proves that the check can fail.
* AC3: no take in any state that the design names, and one take in the normal state.
* AC5: a compaction keeps the message word for word; the capture reads it as the owner's words.

The text is synthetic. The summariser is mocked: the compressor role is a paid API.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.config.model_loader import resolve_role_definition
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.governance.models import Mode
from personal_agent.grounding.source_registry import SourceRegistry
from personal_agent.llm_client.models import Dialect, ModelDefinition, ModeSpec, Placement
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.context_window import estimate_messages_tokens
from personal_agent.orchestrator.types import ExecutionContext, MidTurnBatch, TaskState
from personal_agent.telemetry.trace import TraceContext

_QUERY = "Check the logs and tell me what failed overnight."
_MID = "Also look at the disk usage."
_LOCAL_KEY = "qwen4-35b-a3b"
_PRIMARY = resolve_role_definition("primary", model_key=_LOCAL_KEY)
assert _PRIMARY is not None and _PRIMARY.max_tokens is not None
_WSC = "personal_agent.orchestrator.within_session_compression"
_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a command.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    },
}
_BATCH = MidTurnBatch(ids=("00000000-0000-4000-8000-0000000000a1",), text=_MID)


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    saved_registry, saved_layer = ex._tool_registry, ex._tool_execution_layer
    ex._tool_registry = None
    token = set_current_selection({"primary": _LOCAL_KEY})
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    yield
    reset_current_selection(token)
    ex._tool_registry, ex._tool_execution_layer = saved_registry, saved_layer


def _ctx(take: AsyncMock | None, confirm: AsyncMock | None = None) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="sess-fre1997",
        trace_id="trace-fre1997",
        user_message=_QUERY,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": _QUERY}],
        midturn_take=take,
        midturn_confirm=confirm,
    )
    ctx.turn_started_at = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    ctx.salient_highlights = "HIGHLIGHT-MARKER"
    return ctx


def _client(log: list[str] | None = None) -> MagicMock:
    client = MagicMock()
    client.model_configs = {}
    client.dialect_for_role = MagicMock(return_value=None)
    session_requests: list[list[dict[str, Any]]] = []
    client.requests = session_requests
    counter = {"n": 0}

    async def respond(**kwargs: Any) -> dict[str, Any]:
        session_requests.append(copy.deepcopy(list(kwargs["messages"])))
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


def _finish_round(ctx: ExecutionContext, *, safe_point: bool = True) -> None:
    """What ``step_tool_execution`` does at its normal exit, reduced to its shape."""
    for call in ctx.messages[-1].get("tool_calls") or []:
        ctx.messages.append(
            {"tool_call_id": call["id"], "role": "tool", "name": "bash", "content": "ok"}
        )
    ctx.tool_iteration_count += 1
    ctx.midturn_safe_point = safe_point


def _is_prefix(earlier: list[dict[str, Any]], later: list[dict[str, Any]]) -> bool:
    return len(earlier) <= len(later) and later[: len(earlier)] == earlier


# ── AC1 and the prefix ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_message_sent_in_round_1_is_in_the_request_of_round_2_and_read_after_the_call() -> (
    None
):
    """A message sent in round 1 is in the request of round 2 and read after the call."""
    events: list[str] = []

    async def take(headroom: int) -> MidTurnBatch | None:
        events.append("take")
        assert headroom > 0
        return _BATCH

    async def confirm(batch: MidTurnBatch) -> None:
        events.append(f"read:{len(batch.ids)}")

    ctx = _ctx(AsyncMock(side_effect=take), AsyncMock(side_effect=confirm))
    client = _client(events)

    await _llm_step(ctx, client)  # call 1: no round has run, so no safe point
    assert events == ["respond"]
    _finish_round(ctx)
    await _llm_step(ctx, client)  # call 2: the safe point

    second = client.requests[1]
    assert second[-1] == {"role": "user", "content": _MID}
    assert second[-2]["role"] == "tool"
    assert events == ["respond", "take", "respond", "read:1"]  # the read follows the call
    assert ctx.midturn_texts == [_MID]
    assert ctx.midturn_unread is None


@pytest.mark.asyncio
async def test_each_request_is_a_prefix_of_the_next_across_three_rounds() -> None:
    """Each request is a prefix of the next across three rounds."""
    batches = iter([_BATCH, None])
    ctx = _ctx(AsyncMock(side_effect=lambda _h: next(batches)), AsyncMock())
    client = _client()

    for _ in range(3):
        await _llm_step(ctx, client)
        _finish_round(ctx)

    first, second, third = client.requests
    assert _is_prefix(first, second)
    assert _is_prefix(second, third)
    assert second[-1]["content"] == _MID and _MID not in str(first)
    # The turn block is in the request message one time, and not in the new message.
    text = json.dumps(third)
    assert text.count("<turn_context>") == 1
    assert text.count("HIGHLIGHT-MARKER") == 1


@pytest.mark.asyncio
async def test_the_prefix_check_fails_when_the_block_is_inlined_a_second_time() -> None:
    """Seeded negative: the instrument must be able to fail."""
    batches = iter([_BATCH, None])
    ctx = _ctx(AsyncMock(side_effect=lambda _h: next(batches)), AsyncMock())
    client = _client()

    await _llm_step(ctx, client)
    _finish_round(ctx)
    await _llm_step(ctx, client)  # takes the message
    _finish_round(ctx)
    ctx.turn_context_inlined = False  # the defect: the inline step runs again
    await _llm_step(ctx, client)

    _, second, third = client.requests
    assert not _is_prefix(second, third)
    assert json.dumps(third).count("<turn_context>") == 2


# ── AC3: no take in the states of the design ─────────────────────────────────────────────


def _state_forced_limit(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.force_synthesis_from_limit = True


def _state_forced_retry(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.force_synthesis_retry = True


def _state_forced_context(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.force_synthesis_from_context = True


def _state_cite_only(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.grounding_retry_pending = True


def _state_compaction_gave_up(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.compaction_gave_up = True


def _state_stop(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(ex, "_is_turn_cancelled", lambda _sid: True)


def _state_stopped_early(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.turn_stopped_early = True


def _state_no_time(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.turn_started_monotonic -= settings.orchestrator_turn_lifetime_seconds + 1


def _state_kept_results_off(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(settings, "conversation_keep_tool_results", False)


def _state_no_safe_point(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.midturn_safe_point = False  # an early exit of the tool step left the mark clear


def _state_block_not_inlined(ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    ctx.turn_context_inlined = False


def _state_no_headroom(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(ex, "_midturn_headroom_tokens", lambda _c: 0)


def _state_no_think_suffix(_ctx: ExecutionContext, mp: pytest.MonkeyPatch) -> None:
    mp.setattr(settings, "llm_append_no_think_to_tool_prompts", True)


def _state_normal(_ctx: ExecutionContext, _mp: pytest.MonkeyPatch) -> None:
    return None


_STATES = {
    "forced_limit": _state_forced_limit,
    "forced_retry": _state_forced_retry,
    "forced_context": _state_forced_context,
    "cite_only_retry": _state_cite_only,
    "compaction_gave_up": _state_compaction_gave_up,
    "stop_requested": _state_stop,
    "stopped_early": _state_stopped_early,
    "no_time_left": _state_no_time,
    "kept_results_off": _state_kept_results_off,
    "no_safe_point": _state_no_safe_point,
    "block_not_inlined": _state_block_not_inlined,
    "no_headroom": _state_no_headroom,
    "no_think_suffix": _state_no_think_suffix,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(_STATES))
async def test_no_take_in_this_state(state: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """No take in this state."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    _STATES[state](ctx, monkeypatch)

    await _llm_step(ctx, client)

    assert take.await_count == 0
    assert _MID not in json.dumps(client.requests[-1])
    assert ctx.midturn_texts == []
    assert ctx.midturn_safe_point is False  # the mark is used up: a retry never sees it


@pytest.mark.asyncio
async def test_the_normal_state_takes_one_message_which_proves_the_instrument() -> None:
    """The normal state takes one message which proves the instrument."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)

    await _state_normal_run(ctx, client)

    assert take.await_count == 1
    assert client.requests[-1][-1] == {"role": "user", "content": _MID}


async def _state_normal_run(ctx: ExecutionContext, client: MagicMock) -> None:
    await _llm_step(ctx, client)


@pytest.mark.asyncio
async def test_a_turn_without_a_taker_takes_nothing() -> None:
    """The warm-up, the CLI and a probe turn pass no taker."""
    ctx = _ctx(None)
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    await _llm_step(ctx, client)
    assert ctx.midturn_texts == []


@pytest.mark.asyncio
async def test_a_helper_run_never_reaches_the_safe_point() -> None:
    """A helper (sub-agent) runs its own loop. If it ever called the take, this spy would see it."""
    from personal_agent.orchestrator.sub_agent import run_sub_agent
    from personal_agent.orchestrator.sub_agent_types import SubAgentSpec

    spy_take = AsyncMock()
    spy_step = AsyncMock()
    client = MagicMock()
    client.respond = AsyncMock(return_value="helper answer")
    spec = SubAgentSpec(
        task="a task",
        context=[{"role": "user", "content": "do the thing"}],
        max_tokens=1024,
        timeout_seconds=30.0,
    )
    with (
        patch.object(ex, "_take_midturn_messages", spy_take),
        patch.object(ex, "step_llm_call", spy_step),
    ):
        result = await run_sub_agent(spec=spec, llm_client=client, trace_id="t-helper")
    assert result.success is True
    spy_take.assert_not_awaited()
    spy_step.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_taker_never_fails_the_turn() -> None:
    """A failing taker never fails the turn."""
    ctx = _ctx(AsyncMock(side_effect=RuntimeError("database down")), AsyncMock())
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    assert await _llm_step(ctx, client) is TaskState.TOOL_EXECUTION
    assert ctx.midturn_texts == []


@pytest.mark.asyncio
async def test_the_take_is_bounded_by_the_room_before_the_compaction_trigger() -> None:
    """The take is bounded by the room before the compaction trigger."""
    seen: list[int] = []

    async def take(headroom: int) -> MidTurnBatch | None:
        seen.append(headroom)
        return None

    ctx = _ctx(AsyncMock(side_effect=take))
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    await _llm_step(ctx, client)
    assert len(seen) == 1
    window = _PRIMARY.context_length  # type: ignore[union-attr]
    assert 0 < seen[0] < window


# ── The safe point is set by the normal exit of the tool step only ───────────────────────


def _tool_ctx() -> ExecutionContext:
    ctx = _ctx(AsyncMock())
    # A call of a tool that does not exist: the dispatch answers with an error, and the step ends
    # at its normal exit, as it does after a real round.
    ctx.messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "no_such_tool", "arguments": "{}"},
                }
            ],
        }
    )
    return ctx


async def _tool_step(ctx: ExecutionContext) -> TaskState:
    layer = MagicMock()
    layer.execute_batch = AsyncMock(return_value=[])
    with (
        patch.object(ex, "_get_tool_execution_layer", lambda: layer),
        patch.object(ex, "_report_turn_progress", AsyncMock()),
    ):
        return await ex.step_tool_execution(ctx, MagicMock(), TraceContext.new_trace())


@pytest.mark.asyncio
async def test_the_normal_exit_of_the_tool_step_opens_the_safe_point() -> None:
    """The normal exit of the tool step opens the safe point."""
    ctx = _tool_ctx()
    assert await _tool_step(ctx) is TaskState.LLM_CALL
    assert ctx.midturn_safe_point is True


@pytest.mark.asyncio
async def test_a_limit_exit_of_the_tool_step_leaves_the_safe_point_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A limit exit of the tool step leaves the safe point closed."""
    monkeypatch.setattr(ex, "_resolve_max_iterations", lambda _ctx: 0)
    monkeypatch.setattr(ex, "_maybe_pause_for_constraint", AsyncMock(return_value="finish_now"))
    ctx = _tool_ctx()
    assert await _tool_step(ctx) is TaskState.LLM_CALL
    assert ctx.force_synthesis_from_limit is True
    assert ctx.midturn_safe_point is False


@pytest.mark.asyncio
async def test_a_stop_before_the_tool_round_leaves_the_safe_point_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop before the tool round leaves the safe point closed."""
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: True)
    monkeypatch.setattr(ex, "_emit_turn_cancelled", AsyncMock())
    ctx = _tool_ctx()
    assert await _tool_step(ctx) is TaskState.SYNTHESIS
    assert ctx.midturn_safe_point is False


# ── AC5: compaction, the capture and the source check ────────────────────────────────────

_REQUEST = "<turn_context>\nCurrent date: 2026-12-27\n</turn_context>\n\nBuild the report."
_WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet "


def _long_turn(rounds: int = 14, mid_after: int = 2) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "an earlier question"},
        {"role": "assistant", "content": "an earlier answer"},
        {"role": "user", "content": _REQUEST},
    ]
    for i in range(rounds):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": f"c{i}",
                "name": "read",
                "content": f"r{i} " + _WORDS * 500,
            }
        )
        if i == mid_after:
            messages.append({"role": "user", "content": _MID})
    return messages


async def _compact(texts: list[str], summary: str) -> list[dict[str, Any]]:
    ctx = _ctx(None)
    ctx.messages = _long_turn()
    ctx.turn_context_inlined = True
    ctx.turn_request_index = 3
    ctx.midturn_texts = list(texts)
    assert estimate_messages_tokens(ctx.messages) > 0
    client = MagicMock()
    client.model_configs = {}
    client.dialect_for_role.return_value = None
    client.respond = AsyncMock(
        return_value={
            "content": "done",
            "tool_calls": [],
            "response_id": None,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )
    summarise = AsyncMock(return_value=(summary, 7))
    with (
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=client),
        patch(
            "personal_agent.orchestrator.executor.get_default_registry",
            return_value=MagicMock(get_tool_definitions_for_llm=MagicMock(return_value=[])),
        ),
        patch.object(ex, "_resolve_answering_deployment", lambda _c: _PRIMARY_DEPLOYMENT),
        patch.object(ex, "_evict_replayed_results", lambda *_a: False),
        patch(f"{_WSC}.summarize_middle", summarise),
        patch(f"{_WSC}.record_compression", AsyncMock()),
        patch(f"{_WSC}.needs_hard_compression", lambda *_a, **_k: True),
    ):
        await ex.step_llm_call(ctx, MagicMock(), TraceContext.new_trace())
    return list(client.respond.await_args.kwargs["messages"])


class _Deployment:
    """A small window, so that the compaction keeps only the newest rounds."""

    context_length = 20_000
    max_tokens = 1_000
    is_local = True


_PRIMARY_DEPLOYMENT = _Deployment()


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", ["THE-SUMMARY", ""], ids=["with_summary", "without_summary"])
async def test_a_forced_compaction_keeps_the_message_word_for_word(summary: str) -> None:
    """A forced compaction keeps the message word for word."""
    sent = await _compact([_MID], summary)
    contents = [m["content"] for m in sent if m["role"] == "user"]
    assert any(c == _MID or c.endswith(_MID) for c in contents)
    assert sum(_MID in str(m.get("content")) for m in sent) == 1
    # The compaction did run: the request is smaller than the turn was.
    size = sum(len(str(m.get("content"))) for m in sent)
    assert size < sum(len(str(m.get("content"))) for m in _long_turn()) / 2


@pytest.mark.asyncio
async def test_without_the_keep_rule_the_summary_would_take_the_message() -> None:
    """Seeded negative: the message is in an older round, so only the rule saves it."""
    sent = await _compact([], "THE-SUMMARY")
    assert all(_MID not in str(m.get("content")) for m in sent)


def test_the_capture_and_the_reflection_read_the_message_as_the_owners_words() -> None:
    """The capture and the reflection read the message as the owners words."""
    ctx = _ctx(None)
    assert ex._owner_words(ctx) == _QUERY
    ctx.midturn_texts = [_MID, "And the memory."]
    assert ex._owner_words(ctx) == f"{_QUERY}\n\n{_MID}\n\nAnd the memory."
    assert ctx.user_message == _QUERY  # the code at the start of the turn reads it unchanged


@pytest.mark.asyncio
async def test_the_source_check_knows_the_message_as_user_stated_text() -> None:
    """The source check knows the message as user stated text."""
    ctx = _ctx(AsyncMock(return_value=_BATCH), AsyncMock())
    ctx.source_registry = SourceRegistry(turn_id=ctx.trace_id, tool_registry=MagicMock())
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    await _llm_step(ctx, client)
    assert any(_MID in s.content for s in ctx.source_registry.sources())


@pytest.mark.asyncio
async def test_the_kept_message_takes_its_room_before_the_tail_is_chosen() -> None:
    """The kept message counts in the fixed size, so a long one leaves fewer rounds in the tail."""
    from personal_agent.orchestrator import within_session_compression as wsc

    big = "mid " * 3000
    turn = _long_turn()
    turn = [{**m, "content": big} if m.get("content") == _MID else m for m in turn]

    async def run(keep: frozenset[str]) -> int:
        with patch(f"{_WSC}.summarize_middle", AsyncMock(return_value=("S", 1))):
            out = await wsc.compact_turn_in_place(
                turn,
                trace_id="t",
                session_id="s",
                request_index=3,
                tail_tokens=100_000,
                target_tokens=32_000,
                overhead_tokens=0,
                keep_user_texts=keep,
            )
        assert out is not None
        return sum(1 for m in out.messages if m.get("role") == "tool")

    kept_tools_with = await run(frozenset({big}))
    kept_tools_without = await run(frozenset())
    assert kept_tools_with < kept_tools_without


# ── The chat template of a local model (FRE-1997, review) ────────────────────────────────


def _local_client(dialect: Dialect, **mode: Any) -> MagicMock:
    """A local client whose default mode is the given one."""
    fields: dict[str, Any] = {
        "id": "stub-local",
        "modes": {"m": ModeSpec(**mode)},
        "default_mode": "m",
        "dialect": dialect,
    }
    definition = ModelDefinition.model_construct(**fields)
    client = MagicMock()
    client.placement = Placement.LOCAL
    client.model_def = definition
    client.dialect_for_role = MagicMock(return_value=dialect)
    return client


@pytest.mark.parametrize(
    ("dialect", "mode", "keep", "drops"),
    [
        (
            Dialect.LLAMACPP_QWEN4,
            {"enable_thinking": True, "reasoning_effort": "high"},
            True,
            False,
        ),
        (
            Dialect.LLAMACPP_QWEN4,
            {"enable_thinking": True, "reasoning_effort": "high"},
            False,
            True,
        ),
        (Dialect.LLAMACPP_QWEN4, {"enable_thinking": False}, False, False),
        (Dialect.LLAMACPP_QWEN, {"enable_thinking": False}, True, False),
        (Dialect.LLAMACPP_QWEN, {}, True, True),
        (Dialect.LLAMACPP_NEMOCHONK, {"reasoning_effort": "high"}, True, True),
    ],
    ids=["qwen4_on_kept", "qwen4_on_not_kept", "qwen4_off", "qwen_off", "qwen_on", "nemochonk"],
)
def test_a_template_that_drops_the_reasoning_blocks_the_take(
    dialect: Dialect,
    mode: dict[str, Any],
    keep: bool,
    drops: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thinking on with no preserve_thinking true drops the reasoning of every earlier round."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", keep)
    assert ex._template_drops_reasoning(_local_client(dialect, **mode)) is drops


def test_a_paid_client_has_no_local_template_to_drop_anything() -> None:
    """A paid client has no local template to drop anything."""
    client = _local_client(Dialect.LLAMACPP_QWEN, enable_thinking=True)
    client.placement = Placement.CLOUD
    assert ex._template_drops_reasoning(client) is False


@pytest.mark.asyncio
async def test_the_take_waits_when_the_template_of_the_local_model_drops_the_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The take waits when the template drops the reasoning, and the log names the reason."""
    take = AsyncMock(return_value=_BATCH)
    ctx = _ctx(take, AsyncMock())
    client = _client()
    await _llm_step(ctx, client)
    _finish_round(ctx)
    monkeypatch.setattr(ex, "_template_drops_reasoning", lambda _c: True)

    await _llm_step(ctx, client)

    assert take.await_count == 0
    assert _MID not in json.dumps(client.requests[-1])


def test_the_capture_record_holds_the_request_and_the_message_as_the_owners_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capture that is written holds the text. This reads the record, not the helper."""
    from uuid import uuid4

    ctx = _ctx(None)
    ctx.user_id = uuid4()
    ctx.final_reply = "done"
    ctx.midturn_texts = [_MID]
    written: list[Any] = []
    monkeypatch.setattr("personal_agent.captains_log.capture.write_capture", written.append)

    ex._write_task_capture(ctx, outcome="completed")

    assert len(written) == 1
    assert written[0].user_message == f"{_QUERY}\n\n{_MID}"


@pytest.mark.asyncio
async def test_the_span_extractor_gets_the_owners_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grounding span extractor reads the request and the message that the turn took."""
    seen: dict[str, Any] = {}

    class _Extractor:
        def __init__(self, _client: Any) -> None:
            return None

        async def extract(self, reply: str, *, user_message: str, trace_ctx: Any) -> Any:
            seen["user_message"] = user_message
            raise RuntimeError("stop here: only the input is read")

    monkeypatch.setattr("personal_agent.grounding.extractor.ModelSpanExtractor", _Extractor)
    monkeypatch.setattr(
        "personal_agent.llm_client.factory.get_llm_client", lambda **_k: MagicMock()
    )
    ctx = _ctx(None)
    ctx.final_reply = "an answer"
    ctx.midturn_texts = [_MID]
    ctx.source_registry = MagicMock()
    await ex._verify_grounding(ctx, TraceContext.new_trace())
    assert seen["user_message"] == f"{_QUERY}\n\n{_MID}"
