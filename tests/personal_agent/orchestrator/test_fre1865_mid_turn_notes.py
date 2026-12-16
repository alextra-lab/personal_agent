"""FRE-1865 — three mid-turn notes ride on a tool result, not on a new user message.

A ``user`` message after the tool results is the turn's new last user turn. With
``preserve_thinking`` off, the Qwen chat templates then drop the reasoning of every earlier
assistant message, and the backend prefills the whole turn again (FRE-1524 showed this for the
tool-budget countdown). Three more notes had the same shape:

* the forced-synthesis prompt, sent when the tool limit or the spend limit ends the tool loop;
* ``BROKEN_TOOL_CALL_NOTE``, sent when the model wrote a tool call as text;
* the cut-tool-call note, sent when a local call stopped at its output bound inside a tool call.

These tests drive the real ``step_tool_execution`` and ``step_llm_call`` and read the exact
message list that the client received.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.config import settings
from personal_agent.governance.models import Mode
from personal_agent.llm_client.models import Dialect, Placement
from personal_agent.llm_client.tool_call_parser import BROKEN_TOOL_CALL_NOTE
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.tool_dispatch import deliver_mid_turn_note
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.trace import TraceContext

_QUERY = "Compare two sorting algorithms and report their costs."
_LIMIT_PROMPT = "You have reached the tool call limit"
_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}
_BOUND = 16384


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Iterator[None]:
    saved_registry, saved_layer = ex._tool_registry, ex._tool_execution_layer
    ex._tool_registry = None
    yield
    ex._tool_registry, ex._tool_execution_layer = saved_registry, saved_layer


def _call(call_id: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "web_search", "arguments": json.dumps({"query": call_id})},
    }


def _assistant(call_ids: list[str], reasoning: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "reasoning_content": reasoning,
        "tool_calls": [_call(call_id) for call_id in call_ids],
    }


def _result(call_id: str, text: str = "a result") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": "web_search", "content": text}


def _ctx(*, rounds: int = 1, pending: list[str] | None = None) -> ExecutionContext:
    """A turn with ``rounds`` finished tool rounds, and optionally one round not yet run."""
    ctx = ExecutionContext(
        session_id="session-fre1865",
        trace_id="trace-fre1865",
        user_message=_QUERY,
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": _QUERY}],
    )
    ctx.turn_started_at = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
    # The turn's first call has already added the volatile fence and the memory exchange.
    ctx.turn_context_inlined = True
    for n in range(1, rounds + 1):
        ctx.messages.append(_assistant([f"r{n}"], f"I reason about round {n}."))
        ctx.messages.append(_result(f"r{n}", f"result {n}"))
    ctx.tool_iteration_count = rounds
    if pending:
        ctx.messages.append(_assistant(pending, "I want more lookups."))
    return ctx


def _text_response(text: str = "The answer.") -> dict[str, Any]:
    return {
        "content": text,
        "tool_calls": [],
        "response_id": None,
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _broken_response() -> dict[str, Any]:
    return _text_response('<tool_call>{"name": "web_search", "arguments": {"query": "x"}}')


def _length_response() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "w" * 50,
        "tool_calls": [{"id": "cut_1", "name": "web_search", "arguments": {"query": "cut"}}],
        "reasoning_trace": None,
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": _BOUND,
            "total_tokens": 1000 + _BOUND,
        },
        "response_id": None,
        "raw": {},
        "finish_reason": "length",
    }


def _client(*responses: dict[str, Any], dialect: Dialect = Dialect.LLAMACPP_QWEN) -> MagicMock:
    client = MagicMock()
    client.model_configs = {}
    client.provider = "slm_local"
    client.dialect_for_role.return_value = dialect
    client.respond = AsyncMock(side_effect=list(responses))
    return client


def _local(client: MagicMock) -> MagicMock:
    client.placement = Placement.LOCAL
    client.max_tokens = _BOUND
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


async def _tool_step(ctx: ExecutionContext) -> TaskState:
    with patch.object(ex, "_report_turn_progress", AsyncMock()):
        return await ex.step_tool_execution(ctx, MagicMock(), TraceContext.new_trace())


def _sent(client: MagicMock, call_index: int = -1) -> list[dict[str, Any]]:
    return list(client.respond.await_args_list[call_index].kwargs["messages"])


def _users(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m["role"] == "user"]


def _no_user_after_the_last_tool_result(messages: list[dict[str, Any]]) -> bool:
    last_tool = max(i for i, m in enumerate(messages) if m["role"] == "tool")
    return all(m["role"] != "user" for m in messages[last_tool:])


# ── The helper ───────────────────────────────────────────────────────────────────────────


def test_the_helper_puts_the_note_on_the_last_tool_result_in_a_copy() -> None:
    result = _result("r1", "result 1")
    messages = [{"role": "user", "content": "q"}, _assistant(["r1"], "x"), result]

    deliver_mid_turn_note(messages, "NOTE")

    assert messages[-1] == {**result, "content": "result 1\n\nNOTE"}
    assert result["content"] == "result 1"  # the shared dict is untouched
    assert len(messages) == 3


def test_the_helper_falls_back_to_a_user_message_when_no_tool_result_ends_the_list() -> None:
    messages = [{"role": "user", "content": "q"}]

    deliver_mid_turn_note(messages, "NOTE")

    assert messages[-1] == {"role": "user", "content": "NOTE"}


# ── Forced synthesis, from the real gates ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dialect", "tools_kept"), [(Dialect.LLAMACPP_QWEN, True), (Dialect.SCALEWAY, False)]
)
async def test_forced_synthesis_from_the_tool_limit_sends_no_user_note_after_tool_results(
    monkeypatch: pytest.MonkeyPatch, dialect: Dialect, tools_kept: bool
) -> None:
    """The gate answers the pending calls; the prompt rides on the last answer.

    Both request shapes are checked: tools kept with ``tool_choice="none"``, and tools dropped.
    """
    monkeypatch.setattr(ex, "_resolve_max_iterations", lambda _ctx: 1)
    ctx = _ctx(rounds=1, pending=["p1", "p2"])
    ctx.tool_iteration_count = 1  # the gate adds one: 2 > 1

    with patch.object(ex, "_maybe_pause_for_constraint", AsyncMock(return_value="finish_now")):
        assert await _tool_step(ctx) is TaskState.LLM_CALL
    assert ctx.force_synthesis_from_limit is True
    client = _client(_text_response(), dialect=dialect)
    await _llm_step(ctx, client)

    sent = _sent(client)
    kwargs = client.respond.await_args.kwargs
    assert bool(kwargs["tools"]) is tools_kept
    assert kwargs["tool_choice"] == ("none" if tools_kept else None)
    # The model still receives the prompt, on the last tool result.
    assert _no_user_after_the_last_tool_result(sent)
    assert [m["role"] for m in _users(sent)] == ["user"]
    assert sent[-1]["role"] == "tool"
    assert sent[-1]["tool_call_id"] == "p2"
    assert sent[-1]["content"].endswith(
        "synthesize a complete, helpful answer to the user's original request."
    )
    assert _LIMIT_PROMPT in sent[-1]["content"]


@pytest.mark.asyncio
async def test_the_pending_calls_are_answered_once_each_in_order_and_say_they_did_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ex, "_resolve_max_iterations", lambda _ctx: 1)
    ctx = _ctx(rounds=1, pending=["p1", "p2", "p3"])
    ctx.tool_iteration_count = 1
    before = [dict(m) for m in ctx.messages]

    with patch.object(ex, "_maybe_pause_for_constraint", AsyncMock(return_value="finish_now")):
        await _tool_step(ctx)

    # Everything before the answers is untouched, so the cached prefix holds.
    assert ctx.messages[: len(before)] == before
    answers = ctx.messages[len(before) :]
    assert [m["role"] for m in answers] == ["tool", "tool", "tool"]
    assert [m["tool_call_id"] for m in answers] == ["p1", "p2", "p3"]
    for answer in answers:
        payload = json.loads(answer["content"])
        assert payload["error"]["code"] == "limit_reached"
        assert "NOT run" in payload["error"]["message"]
        assert "tool call limit" in payload["error"]["message"]
    # Recorded as failed invocations, like the cut calls: none counts as executed.
    assert [r["success"] for r in ctx.tool_results] == [False, False, False]
    assert ctx.last_tool_execution_count == 0


@pytest.mark.asyncio
async def test_forced_synthesis_from_the_spend_limit_answers_the_pending_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ex, "_answering_is_local", lambda _ctx: False)
    monkeypatch.setattr(settings, "orchestrator_spend_threshold", 2)
    ctx = _ctx(rounds=1, pending=["p1"])
    ctx.tool_iteration_count = 1  # the gate adds one: the threshold of 2 is crossed

    with patch.object(ex, "_maybe_pause_for_constraint", AsyncMock(return_value="stop_turn")):
        assert await _tool_step(ctx) is TaskState.LLM_CALL
    client = _client(_text_response())
    await _llm_step(ctx, client)

    sent = _sent(client)
    assert _no_user_after_the_last_tool_result(sent)
    assert sent[-1]["tool_call_id"] == "p1"
    answer = json.loads(
        next(m for m in sent if m.get("tool_call_id") == "p1")["content"].split("\n\n")[0]
    )
    assert answer["error"]["code"] == "limit_reached"
    assert "spend" in answer["error"]["message"]
    assert _LIMIT_PROMPT in sent[-1]["content"]


@pytest.mark.asyncio
async def test_a_large_last_tool_result_still_ends_with_the_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing between the history and the client cuts the tail of the last tool result."""
    monkeypatch.setattr(ex, "_resolve_max_iterations", lambda _ctx: 1)
    ctx = _ctx(rounds=1)
    ctx.messages[-1]["content"] = "data " * 40_000
    ctx.messages.append(_assistant(["p1"], "more."))
    ctx.tool_iteration_count = 1

    with patch.object(ex, "_maybe_pause_for_constraint", AsyncMock(return_value="finish_now")):
        await _tool_step(ctx)
    client = _client(_text_response())
    await _llm_step(ctx, client)

    sent = _sent(client)
    big = next(m for m in sent if m.get("tool_call_id") == "r1")
    assert len(big["content"]) >= 200_000
    assert sent[-1]["content"].endswith("original request.")


# ── BROKEN_TOOL_CALL_NOTE ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_broken_call_note_rides_on_the_last_tool_result() -> None:
    ctx = _ctx(rounds=1)
    client = _client(_broken_response(), _text_response())

    assert await _llm_step(ctx, client) is TaskState.LLM_CALL
    await _llm_step(ctx, client)

    sent = _sent(client)
    assert _no_user_after_the_last_tool_result(sent)
    assert [m["role"] for m in _users(sent)] == ["user"]
    assert sent[-1]["role"] == "tool"
    assert sent[-1]["content"].endswith(f"\n\n{BROKEN_TOOL_CALL_NOTE}")
    assert sent[-1]["content"].startswith("result 1")


@pytest.mark.asyncio
async def test_the_broken_call_note_on_the_first_call_keeps_the_user_message() -> None:
    """No tool result ends the list, and no earlier reasoning follows the query: the old form."""
    ctx = _ctx(rounds=0)
    client = _client(_broken_response(), _text_response())

    await _llm_step(ctx, client)
    await _llm_step(ctx, client)

    # The request shaping merges two user messages in a row: the note ends the user message.
    last = _sent(client)[-1]
    assert last["role"] == "user"
    assert last["content"].endswith(BROKEN_TOOL_CALL_NOTE)


# ── The cut-tool-call note (local path) ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_cut_call_note_rides_on_the_last_tool_result() -> None:
    ctx = _ctx(rounds=1)
    client = _local(_client(_length_response(), _text_response()))

    with patch.object(ex, "_report_turn_progress", AsyncMock()):
        assert await _llm_step(ctx, client) is TaskState.LLM_CALL
        await _llm_step(ctx, client)

    sent = _sent(client)
    assert ctx.length_stop_retries == 1
    assert _no_user_after_the_last_tool_result(sent)
    assert sent[-1]["role"] == "tool"
    assert sent[-1]["content"].endswith(f"\n\n{ex._CUT_TOOL_CALL_NOTE}")
    # The cut call never entered history.
    assert all("cut_1" not in json.dumps(m) for m in sent)


@pytest.mark.asyncio
async def test_the_cut_call_note_on_the_first_call_keeps_the_user_message() -> None:
    ctx = _ctx(rounds=0)
    client = _local(_client(_length_response(), _text_response()))

    with patch.object(ex, "_report_turn_progress", AsyncMock()):
        await _llm_step(ctx, client)
        await _llm_step(ctx, client)

    last = _sent(client)[-1]
    assert last["role"] == "user"
    assert last["content"].endswith(ex._CUT_TOOL_CALL_NOTE)
