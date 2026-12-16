"""A reply that is only a broken tool call is not an answer (FRE-1801).

On 2026-12-03 a main model answered with ``<tool_call>service_health_skill_load</tool_call>``
as its whole content, with no structured tool call. No parser reads that form, so the gateway
stored the text as the answer and marked the turn ``completed``, and two helper reports were lost.

The main-model tests drive the real ``step_llm_call`` with a fake client, round after round, the
way the driver loop does. The helper tests drive the real ``run_sub_agent``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog.testing

import personal_agent.orchestrator.executor as ex
from personal_agent.governance.models import Mode
from personal_agent.grounding.enforcement import TurnDecision
from personal_agent.llm_client.adapters import adapt_chat_completions_response
from personal_agent.llm_client.models import Dialect
from personal_agent.llm_client.tool_call_parser import (
    BROKEN_TOOL_CALL_NOTE,
    is_only_tool_call_markup,
)
from personal_agent.llm_client.types import LLMTimeout
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.sub_agent import run_sub_agent
from personal_agent.orchestrator.sub_agent_types import SubAgentResult, SubAgentSpec
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.orchestrator.within_session_compression import TurnCompaction
from personal_agent.telemetry.trace import TraceContext

_BROKEN = "<tool_call>service_health_skill_load</tool_call>"
_ANSWER = "The services are healthy. Both helpers found no fault."
_DEPLOYMENT = "glm-5.3-scaleway"
_PROVIDER = "scaleway"
_GLM_CUT_CALL = "<tool_call>web_search\n<arg_key>query</arg_key>\n<arg_value>x"
_CITE_DIRECTIVE = "Cite each statement."
_EARLIER_TURN_ANSWER = "An answer of an earlier turn."
_REASONING_ANSWER = "The reasoning channel holds this turn answer."
_EVENT = "broken_tool_call_reply"
_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}


@pytest.fixture(autouse=True)
def _restore_executor_tool_globals() -> Iterator[None]:
    saved_registry, saved_layer = ex._tool_registry, ex._tool_execution_layer
    ex._tool_registry = None
    yield
    ex._tool_registry, ex._tool_execution_layer = saved_registry, saved_layer


def _ctx() -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="00000000-0000-4000-8000-000000001801",
        trace_id="trace-fre1801",
        user_message="run a deep health check",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        messages=[{"role": "user", "content": "run a deep health check"}],
    )
    ctx.user_id = uuid4()
    return ctx


def _helper_result(task: str, summary: str) -> SubAgentResult:
    return SubAgentResult(
        task_id=uuid4(),
        spec_task=task,
        summary=summary,
        full_output=summary,
        tools_used=[],
        token_count=0,
        duration_ms=1.0,
        success=True,
    )


def _with_helper_reports(ctx: ExecutionContext) -> None:
    ctx.sub_agent_results = [
        _helper_result("check the gateway", "GATEWAY-REPORT: all routes answer."),
        _helper_result("check the stores", "STORES-REPORT: all stores answer."),
    ]


def _response(content: str, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": tool_calls or [],
        "reasoning_trace": None,
        "usage": {"prompt_tokens": 100, "completion_tokens": 8, "total_tokens": 108},
        "response_id": None,
        "raw": {},
        "finish_reason": "stop",
    }


def _client(*responses: dict[str, Any]) -> MagicMock:
    client = MagicMock()
    client.model_configs = {}
    client.provider = _PROVIDER
    client.respond = AsyncMock(side_effect=list(responses))
    return client


_NOTE_MESSAGE = {"role": "user", "content": BROKEN_TOOL_CALL_NOTE}


def _rides_on_the_last_tool_result(messages: list[dict[str, Any]]) -> bool:
    """The note ends the last tool result, and no user message follows a tool result (FRE-1865)."""
    last_tool = max(i for i, m in enumerate(messages) if m["role"] == "tool")
    return last_tool == len(messages) - 1 and str(messages[-1]["content"]).endswith(
        f"\n\n{BROKEN_TOOL_CALL_NOTE}"
    )


async def _step(ctx: ExecutionContext, client: MagicMock) -> TaskState:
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


async def _run_turn(ctx: ExecutionContext, client: MagicMock) -> TaskState:
    """Call ``step_llm_call`` until the state leaves ``LLM_CALL``, as the driver loop does."""
    state = TaskState.LLM_CALL
    for _ in range(5):
        state = await _step(ctx, client)
        if state is not TaskState.LLM_CALL:
            return state
    raise AssertionError("the turn did not leave LLM_CALL in five rounds")


def _events(captured: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [event for event in captured if event.get("event") == _EVENT]


# ── The detector ─────────────────────────────────────────────────────────────────────────


class TestIsOnlyToolCallMarkup:
    @pytest.mark.parametrize(
        "content",
        [
            _BROKEN,
            f"  \n{_BROKEN}\n ",
            f"{_BROKEN}\n{_BROKEN}",
            "<tool_call>service_health_skill_load",
            f"{_BROKEN}<tool_call>name",
            "<tool_call></tool_call>",
            "<tool_call>",
            # A call that was cut or left open: a start of JSON, of the Qwen form, or a name.
            '<tool_call>{"name": "web_search", "arguments": {"query": "x',
            '<tool_call>web_search\n{"query": "x"',
            "<tool_call><function=web_search>\n<parameter=query>",
            _GLM_CUT_CALL,
            "<tool_call>web_search</tool_cal",
            "<tool_call><function",
            "<tool_call></tool_c",
            '<tool_call>web_search(query="x"',
            "<tool_call>web_search <arg_key>query",
        ],
    )
    def test_markup_alone_is_a_broken_call(self, content: str) -> None:
        assert is_only_tool_call_markup(content) is True

    @pytest.mark.parametrize(
        "content",
        [
            "",
            "   ",
            "The answer is 4.",
            f"I will check. {_BROKEN}",
            f"{_BROKEN} Done.",
            f"{_BROKEN}\nand then some words\n{_BROKEN}",
            "Models may write `<tool_call>name</tool_call>` as text. That is not a call.",
            "```\n<tool_call>name</tool_call>\n```",
            # An unclosed tag with an answer behind it is an answer.
            "<tool_call>web_search\n\nBoth services are healthy. Nothing failed.",
            "<tool_call>web_search: both services are healthy.",
            "<tool_call>Services (all of them) are healthy.",
            f"{_BROKEN}<tool_call>no end tag",
        ],
    )
    def test_text_around_a_block_is_an_answer(self, content: str) -> None:
        assert is_only_tool_call_markup(content) is False


def test_the_adapter_returns_the_reply_of_the_trace_as_content_with_no_call() -> None:
    """The bug at its source: the parser reads no call, so the text would become the answer."""
    adapted = adapt_chat_completions_response(
        {
            "choices": [{"message": {"content": _BROKEN}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 8, "total_tokens": 9},
        }
    )

    assert adapted["tool_calls"] == []
    assert is_only_tool_call_markup(adapted["content"]) is True


# ── AC-1 — one more call with a note, and the second reply is the answer ──────────────────


class TestPrimaryReturnsToTheModelOnce:
    @pytest.mark.asyncio
    async def test_ac1_the_second_reply_is_the_answer_and_the_markup_is_never_shown(self) -> None:
        ctx = _ctx()
        _with_helper_reports(ctx)
        client = _client(_response(_BROKEN), _response(_ANSWER))

        state = await _run_turn(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert client.respond.await_count == 2
        assert ctx.final_reply == _ANSWER
        assert "tool_call" not in (ctx.final_reply or "")
        assert ctx.error is None

    @pytest.mark.asyncio
    async def test_ac1_the_second_call_carries_the_note_and_not_the_broken_reply(self) -> None:
        ctx = _ctx()
        client = _client(_response(_BROKEN), _response(_ANSWER))

        await _run_turn(ctx, client)

        second_messages = client.respond.await_args_list[1].kwargs["messages"]
        assert _rides_on_the_last_tool_result(second_messages)
        assert all(_BROKEN not in str(m.get("content")) for m in second_messages)
        assert all(_BROKEN not in str(m.get("content")) for m in ctx.messages)
        assert ctx.broken_tool_call_retries == 1

    @pytest.mark.asyncio
    async def test_a_cut_call_in_the_native_form_of_the_model_returns_to_the_model(self) -> None:
        """An unclosed call in the GLM form is a broken call, not an answer."""
        ctx = _ctx()
        client = _client(_response(_GLM_CUT_CALL), _response(_ANSWER))

        state = await _run_turn(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert client.respond.await_count == 2
        assert ctx.final_reply == _ANSWER
        assert all("arg_key" not in str(m.get("content")) for m in ctx.messages)

    @pytest.mark.asyncio
    async def test_a_second_tool_call_form_after_the_note_still_runs_as_a_tool_call(self) -> None:
        """The retry path does not block a real tool call."""
        ctx = _ctx()
        real_call = [{"id": "c1", "name": "web_search", "arguments": '{"query": "x"}'}]
        client = _client(_response(_BROKEN), _response("", real_call))

        state = await _run_turn(ctx, client)

        assert state is TaskState.TOOL_EXECUTION


# ── AC-2 — two broken replies in a row fail the turn ──────────────────────────────────────


class TestPrimaryFailsOnTheSecondBrokenReply:
    @pytest.mark.asyncio
    async def test_ac2_the_turn_fails_and_the_reply_holds_the_helper_reports(self) -> None:
        ctx = _ctx()
        _with_helper_reports(ctx)
        client = _client(_response(_BROKEN), _response(_BROKEN))

        state = await _run_turn(ctx, client)

        assert state is TaskState.FAILED
        assert client.respond.await_count == 2
        assert ctx.classified_error is not None
        assert ctx.classified_error.category == "broken_tool_call"
        assert "broken tool call" in ctx.classified_error.reason
        assert "two times" not in ctx.classified_error.reason
        assert ctx.final_reply is not None
        assert "GATEWAY-REPORT" in ctx.final_reply
        assert "STORES-REPORT" in ctx.final_reply
        assert _BROKEN not in ctx.final_reply
        assert all(_BROKEN not in str(m.get("content")) for m in ctx.messages)

    @pytest.mark.asyncio
    async def test_ac2_helper_reports_stay_when_the_primary_also_ran_tools(self) -> None:
        ctx = _ctx()
        _with_helper_reports(ctx)
        ctx.tool_results = [{"tool_name": "web_search", "success": True}]
        client = _client(_response(_BROKEN), _response(_BROKEN))

        await _run_turn(ctx, client)

        assert ctx.final_reply is not None
        assert "web_search: success" in ctx.final_reply
        assert "GATEWAY-REPORT" in ctx.final_reply

    @pytest.mark.asyncio
    async def test_ac2_the_registry_and_the_capture_see_a_failed_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = _ctx()
        _with_helper_reports(ctx)
        client = _client(_response(_BROKEN), _response(_BROKEN))

        async def fake_execute_task(ctx_in: ExecutionContext, _sm: object) -> ExecutionContext:
            ctx_in.state = await _run_turn(ctx_in, client)
            return ctx_in

        async def no_emit(_ctx: ExecutionContext, _classified: object) -> None:
            return None

        monkeypatch.setattr(ex, "execute_task", fake_execute_task)
        monkeypatch.setattr(ex, "_emit_classified_error", no_emit)
        written: list[Any] = []
        with patch("personal_agent.captains_log.capture.write_capture", side_effect=written.append):
            result = await ex.execute_task_safe(ctx, session_manager=None)  # type: ignore[arg-type]

        assert result["error_category"] == "broken_tool_call"
        assert "GATEWAY-REPORT" in result["reply"]
        assert len(written) == 1
        assert written[0].outcome == "failed"

    @pytest.mark.asyncio
    async def test_a_broken_reply_after_a_good_round_is_still_the_first_one(self) -> None:
        """The counter counts broken replies, not rounds: a tool round in between does not reset it."""
        ctx = _ctx()
        ctx.broken_tool_call_retries = 1

        state = await _step(ctx, _client(_response(_BROKEN)))

        assert state is TaskState.FAILED

    @pytest.mark.asyncio
    async def test_the_length_stop_counter_is_independent(self) -> None:
        ctx = _ctx()
        ctx.length_stop_retries = 1

        state = await _step(ctx, _client(_response(_BROKEN)))

        assert state is TaskState.LLM_CALL
        assert ctx.broken_tool_call_retries == 1


# ── AC-3 — an answer that mentions the tag stays an answer ────────────────────────────────


class TestAnAnswerThatQuotesTheTagIsUnchanged:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content",
        [
            "A model that writes `<tool_call>name</tool_call>` as text has a parser fault.",
            f"I tried a call and got this back: {_BROKEN}. I will answer without it.",
            f"{_BROKEN} is the form that the model wrote.",
            "<tool_call>web_search\n\nBoth services are healthy. The helpers found no fault.",
        ],
    )
    async def test_ac3_no_second_call_and_the_text_is_the_answer(self, content: str) -> None:
        ctx = _ctx()
        client = _client(_response(content))

        state = await _run_turn(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert client.respond.await_count == 1
        assert ctx.final_reply == content
        assert ctx.broken_tool_call_retries == 0


# ── AC-4 — one log event per broken reply ─────────────────────────────────────────────────


class TestOneEventPerBrokenReply:
    @pytest.mark.asyncio
    async def test_ac4_each_broken_reply_logs_the_model_and_the_provider(self) -> None:
        ctx = _ctx()
        client = _client(_response(_BROKEN), _response(_BROKEN))

        with structlog.testing.capture_logs() as captured:
            await _run_turn(ctx, client)

        events = _events(captured)
        assert [e["attempt"] for e in events] == [1, 2]
        for event in events:
            assert event["deployment"] and event["deployment"] == ctx.answering_model_key
            assert event["provider"] == _PROVIDER
            assert event["model_role"] == "primary"
            assert event["content_length"] == len(_BROKEN)
            assert event["trace_id"] == "trace-fre1801"
            assert event["log_level"] == "warning"
            assert "service_health_skill_load" not in str(event)

    @pytest.mark.asyncio
    async def test_ac4_a_normal_answer_logs_nothing(self) -> None:
        with structlog.testing.capture_logs() as captured:
            await _run_turn(_ctx(), _client(_response(_ANSWER)))

        assert _events(captured) == []


# ── A forced last answer (tool limit, spend stop, declined compression) ───────────────────

_LIMIT_MESSAGE = "You have reached the tool call limit"


def _forced_ctx() -> ExecutionContext:
    """A turn over its tool limit, as the gate leaves it, and the last answer is forced.

    The gate fires after the model wrote its calls and before they run (FRE-1865). So the tail
    is an assistant message with calls that no result answers, and the gate answers them.
    """
    ctx = _ctx()
    ctx.messages.extend(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "web_search", "arguments": "{}"},
                    }
                ],
            },
        ]
    )
    ex._answer_pending_calls_at_limit(ctx, limit="tool call limit")
    _with_helper_reports(ctx)
    ctx.force_synthesis_from_limit = True
    return ctx


def _forced_client(dialect: Dialect, *responses: dict[str, Any]) -> MagicMock:
    client = _client(*responses)
    client.dialect_for_role.return_value = dialect
    return client


@pytest.mark.parametrize("dialect", [Dialect.LLAMACPP_QWEN, Dialect.SCALEWAY])
class TestForcedLastAnswer:
    """A broken forced answer gets one more forced answer, never the tools back."""

    @pytest.mark.asyncio
    async def test_the_retry_withdraws_the_tools_as_the_first_call_did(
        self, dialect: Dialect
    ) -> None:
        ctx = _forced_ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER))

        state = await _run_turn(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert ctx.final_reply == _ANSWER
        first, second = (call.kwargs for call in client.respond.await_args_list)
        assert second["tools"] == first["tools"]
        assert second["tool_choice"] == first["tool_choice"]
        assert first["tool_choice"] == ("none" if first["tools"] else None)

    @pytest.mark.asyncio
    async def test_the_retry_carries_the_one_note_and_the_limit_stands_once(
        self, dialect: Dialect
    ) -> None:
        ctx = _forced_ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER))

        await _run_turn(ctx, client)

        first_messages, second_messages = (
            call.kwargs["messages"] for call in client.respond.await_args_list
        )
        assert sum(_LIMIT_MESSAGE in str(m.get("content")) for m in first_messages) == 1
        assert sum(_LIMIT_MESSAGE in str(m.get("content")) for m in second_messages) == 1
        assert _rides_on_the_last_tool_result(second_messages)
        assert all(_BROKEN not in str(m.get("content")) for m in second_messages)

    @pytest.mark.asyncio
    async def test_two_broken_forced_answers_fail_the_turn_with_the_helper_reports(
        self, dialect: Dialect
    ) -> None:
        ctx = _forced_ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_BROKEN))

        state = await _run_turn(ctx, client)

        assert state is TaskState.FAILED
        assert client.respond.await_count == 2
        assert ctx.classified_error is not None
        assert ctx.classified_error.category == "broken_tool_call"
        assert ctx.final_reply is not None
        assert "GATEWAY-REPORT" in ctx.final_reply
        first, second = (call.kwargs for call in client.respond.await_args_list)
        assert second["tools"] == first["tools"]
        assert second["tool_choice"] == first["tool_choice"]

    @pytest.mark.asyncio
    async def test_a_plain_broken_reply_keeps_the_tools_in_its_retry(
        self, dialect: Dialect
    ) -> None:
        ctx = _ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER))

        await _run_turn(ctx, client)

        first, second = (call.kwargs for call in client.respond.await_args_list)
        assert first["tool_choice"] is None
        assert second["tool_choice"] is None
        assert second["tools"] == [_TOOL_DEF]
        assert _rides_on_the_last_tool_result(second["messages"])

    @pytest.mark.asyncio
    async def test_a_normal_pass_after_the_forced_retry_offers_the_tools_again(
        self, dialect: Dialect
    ) -> None:
        """The seeded negative: the forcing lasts one call.

        It starts from the forced context, runs the broken forced answer and its forced retry,
        then one more normal step on the same context. Without the reset of
        ``ctx.force_synthesis_retry`` the third call would withdraw the tools too.
        """
        ctx = _forced_ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER), _response(_ANSWER))

        assert await _step(ctx, client) is TaskState.LLM_CALL
        assert ctx.force_synthesis_retry is True
        assert await _step(ctx, client) is TaskState.SYNTHESIS
        await _step(ctx, client)

        first, second, third = (call.kwargs for call in client.respond.await_args_list)
        assert second["tools"] == first["tools"]
        assert second["tool_choice"] == first["tool_choice"]
        assert third["tools"] == [_TOOL_DEF]
        assert third["tool_choice"] is None


class TestCompactionRunsOnceAndAsksNothing:
    """FRE-1863: the compaction raises no card, and the forced retry does not compact again."""

    @staticmethod
    @contextmanager
    def _compaction() -> Iterator[tuple[AsyncMock, AsyncMock]]:
        pause = AsyncMock(return_value="stop_here")
        # A real TurnCompaction: a stand-in of another shape would raise in the executor, and the
        # executor's broad handler would hide it. The target is patched out of reach, so that
        # the unchanged list counts as a compaction that made room.
        compact = AsyncMock(
            side_effect=lambda messages, **_: TurnCompaction(
                messages, MagicMock(middle_tokens_in=0), request_index=0, summarised=False
            )
        )
        with (
            patch.object(ex, "_COMPACTION_TARGET_RATIO", 1e9),
            patch.object(ex, "_maybe_pause_for_constraint", new=pause),
            patch(
                "personal_agent.orchestrator.within_session_compression.needs_hard_compression",
                return_value=True,
            ),
            patch(
                "personal_agent.orchestrator.within_session_compression.compact_turn_in_place",
                new=compact,
            ),
        ):
            yield pause, compact

    @pytest.mark.asyncio
    async def test_the_forced_retry_does_not_compact_again_and_the_limit_stands_once(self) -> None:
        ctx = _forced_ctx()
        client = _forced_client(Dialect.LLAMACPP_QWEN, _response(_BROKEN), _response(_ANSWER))

        with self._compaction() as (pause, compact):
            state = await _run_turn(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert ctx.final_reply == _ANSWER
        assert pause.await_count == 0
        assert compact.await_count == 1
        assert ctx.compaction_gave_up is False  # no hidden error in the compaction path
        messages = client.respond.await_args_list[1].kwargs["messages"]
        assert sum(_LIMIT_MESSAGE in str(m.get("content")) for m in messages) == 1

    @pytest.mark.asyncio
    async def test_a_normal_call_compacts_without_a_question(self) -> None:
        ctx = _ctx()
        client = _forced_client(Dialect.LLAMACPP_QWEN, _response(_BROKEN), _response(_ANSWER))

        with self._compaction() as (pause, compact):
            await _run_turn(ctx, client)

        assert pause.await_count == 0
        # Both calls of the turn are over the (patched) trigger; each compacts. The old code
        # asked on each of them.
        assert compact.await_count == 2
        assert ctx.compaction_gave_up is False  # no hidden error in the compaction path


# ── The grounding cite-only retry (ADR-0151 D3) ───────────────────────────────────────────


async def _order_cite_retry(ctx: ExecutionContext) -> TaskState:
    """Run the real ``step_synthesis`` with a verdict that orders the cite-only retry."""
    decision = SimpleNamespace(
        decision=TurnDecision.RETRY_CITE_ONLY, attempt=1, max_attempts=2, blocking_outcomes=[]
    )
    session_manager = AsyncMock()
    session_manager.update_session = lambda *a, **k: None
    with (
        patch.object(
            ex,
            "settings",
            new=MagicMock(
                grounding_verification_mode="enforce", grounding_max_generation_attempts=2
            ),
        ),
        patch.object(ex, "_verify_grounding", new=AsyncMock(return_value=MagicMock())),
        patch.object(ex, "_record_grounding", new=MagicMock()),
        patch.object(ex, "_unsourced_assertion_disclosure", new=MagicMock(return_value=None)),
        patch.object(ex, "decide", new=MagicMock(return_value=decision)),
        patch.object(ex, "build_retry_directive", new=MagicMock(return_value=_CITE_DIRECTIVE)),
    ):
        return await ex.step_synthesis(ctx, session_manager, AsyncMock())


class TestCiteOnlyRetry:
    async def _after_the_first_answer(self) -> ExecutionContext:
        """What the real ``step_synthesis`` leaves when it orders a cite-only retry."""
        ctx = _ctx()
        ctx.messages.append({"role": "assistant", "content": _ANSWER})
        ctx.final_reply = _ANSWER
        assert await _order_cite_retry(ctx) is TaskState.LLM_CALL
        assert ctx.final_reply is None
        assert ctx.grounding_retry_pending is True
        return ctx

    @pytest.mark.asyncio
    async def test_a_broken_retry_keeps_the_answer_that_already_exists(self) -> None:
        ctx = await self._after_the_first_answer()
        client = _client(_response(_BROKEN))

        state = await _step(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert client.respond.await_count == 1
        assert ctx.final_reply == _ANSWER
        assert ctx.error is None
        assert ctx.broken_tool_call_retries == 0
        assert all(_BROKEN not in str(m.get("content")) for m in ctx.messages)

    @pytest.mark.asyncio
    async def test_a_broken_retry_keeps_the_reasoning_answer_of_this_turn_not_an_earlier_turn(
        self,
    ) -> None:
        """The first answer came from the reasoning channel, so its history content is empty."""
        ctx = _ctx()
        ctx.messages = [
            {"role": "user", "content": "an earlier question"},
            {"role": "assistant", "content": _EARLIER_TURN_ANSWER},
            *ctx.messages,
        ]
        first = {**_response(""), "reasoning_trace": _REASONING_ANSWER}
        assert await _step(ctx, _client(first)) is TaskState.SYNTHESIS
        assert ctx.final_reply == _REASONING_ANSWER
        assert ctx.messages[-1]["content"] == ""
        assert await _order_cite_retry(ctx) is TaskState.LLM_CALL
        client = _client(_response(_BROKEN))

        state = await _step(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert ctx.final_reply == _REASONING_ANSWER
        assert _EARLIER_TURN_ANSWER not in (ctx.final_reply or "")

    @pytest.mark.asyncio
    async def test_a_broken_retry_still_logs_its_event(self) -> None:
        ctx = await self._after_the_first_answer()

        with structlog.testing.capture_logs() as captured:
            await _step(ctx, _client(_response(_BROKEN)))

        (event,) = _events(captured)
        assert event["cite_only_retry"] is True
        assert event["deployment"] and event["deployment"] == ctx.answering_model_key

    @pytest.mark.asyncio
    async def test_a_broken_retry_with_no_earlier_answer_fails_the_turn(self) -> None:
        ctx = _ctx()
        ctx.messages.append({"role": "user", "content": _CITE_DIRECTIVE})
        ctx.grounding_retry_pending = True
        _with_helper_reports(ctx)

        state = await _step(ctx, _client(_response(_BROKEN)))

        assert state is TaskState.FAILED
        assert ctx.final_reply is not None
        assert "GATEWAY-REPORT" in ctx.final_reply


# ── The helper loop ───────────────────────────────────────────────────────────────────────


def _helper_spec(*, tools: list[str] | None) -> SubAgentSpec:
    return SubAgentSpec(
        task="check the gateway",
        context=[{"role": "user", "content": "check the gateway"}],
        max_tokens=1024,
        timeout_seconds=30.0,
        tools=tools or [],
    )


def _helper_client(*responses: dict[str, Any] | Exception) -> AsyncMock:
    client = AsyncMock()
    client.provider = _PROVIDER
    client.model_key = _DEPLOYMENT
    client.respond = AsyncMock(side_effect=list(responses))
    return client


class TestHelperLoop:
    @pytest.mark.asyncio
    async def test_a_broken_reply_then_a_good_one_is_a_report(self) -> None:
        client = _helper_client(_response(_BROKEN), _response("GATEWAY-REPORT: all routes answer."))

        with structlog.testing.capture_logs() as captured:
            result = await run_sub_agent(
                spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
            )

        assert result.success is True
        assert result.report_kind == "synthesized"
        assert "GATEWAY-REPORT" in result.summary
        assert _BROKEN not in result.summary
        assert client.respond.await_count == 2
        second_messages = client.respond.await_args_list[1].kwargs["messages"]
        assert second_messages[-1] == {"role": "user", "content": BROKEN_TOOL_CALL_NOTE}
        assert all(_BROKEN not in str(m.get("content")) for m in second_messages)
        (event,) = _events(captured)
        assert event["deployment"] == _DEPLOYMENT
        assert event["provider"] == _PROVIDER
        assert event["attempt"] == 1
        assert event["worker"] == "sub_agent"

    @pytest.mark.asyncio
    async def test_two_broken_replies_end_the_worker_as_a_failed_landing(self) -> None:
        client = _helper_client(_response(_BROKEN), _response(_BROKEN))

        with structlog.testing.capture_logs() as captured:
            result = await run_sub_agent(
                spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
            )

        assert result.success is False
        assert result.report_kind == "ledger"
        assert "broken tool call two times" in result.summary
        assert _BROKEN not in result.summary
        assert client.respond.await_count == 2
        assert [e["attempt"] for e in _events(captured)] == [1, 2]

    @pytest.mark.asyncio
    async def test_a_worker_with_no_tools_gets_no_second_call(self) -> None:
        """Its hard deadline is sized for one call."""
        client = _helper_client(_response(_BROKEN), _response("never reached"))

        result = await run_sub_agent(spec=_helper_spec(tools=None), llm_client=client, trace_id="t")

        assert result.success is False
        assert result.report_kind == "ledger"
        assert client.respond.await_count == 1
        assert "this worker has no tools" in result.summary
        assert "two times" not in result.summary

    @pytest.mark.asyncio
    async def test_a_helper_answer_that_quotes_the_tag_is_a_report(self) -> None:
        text = f"The model wrote {_BROKEN} and that call did not run."
        client = _helper_client(_response(text))

        result = await run_sub_agent(
            spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
        )

        assert result.success is True
        assert result.summary == text
        assert client.respond.await_count == 1


class TestHelperLanding:
    """The helper's last call has no tools and no second attempt. Its broken reply is no report."""

    @pytest.mark.asyncio
    async def test_a_broken_landing_is_a_failed_landing_and_makes_no_second_call(self) -> None:
        client = _helper_client(LLMTimeout("round timed out"), _response(_BROKEN), _response("x"))

        with structlog.testing.capture_logs() as captured:
            result = await run_sub_agent(
                spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
            )

        assert result.success is False
        assert result.report_kind == "ledger"
        assert _BROKEN not in result.summary
        assert "broken tool call" in result.summary
        assert client.respond.await_count == 2
        (event,) = _events(captured)
        assert event["worker"] == "sub_agent"
        assert event["provider"] == _PROVIDER

    @pytest.mark.asyncio
    async def test_a_landing_that_quotes_the_tag_is_a_report(self) -> None:
        text = f"The model wrote {_BROKEN} and that call did not run."
        client = _helper_client(LLMTimeout("round timed out"), _response(text))

        result = await run_sub_agent(
            spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
        )

        assert result.report_kind == "synthesized"
        assert result.summary == text


class TestHelperNoteBeforeALanding:
    """One note for every case: it is true with tools and without. A landing keeps its own say."""

    @pytest.mark.asyncio
    async def test_a_landing_after_the_note_ends_on_its_own_no_tools_instruction(self) -> None:
        client = _helper_client(_response(_BROKEN), _response("GATEWAY-REPORT: all routes answer."))

        with patch("personal_agent.orchestrator.sub_agent.rounds_for_turn", return_value=1):
            result = await run_sub_agent(
                spec=_helper_spec(tools=["web_search"]), llm_client=client, trace_id="t"
            )

        assert result.report_kind == "synthesized"
        assert client.respond.await_count == 2
        landing_messages = client.respond.await_args_list[1].kwargs["messages"]
        assert landing_messages.count(_NOTE_MESSAGE) == 1
        assert all(_BROKEN not in str(m.get("content")) for m in landing_messages)
        assert landing_messages[-1]["role"] == "user"
        assert "Do NOT call any more tools" in landing_messages[-1]["content"]
