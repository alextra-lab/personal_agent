"""A reply that is only a broken tool call is not an answer (FRE-1801).

On 2026-12-03 a main model answered with ``<tool_call>service_health_skill_load</tool_call>``
as its whole content, with no structured tool call. No parser reads that form, so the gateway
stored the text as the answer and marked the turn ``completed``, and two helper reports were lost.

The main-model tests drive the real ``step_llm_call`` with a fake client, round after round, the
way the driver loop does. The helper tests drive the real ``run_sub_agent``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog.testing

import personal_agent.orchestrator.executor as ex
from personal_agent.governance.models import Mode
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
from personal_agent.telemetry.trace import TraceContext

_BROKEN = "<tool_call>service_health_skill_load</tool_call>"
_ANSWER = "The services are healthy. Both helpers found no fault."
_DEPLOYMENT = "glm-5.3-scaleway"
_PROVIDER = "scaleway"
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
            f"{_BROKEN}<tool_call>no end tag",
            "<tool_call></tool_call>",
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
        assert second_messages[-1] == {"role": "user", "content": BROKEN_TOOL_CALL_NOTE}
        assert all(_BROKEN not in str(m.get("content")) for m in second_messages)
        assert all(_BROKEN not in str(m.get("content")) for m in ctx.messages)
        assert ctx.broken_tool_call_retries == 1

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
        assert "broken tool call two times" in ctx.classified_error.reason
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
    """A turn over its tool limit: one tool round is in history and the last answer is forced."""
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
            {"role": "tool", "tool_call_id": "c1", "name": "web_search", "content": "result"},
        ]
    )
    _with_helper_reports(ctx)
    ctx.force_synthesis_from_limit = True
    return ctx


def _forced_client(dialect: Dialect, *responses: dict[str, Any]) -> MagicMock:
    client = _client(*responses)
    client.dialect_for_role.return_value = dialect
    return client


def _offers_a_tool(messages: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        "tool list" in str(m.get("content")) or "call a tool" in str(m.get("content"))
        for m in messages
        if m.get("role") == "user"
    )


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
    async def test_no_message_of_the_retry_offers_a_tool_and_the_limit_stands_once(
        self, dialect: Dialect
    ) -> None:
        ctx = _forced_ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER))

        await _run_turn(ctx, client)

        first_messages, second_messages = (
            call.kwargs["messages"] for call in client.respond.await_args_list
        )
        assert not _offers_a_tool(second_messages)
        assert sum(_LIMIT_MESSAGE in str(m.get("content")) for m in first_messages) == 1
        assert sum(_LIMIT_MESSAGE in str(m.get("content")) for m in second_messages) == 1
        assert second_messages[-1]["role"] == "user"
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
    async def test_a_normal_pass_after_the_forced_retry_offers_the_tools_again(
        self, dialect: Dialect
    ) -> None:
        """The seeded negative: the forcing lasts one call, and a plain broken reply keeps tools."""
        ctx = _ctx()
        client = _forced_client(dialect, _response(_BROKEN), _response(_ANSWER))

        await _run_turn(ctx, client)

        first, second = (call.kwargs for call in client.respond.await_args_list)
        assert first["tool_choice"] is None
        assert second["tool_choice"] is None
        assert second["tools"] == [_TOOL_DEF]
        assert _offers_a_tool(second["messages"])


# ── The grounding cite-only retry (ADR-0151 D3) ───────────────────────────────────────────


class TestCiteOnlyRetry:
    def _after_the_first_answer(self) -> ExecutionContext:
        """What ``step_synthesis`` leaves when it orders a cite-only retry."""
        ctx = _ctx()
        ctx.messages.append({"role": "assistant", "content": _ANSWER})
        ctx.messages.append({"role": "user", "content": "Cite each statement."})
        ctx.grounding_attempts = 1
        ctx.grounding_retry_pending = True
        ctx.final_reply = None
        return ctx

    @pytest.mark.asyncio
    async def test_a_broken_retry_keeps_the_answer_that_already_exists(self) -> None:
        ctx = self._after_the_first_answer()
        client = _client(_response(_BROKEN))

        state = await _step(ctx, client)

        assert state is TaskState.SYNTHESIS
        assert client.respond.await_count == 1
        assert ctx.final_reply == _ANSWER
        assert ctx.error is None
        assert ctx.broken_tool_call_retries == 0
        assert all(_BROKEN not in str(m.get("content")) for m in ctx.messages)

    @pytest.mark.asyncio
    async def test_a_broken_retry_still_logs_its_event(self) -> None:
        ctx = self._after_the_first_answer()

        with structlog.testing.capture_logs() as captured:
            await _step(ctx, _client(_response(_BROKEN)))

        (event,) = _events(captured)
        assert event["cite_only_retry"] is True
        assert event["deployment"] and event["deployment"] == ctx.answering_model_key

    @pytest.mark.asyncio
    async def test_a_broken_retry_with_no_earlier_answer_fails_the_turn(self) -> None:
        ctx = self._after_the_first_answer()
        ctx.messages = [{"role": "user", "content": "Cite each statement."}]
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
