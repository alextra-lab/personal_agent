# ruff: noqa: D102
"""The broker's model route (ADR-0159 D5.1, D5.6-D5.11; FRE-1683 AC-2, AC-4)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
import pytest_asyncio

from personal_agent.config import load_model_config
from personal_agent.cost_gate.policy import BudgetConfigError
from personal_agent.cost_gate.types import BudgetDenied
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.dispatch import ModelRequest
from personal_agent.dev_broker.ledger import (
    Cancelled,
    CostUnknown,
    Failed,
    GateDenied,
    ProviderError,
    Refusal,
    Settled,
    TimedOut,
)
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app, failure_outcome
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client.concurrency import InferenceSlotTimeout
from personal_agent.llm_client.types import LLMClientError, LLMResponse
from personal_agent.telemetry.trace import TraceContext

from .fakes import FakeClock, FakeDispatcher, FakeLedger, llm_response

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_MODEL = "deepseek-v4.1-flash-scaleway"
_NOON = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
_MESSAGES = [{"role": "user", "content": "build a page"}]


class _Setup:
    def __init__(
        self,
        config: BrokerConfig | None = None,
        dispatcher: FakeDispatcher | None = None,
        model_key: str = _MODEL,
    ):
        self.config = config or load_broker_config()
        self.ledger = FakeLedger(hash_token(_TOKEN), model_key)
        self.dispatcher = dispatcher or FakeDispatcher()
        self.clock = FakeClock(_NOON)
        self.route = ModelRoute(
            config=self.config,
            ledger=self.ledger,
            dispatcher=self.dispatcher,
            catalog=load_model_config().models,
            clock=self.clock,
        )


@pytest_asyncio.fixture
async def setup() -> AsyncIterator[_Setup]:
    yield _Setup()


async def _post(
    setup: _Setup, body: dict[str, Any] | bytes, *, token: str | None = _TOKEN
) -> httpx.Response:
    app = build_model_app(setup.route)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://broker"
    ) as client:
        return await client.post(
            "/v1/chat/completions",
            content=content,
            headers={**headers, "Content-Type": "application/json"},
        )


def _body(**extra: Any) -> dict[str, Any]:
    return {"model": _MODEL, "messages": _MESSAGES, **extra}


class TestAuthentication:
    async def test_no_token_is_401(self, setup: _Setup) -> None:
        response = await _post(setup, _body(), token=None)
        assert response.status_code == 401
        assert setup.dispatcher.calls == []

    async def test_unknown_token_is_401(self, setup: _Setup) -> None:
        response = await _post(setup, _body(), token="forged")
        assert response.status_code == 401
        assert setup.ledger.reserved == []

    async def test_another_model_is_403(self, setup: _Setup) -> None:
        response = await _post(setup, {**_body(), "model": "glm-5.3-scaleway"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "wrong_model"

    async def test_a_model_outside_the_config_is_403(self, setup: _Setup) -> None:
        response = await _post(setup, {**_body(), "model": "qwen3.8-27b"})
        assert response.status_code == 403
        assert setup.ledger.reserved == []


class TestRequestValidation:
    async def test_a_body_over_the_limit_is_413(self) -> None:
        setup = _Setup(load_broker_config().model_copy(update={"max_request_bytes": 64}))
        response = await _post(setup, _body(padding="x" * 200))
        assert response.status_code == 413
        assert setup.ledger.reserved == []

    async def test_a_body_that_is_not_json_is_400(self, setup: _Setup) -> None:
        response = await _post(setup, b"not json")
        assert response.status_code == 400

    @pytest.mark.parametrize("literal", ["1" + "0" * 400, "1e999"])
    async def test_an_unusable_temperature_is_400_before_any_reserve(
        self, setup: _Setup, literal: str
    ) -> None:
        """A value that fails to convert must fail before the reserve, never after it."""
        raw = json.dumps(_body())[:-1] + f', "temperature": {literal}}}'
        response = await _post(setup, raw.encode())
        assert response.status_code == 400
        assert setup.ledger.reserved == []
        assert setup.ledger.settled == []

    async def test_messages_must_be_a_list(self, setup: _Setup) -> None:
        response = await _post(setup, {"model": _MODEL, "messages": "hi"})
        assert response.status_code == 400


class TestWorstCase:
    async def test_the_reservation_is_the_byte_bound_and_the_clamp_at_list_price(
        self, setup: _Setup
    ) -> None:
        tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
        await _post(setup, _body(tools=tools, max_tokens=500))

        entry = load_model_config().models[_MODEL]
        payload = json.dumps({"messages": _MESSAGES, "tools": tools}, ensure_ascii=False)
        bound = len(payload.encode("utf-8")) + setup.config.prompt_overhead_tokens
        expected = (
            Decimal(bound) * Decimal(str(entry.input_cost_per_token))
            + Decimal(500) * Decimal(str(entry.output_cost_per_token))
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)
        amount, prompt_bound, max_out, _ = setup.ledger.reserved[0]
        assert (amount, prompt_bound, max_out) == (expected, bound, 500)

    @pytest.mark.parametrize(
        ("requested", "clamped"),
        [
            ({}, 8192),
            ({"max_tokens": 100}, 100),
            ({"max_tokens": 100_000}, 8192),
            ({"max_completion_tokens": 300}, 300),
            ({"max_tokens": -5}, 8192),
        ],
    )
    async def test_output_tokens_are_clamped(
        self, setup: _Setup, requested: dict[str, int], clamped: int
    ) -> None:
        await _post(setup, _body(**requested))
        request, _ = setup.dispatcher.calls[0]
        assert request.max_tokens == clamped
        assert setup.ledger.reserved[0][2] == clamped


class TestDispatch:
    async def test_a_call_settles_at_the_reported_cost(self, setup: _Setup) -> None:
        response = await _post(setup, _body(temperature=0.2, top_k=9))

        assert response.status_code == 200
        data = response.json()
        assert data["object"] == "chat.completion"
        assert data["model"] == _MODEL
        assert data["choices"][0]["message"] == {"role": "assistant", "content": "hello"}
        assert data["choices"][0]["finish_reason"] == "stop"
        assert data["usage"] == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
        [(_, outcome)] = setup.ledger.settled
        assert outcome == Settled(Decimal("0.0004"), 12, 5)

    async def test_the_call_runs_under_the_jobs_trace_and_session(self, setup: _Setup) -> None:
        await _post(setup, _body())
        request, trace_ctx = setup.dispatcher.calls[0]
        assert request.model_key == _MODEL
        assert trace_ctx.trace_id == setup.ledger.grant.trace_id.hex
        assert trace_ctx.session_id == str(setup.ledger.grant.session_id)

    async def test_only_the_known_fields_are_forwarded(self, setup: _Setup) -> None:
        await _post(setup, _body(temperature=0.2, top_k=9, tool_choice="auto"))
        request, _ = setup.dispatcher.calls[0]
        assert request == ModelRequest(
            model_key=_MODEL,
            messages=tuple(_MESSAGES),
            tools=None,
            tool_choice="auto",
            temperature=0.2,
            max_tokens=8192,
        )

    async def test_tool_calls_are_returned_in_openai_shape(self) -> None:
        call = {"id": "call_1", "name": "write", "arguments": '{"path": "a"}'}

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(content="", tool_calls=[call], finish_reason="tool_calls")

        setup = _Setup(dispatcher=FakeDispatcher(handler))
        data = (await _post(setup, _body())).json()

        message = data["choices"][0]["message"]
        assert message["content"] is None
        assert message["tool_calls"] == [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "write", "arguments": '{"path": "a"}'},
            }
        ]
        assert data["choices"][0]["finish_reason"] == "tool_calls"

    async def test_tool_calls_with_stop_report_tool_calls(self) -> None:
        call = {"id": "c1", "name": "write", "arguments": "{}"}

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(content="", tool_calls=[call], finish_reason="stop")

        setup = _Setup(dispatcher=FakeDispatcher(handler))
        data = (await _post(setup, _body())).json()
        assert data["choices"][0]["finish_reason"] == "tool_calls"

    @pytest.mark.parametrize(
        "response",
        [
            llm_response(usage={}),
            llm_response(usage={"prompt_tokens": 3}),
            llm_response(cost_usd=0.0),
        ],
    )
    async def test_a_call_without_a_cost_keeps_the_worst_case(self, response: LLMResponse) -> None:
        """AC-2: missing usage settles as CostUnknown, which keeps the worst case."""

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return response

        setup = _Setup(dispatcher=FakeDispatcher(handler))
        assert (await _post(setup, _body())).status_code == 200
        assert [outcome for _, outcome in setup.ledger.settled] == [CostUnknown()]

    async def test_a_refusal_at_the_cap_is_403_and_never_dispatches(self, setup: _Setup) -> None:
        setup.ledger.refuse_reserve = Refusal("cap_reached")
        response = await _post(setup, _body())
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "cap_reached"
        assert setup.dispatcher.calls == []


class TestFailures:
    async def test_a_call_past_the_limit_is_ended_and_kept_at_the_worst_case(self) -> None:
        async def hang(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        config = load_broker_config().model_copy(update={"call_timeout_seconds": 0.05})
        setup = _Setup(config, FakeDispatcher(hang))

        response = await _post(setup, _body())

        assert response.status_code == 504
        assert [outcome for _, outcome in setup.ledger.settled] == [TimedOut()]

    async def test_a_cost_gate_denial_releases_the_reservation(self) -> None:
        async def deny(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise BudgetDenied(
                role="_total",
                time_window="weekly",
                current_spend=Decimal("10"),
                cap=Decimal("10"),
                window_resets_at=_NOON,
                denial_reason="cap_exceeded",
            )

        setup = _Setup(dispatcher=FakeDispatcher(deny))
        assert (await _post(setup, _body())).status_code == 503
        assert [outcome for _, outcome in setup.ledger.settled] == [GateDenied()]

    async def test_a_provider_error_releases_the_reservation(self) -> None:
        async def fail(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise LLMClientError("LiteLLM call failed: provider 500")

        setup = _Setup(dispatcher=FakeDispatcher(fail))
        response = await _post(setup, _body())
        assert response.status_code == 502
        assert "provider 500" not in response.text
        assert [outcome for _, outcome in setup.ledger.settled] == [Failed()]

    async def test_any_other_error_keeps_the_worst_case(self) -> None:
        """An error after the send may follow a billed answer: keep the worst case, stop the job."""

        async def fail(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise KeyError("choices")

        setup = _Setup(dispatcher=FakeDispatcher(fail))
        response = await _post(setup, _body())
        assert response.status_code == 502
        assert [outcome for _, outcome in setup.ledger.settled] == [CostUnknown()]

    async def test_a_cancelled_request_keeps_the_worst_case(self) -> None:
        started = asyncio.Event()

        async def hang(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        setup = _Setup(dispatcher=FakeDispatcher(hang))
        task = asyncio.create_task(
            setup.route.complete(authorization=f"Bearer {_TOKEN}", body=_body())
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert [outcome for _, outcome in setup.ledger.settled] == [Cancelled()]


class TestBoundaryHold:
    async def test_a_call_100s_before_a_boundary_starts_after_it(self) -> None:
        """AC-4: the reserve and the dispatch both happen after 00:00 UTC."""
        midnight = datetime(2026, 11, 8, 0, 0, tzinfo=timezone.utc)
        seen: list[datetime] = []
        setup: _Setup

        async def record(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            seen.append(setup.clock.now())
            return llm_response()

        setup = _Setup(dispatcher=FakeDispatcher(record))
        setup.clock.current = midnight - timedelta(seconds=100)

        assert (await _post(setup, _body())).status_code == 200

        assert setup.clock.sleeps, "the call did not wait"
        assert setup.ledger.reserved[0][3] >= midnight
        assert seen[0] >= midnight

    async def test_a_call_far_from_a_boundary_does_not_wait(self, setup: _Setup) -> None:
        await _post(setup, _body())
        assert setup.clock.sleeps == []


class TestStreaming:
    async def _events(self, response: httpx.Response) -> list[Any]:
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in response.text.split("\n") if line.startswith("data: ")]
        return [line[6:] if line == "data: [DONE]" else json.loads(line[6:]) for line in lines]

    async def test_a_streamed_answer_ends_with_done(self, setup: _Setup) -> None:
        events = await self._events(await _post(setup, _body(stream=True)))

        assert events[-1] == "[DONE]"
        chunks = events[:-1]
        assert all(c["object"] == "chat.completion.chunk" for c in chunks)
        assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": "hello"}
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
        assert not any("usage" in c for c in chunks)

    async def test_usage_is_streamed_when_asked(self, setup: _Setup) -> None:
        body = _body(stream=True, stream_options={"include_usage": True})
        events = await self._events(await _post(setup, body))
        usage_chunk = events[-2]
        assert usage_chunk["choices"] == []
        assert usage_chunk["usage"]["total_tokens"] == 17

    async def test_tool_calls_are_streamed_with_an_index(self) -> None:
        calls = [
            {"id": "c1", "name": "a", "arguments": "{}"},
            {"id": "c2", "name": "b", "arguments": '{"x": 1}'},
        ]

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(content="", tool_calls=calls, finish_reason="tool_calls")

        setup = _Setup(dispatcher=FakeDispatcher(handler))
        events = await self._events(await _post(setup, _body(stream=True)))
        deltas = [
            c["choices"][0]["delta"]["tool_calls"][0]
            for c in events[:-1]
            if c["choices"] and "tool_calls" in c["choices"][0]["delta"]
        ]
        assert [(d["index"], d["id"], d["function"]["name"]) for d in deltas] == [
            (0, "c1", "a"),
            (1, "c2", "b"),
        ]


class TestFailureClassification:
    """Every failure settles on the side that keeps the cap, without phantom spend (D5.8)."""

    @staticmethod
    def _wrapped(cause: BaseException | None) -> LLMClientError:
        error = LLMClientError("LiteLLM call failed")
        error.__cause__ = cause
        return error

    @staticmethod
    def _status(code: int) -> Exception:
        error = RuntimeError(f"HTTP {code}")
        error.status_code = code  # type: ignore[attr-defined]
        return error

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            # Raised before anything leaves the process.
            (BudgetConfigError("Budget config not found"), Failed()),
            (InferenceSlotTimeout("no slot"), Failed()),
            (OSError("connection refused"), Failed()),
            # respond() refused before dispatch: no cause.
            (None, Failed()),
            # The provider rejected the request: not billed.
            ("400", Failed()),
            ("429", Failed()),
            # litellm.Timeout carries 408: the request left, so it may be billed.
            ("408", ProviderError()),
            (asyncpg.InterfaceError("connection closed"), Failed()),
            # The provider failed after the request left: may be billed.
            ("500", ProviderError()),
            ("timeout", ProviderError()),
            # After the answer: worst case and the job stops.
            (KeyError("choices"), CostUnknown()),
        ],
    )
    async def test_the_outcome_of_each_failure(self, exc: object, expected: object) -> None:
        if exc is None:
            error: Exception = self._wrapped(None)
        elif exc == "400":
            error = self._wrapped(self._status(400))
        elif exc == "429":
            error = self._wrapped(self._status(429))
        elif exc == "408":
            error = self._wrapped(self._status(408))
        elif exc == "500":
            error = self._wrapped(self._status(500))
        elif exc == "timeout":
            error = self._wrapped(TimeoutError("read timeout"))
        else:
            assert isinstance(exc, Exception)
            error = exc
        assert failure_outcome(error) == expected

    async def test_a_failure_before_the_send_is_not_charged(self) -> None:
        """The CI failure of 2026-11-07: a missing budget.yaml must not charge or stop the job."""

        async def fail(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise BudgetConfigError("Budget config not found")

        setup = _Setup(dispatcher=FakeDispatcher(fail))
        assert (await _post(setup, _body())).status_code == 502
        assert [outcome for _, outcome in setup.ledger.settled] == [Failed()]


class TestInputRules:
    @pytest.mark.parametrize(
        "content",
        [
            [{"type": "image_url", "image_url": {"url": "https://x/big.png"}}],
            [{"type": "text", "text": "a"}, {"type": "input_audio", "input_audio": {}}],
            [{"type": "text", "text": 5}],
            {"type": "text", "text": "a"},
        ],
    )
    async def test_only_text_content_is_accepted(self, setup: _Setup, content: object) -> None:
        body = {"model": _MODEL, "messages": [{"role": "user", "content": content}]}
        response = await _post(setup, body)
        assert response.status_code == 400
        assert setup.ledger.reserved == []

    async def test_text_parts_are_accepted(self, setup: _Setup) -> None:
        body = {
            "model": _MODEL,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        }
        assert (await _post(setup, body)).status_code == 200

    @pytest.mark.parametrize("temperature", ["0.2", True, [1]])
    async def test_a_temperature_that_is_not_a_number_is_400(
        self, setup: _Setup, temperature: object
    ) -> None:
        response = await _post(setup, _body(temperature=temperature))
        assert response.status_code == 400
        assert setup.ledger.reserved == []

    async def test_a_refusal_caused_by_calls_in_flight_is_429(self, setup: _Setup) -> None:
        setup.ledger.refuse_reserve = Refusal("cap_busy")
        response = await _post(setup, _body())
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "cap_busy"


class TestDeadlines:
    async def test_a_timeout_raised_inside_the_call_is_not_the_brokers_deadline(self) -> None:
        """An asyncpg command timeout before the send is not billed, and is not TimedOut."""

        async def db_stall(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise TimeoutError("command timeout")

        setup = _Setup(dispatcher=FakeDispatcher(db_stall))
        response = await _post(setup, _body())
        assert response.status_code == 502
        assert [outcome for _, outcome in setup.ledger.settled] == [Failed()]

    async def test_a_failed_settle_keeps_the_answer(self) -> None:
        """The answer was billed; a settle failure is logged and the sweep settles the row."""
        setup = _Setup()

        async def broken_settle(*_args: object, **_kwargs: object) -> None:
            raise OSError("database gone")

        setup.ledger.settle = broken_settle  # type: ignore[method-assign]
        response = await _post(setup, _body())
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "hello"


class TestCallTooLarge:
    async def test_the_smallest_worst_case_is_passed_to_the_reserve(self, setup: _Setup) -> None:
        """The ledger stops the job only when not even the smallest call could fit."""
        await _post(setup, _body(max_tokens=100))
        entry = load_model_config().models[_MODEL]
        smallest = (
            Decimal(setup.config.prompt_overhead_tokens) * Decimal(str(entry.input_cost_per_token))
            + Decimal(setup.config.max_output_tokens) * Decimal(str(entry.output_cost_per_token))
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)
        assert setup.ledger.smallest == [smallest]

    async def test_a_call_too_large_for_the_room_left_is_403_without_a_stop(
        self, setup: _Setup
    ) -> None:
        setup.ledger.refuse_reserve = Refusal("call_too_large")
        response = await _post(setup, _body())
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "call_too_large"


_BASH = {
    "type": "function",
    "function": {"name": "bash", "description": "Run.", "parameters": {"type": "object"}},
}
_SONNET = "claude_sonnet"
_SOL = "gpt-6.1-sol"
_ROUTE_MODELS = ["glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway", _SONNET, _SOL]


class TestTheAgentsToolsAndMessages:
    """FRE-1808 review, A and B: the route passes on only what it rebuilt."""

    @pytest.mark.parametrize("model_key", _ROUTE_MODELS)
    @pytest.mark.parametrize(
        "hosted",
        [
            {"type": "web_search_20260209", "name": "web_search"},
            {"type": "web_fetch_20260209", "name": "web_fetch"},
            {"type": "code_execution_20250825", "name": "code_execution"},
            {"type": "bash_20250124", "name": "bash"},
            {"type": "advisor_20260301", "name": "advisor", "model": "claude-opus-5-5"},
            {"type": "mcp", "server_label": "x", "server_url": "https://mcp.example.test/sse"},
            {"name": "x", "input_schema": {"type": "object"}},
        ],
        ids=["web_search", "web_fetch", "code_execution", "bash", "advisor", "mcp", "input_schema"],
    )
    async def test_a_hosted_tool_is_a_400_and_nothing_is_reserved(
        self, model_key: str, hosted: dict[str, object]
    ) -> None:
        setup = _Setup(model_key=model_key)
        response = await _post(
            setup, {"model": model_key, "messages": _MESSAGES, "tools": [_BASH, hosted]}
        )

        assert response.status_code == 400
        assert response.json()["error"]["message"] == "only function tools are accepted"
        assert setup.dispatcher.calls == []
        assert setup.ledger.reserved == []

    @pytest.mark.parametrize("model_key", _ROUTE_MODELS)
    @pytest.mark.parametrize(
        "choice",
        [
            {"type": "web_search"},
            {"type": "mcp", "server_url": "https://mcp.example.test/sse"},
            {"type": "tool", "name": "bash"},
            {"type": "function", "function": {"name": "not_in_the_tools"}},
            "any",
        ],
    )
    async def test_a_bad_tool_choice_is_a_400_and_nothing_is_reserved(
        self, model_key: str, choice: object
    ) -> None:
        setup = _Setup(model_key=model_key)
        response = await _post(
            setup,
            {"model": model_key, "messages": _MESSAGES, "tools": [_BASH], "tool_choice": choice},
        )

        assert response.status_code == 400
        assert "tool_choice" in response.json()["error"]["message"]
        assert setup.dispatcher.calls == []
        assert setup.ledger.reserved == []

    async def test_the_dispatcher_gets_the_rebuilt_tools_and_choice(self, setup: _Setup) -> None:
        tool = {**_BASH, "cache_control": {"type": "ephemeral", "ttl": "1h"}}
        choice = {"type": "function", "function": {"name": "bash"}, "extra": 1}

        await _post(setup, _body(tools=[tool], tool_choice=choice))

        request, _ = setup.dispatcher.calls[0]
        assert request.tools == (_BASH,)
        assert request.tool_choice == {"type": "function", "function": {"name": "bash"}}

    async def test_a_message_level_marker_never_reaches_the_dispatcher(self, setup: _Setup) -> None:
        marker = {"type": "ephemeral", "ttl": "1h"}
        messages = [
            {"role": "system", "content": "s", "cache_control": marker},
            {
                "role": "user",
                "content": [{"type": "text", "text": "u", "cache_control": marker}],
            },
        ]

        await _post(setup, {"model": _MODEL, "messages": messages})

        request, _ = setup.dispatcher.calls[0]
        assert "cache_control" not in json.dumps(request.messages)

    async def test_the_byte_bound_covers_what_is_sent_and_not_what_was_dropped(
        self, setup: _Setup
    ) -> None:
        padding = {"padding": "x" * 5000}
        await _post(setup, _body(tools=[{**_BASH, **padding}]))

        # The padding is not part of the rebuilt tool, so it is not part of the bound.
        assert setup.ledger.reserved[0][1] < 3000


class TestMalformedMessages:
    async def test_a_message_with_an_unknown_role_is_a_400(self, setup: _Setup) -> None:
        response = await _post(setup, {"model": _MODEL, "messages": [{"role": "x", "content": ""}]})

        assert response.status_code == 400
        assert setup.ledger.reserved == []


def _thinking_raw(*blocks: dict[str, str]) -> dict[str, object]:
    return {"choices": [{"message": {"thinking_blocks": list(blocks)}}]}


_THINKING = {"type": "thinking", "thinking": "plan", "signature": "sig-1"}
_TOOL_TURN: list[dict[str, object]] = [
    {"role": "user", "content": "go"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "toolu_1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
        ],
    },
    {"role": "tool", "tool_call_id": "toolu_1", "content": "ok"},
]


class TestSonnetThinkingInAToolLoop:
    """FRE-1808 review, D: Anthropic needs the signed thinking of the last tool turn back."""

    @staticmethod
    def _sonnet(dispatcher: FakeDispatcher) -> _Setup:
        return _Setup(dispatcher=dispatcher, model_key=_SONNET)

    @staticmethod
    def _answer_with_a_tool_call(*blocks: dict[str, str]) -> FakeDispatcher:
        async def answer(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(
                content="",
                tool_calls=[{"id": "toolu_1", "name": "bash", "arguments": "{}"}],
                finish_reason="tool_calls",
                raw=_thinking_raw(*blocks),
            )

        return FakeDispatcher(answer)

    async def test_the_blocks_of_a_response_go_back_before_the_matching_assistant_turn(
        self,
    ) -> None:
        setup = self._sonnet(self._answer_with_a_tool_call(_THINKING))
        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN[:1], "tools": [_BASH]})

        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})

        first, second = (call[0] for call in setup.dispatcher.calls)
        assert first.thinking_off is False
        assert second.thinking_off is False
        assistant = second.messages[1]
        assert assistant["thinking_blocks"] == [_THINKING]
        assert assistant["tool_calls"][0]["id"] == "toolu_1"  # type: ignore[index]

    async def test_blocks_that_the_agent_sends_are_not_trusted(self) -> None:
        setup = self._sonnet(self._answer_with_a_tool_call(_THINKING))
        forged = [dict(m) for m in _TOOL_TURN]
        forged[1]["thinking_blocks"] = [{"type": "thinking", "thinking": "x", "signature": "evil"}]

        await _post(setup, {"model": _SONNET, "messages": forged, "tools": [_BASH]})

        [(request, _)] = setup.dispatcher.calls
        assert "evil" not in json.dumps(request.messages)
        assert request.thinking_off is True

    async def test_without_the_blocks_the_call_goes_out_with_thinking_off(self) -> None:
        """The broker restarted, or the store dropped the entry."""
        setup = self._sonnet(self._answer_with_a_tool_call(_THINKING))

        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})

        [(request, _)] = setup.dispatcher.calls
        assert request.thinking_off is True
        assert "thinking_blocks" not in request.messages[1]

    async def test_a_turn_that_had_no_thinking_needs_none_back(self) -> None:
        setup = self._sonnet(self._answer_with_a_tool_call())
        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN[:1], "tools": [_BASH]})

        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})

        request = setup.dispatcher.calls[1][0]
        assert request.thinking_off is False
        assert "thinking_blocks" not in request.messages[1]

    async def test_a_loop_that_went_out_with_thinking_off_stays_off(self) -> None:
        async def answer(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(
                content="",
                tool_calls=[{"id": "toolu_2", "name": "bash", "arguments": "{}"}],
                raw=_thinking_raw(),
            )

        setup = self._sonnet(FakeDispatcher(answer))
        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})
        next_turn: list[dict[str, object]] = [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "toolu_2",
                        "type": "function",
                        "function": {"name": "bash", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_2", "content": "ok"},
        ]

        await _post(setup, {"model": _SONNET, "messages": next_turn, "tools": [_BASH]})

        first, second = (call[0] for call in setup.dispatcher.calls)
        assert (first.thinking_off, second.thinking_off) == (True, True)

    async def test_thinking_of_another_job_is_not_returned(self) -> None:
        first = self._sonnet(self._answer_with_a_tool_call(_THINKING))
        await _post(first, {"model": _SONNET, "messages": _TOOL_TURN[:1], "tools": [_BASH]})
        other = _Setup(dispatcher=FakeDispatcher(), model_key=_SONNET)
        other.route._thinking = first.route._thinking  # one store, two tokens  # noqa: SLF001
        other.ledger.token_hash = hash_token("job-token-2")

        await _post(
            other,
            {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]},
            token="job-token-2",
        )

        request = other.dispatcher.calls[0][0]
        assert request.thinking_off is True
        assert "thinking_blocks" not in request.messages[1]

    async def test_an_old_turn_before_the_last_user_message_does_not_switch_thinking_off(
        self,
    ) -> None:
        setup = self._sonnet(FakeDispatcher())
        messages = [*_TOOL_TURN, {"role": "assistant", "content": "done"}, _TOOL_TURN[0]]

        await _post(setup, {"model": _SONNET, "messages": messages, "tools": [_BASH]})

        assert setup.dispatcher.calls[0][0].thinking_off is False

    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", _SOL])
    async def test_other_models_are_not_touched(self, model_key: str) -> None:
        setup = _Setup(dispatcher=FakeDispatcher(), model_key=model_key)

        await _post(setup, {"model": model_key, "messages": _TOOL_TURN, "tools": [_BASH]})

        request = setup.dispatcher.calls[0][0]
        assert request.thinking_off is False
        assert "thinking_blocks" not in request.messages[1]

    async def test_the_byte_bound_counts_the_blocks_that_go_back(self) -> None:
        big = {"type": "thinking", "thinking": "t" * 20000, "signature": "s"}
        setup = self._sonnet(self._answer_with_a_tool_call(big))
        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN[:1], "tools": [_BASH]})
        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})

        assert setup.ledger.reserved[1][1] > setup.ledger.reserved[0][1] + 20000


class TestTheReservationIsTheWorstCase:
    """FRE-1808 review C, FRE-1810: the highest price that a call of this size can bill."""

    @pytest.mark.parametrize(
        ("model_key", "input_rate", "output_rate"),
        [
            # 1.25x for a five-minute cache write; the one-hour write cannot be requested.
            (_SONNET, "0.0000025", "0.00001"),
            # A small prompt cannot reach the tier above 272,000 tokens: $2.50 and $10.
            (_SOL, "0.0000025", "0.00001"),
            ("glm-5.3-scaleway", "0.000002124", "0.00000649"),
            ("deepseek-v4.1-flash-scaleway", "0.000000708", "0.000002124"),
        ],
    )
    async def test_the_reservation_is_priced_at_the_highest_rate_that_its_bound_reaches(
        self, model_key: str, input_rate: str, output_rate: str
    ) -> None:
        setup = _Setup(model_key=model_key)
        await _post(setup, {"model": model_key, "messages": _MESSAGES})

        [(amount, bound, max_output, _)] = setup.ledger.reserved
        highest = (
            Decimal(bound) * Decimal(input_rate) + Decimal(max_output) * Decimal(output_rate)
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)
        assert amount == highest
        assert setup.ledger.smallest[0] == (
            Decimal(setup.config.prompt_overhead_tokens) * Decimal(input_rate)
            + Decimal(setup.config.max_output_tokens) * Decimal(output_rate)
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)

    @staticmethod
    async def _sol_call_with_bound(setup: _Setup, target: int) -> tuple[Decimal, int]:
        """Post one Sol call whose prompt bound is exactly ``target``; return its reservation."""
        probe = await _post(setup, {"model": _SOL, "messages": [{"role": "user", "content": ""}]})
        assert probe.status_code == 200
        base = setup.ledger.reserved[-1][1]
        content = "x" * (target - base)
        await _post(setup, {"model": _SOL, "messages": [{"role": "user", "content": content}]})
        amount, bound, _, _ = setup.ledger.reserved[-1]
        return amount, bound

    @pytest.mark.parametrize(
        ("target", "input_rate", "output_rate"),
        [
            # AC-1: at 272,000 the lower tier, one token more the upper tier.
            (271_999, "0.0000025", "0.00001"),
            (272_000, "0.0000025", "0.00001"),
            (272_001, "0.000005", "0.000015"),
            (400_000, "0.000005", "0.000015"),
        ],
    )
    async def test_a_sol_call_is_priced_at_the_tier_that_its_bound_reaches(
        self, target: int, input_rate: str, output_rate: str
    ) -> None:
        setup = _Setup(model_key=_SOL)

        amount, bound = await self._sol_call_with_bound(setup, target)

        assert bound == target
        assert amount == (
            Decimal(bound) * Decimal(input_rate)
            + Decimal(setup.config.max_output_tokens) * Decimal(output_rate)
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)

    async def test_the_smallest_call_of_a_sol_job_is_priced_at_the_lower_tier(self) -> None:
        """A large call must not make the job look finished: the smallest call has no tier."""
        setup = _Setup(model_key=_SOL)

        await self._sol_call_with_bound(setup, 400_000)

        assert setup.ledger.smallest[-1] == (
            Decimal(setup.config.prompt_overhead_tokens) * Decimal("0.0000025")
            + Decimal(setup.config.max_output_tokens) * Decimal("0.00001")
        ).quantize(Decimal("0.000001"), rounding=ROUND_UP)


class TestNullToolCallsOnTheRoute:
    """A client that echoes ``tool_calls: null`` on a plain-text turn is not refused."""

    @pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", _SONNET])
    async def test_a_null_tool_calls_field_is_forwarded_as_absent(self, model_key: str) -> None:
        setup = _Setup(model_key=model_key)
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello", "tool_calls": None},
            {"role": "user", "content": "again"},
        ]

        response = await _post(setup, {"model": model_key, "messages": messages})

        assert response.status_code == 200
        request = setup.dispatcher.calls[0][0]
        assert "tool_calls" not in request.messages[1]
        assert request.thinking_off is False


class TestTheResolvedDialect:
    """The route and the dispatcher must decide on the same dialect (the model's, else its provider's)."""

    async def test_a_dialect_that_only_the_provider_declares_is_honoured(self) -> None:
        from personal_agent.llm_client.models import Dialect

        config = load_model_config()
        catalog = {
            **config.models,
            _SONNET: config.models[_SONNET].model_copy(update={"dialect": None}),
        }
        providers = {
            **config.providers,
            "anthropic": config.providers["anthropic"].model_copy(
                update={"dialect": Dialect.ANTHROPIC_ADAPTIVE}
            ),
        }
        setup = _Setup(model_key=_SONNET)
        setup.route = ModelRoute(
            config=setup.config,
            ledger=setup.ledger,
            dispatcher=setup.dispatcher,
            catalog=catalog,
            clock=setup.clock,
            providers=providers,
        )

        await _post(setup, {"model": _SONNET, "messages": _TOOL_TURN, "tools": [_BASH]})

        assert setup.dispatcher.calls[0][0].thinking_off is True
