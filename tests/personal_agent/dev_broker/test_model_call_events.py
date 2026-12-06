# ruff: noqa: D101, D102, D103
"""One structured event for each model call of a job (FRE-1831 AC-1).

The route emits ``dev_job_model_call`` after each settle: the job and trace ids, the model, the
tokens (input, cache read, output), the cost and the call's elapsed time. A provider that reports
no cache count gives an explicit ``None``. A reported ``0`` stays ``0``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
import structlog
from litellm import ModelResponse
from litellm.utils import convert_to_model_response_object

from personal_agent.config import load_model_config
from personal_agent.dev_broker.config import load_broker_config
from personal_agent.dev_broker.dispatch import ModelRequest
from personal_agent.dev_broker.model_route import (
    ModelRoute,
    build_model_app,
    cached_tokens_of,
)
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client.types import LLMClientError, LLMResponse
from personal_agent.telemetry.trace import TraceContext
from personal_agent.telemetry.vocabulary import validate_document

from .fakes import FakeClock, FakeDispatcher, FakeLedger, llm_response

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_MODEL = "glm-5.3-scaleway"
_NOON = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
_EVENT = "dev_job_model_call"


def _provider_body(usage: Mapping[str, Any]) -> dict[str, Any]:
    """A chat completion as an OpenAI-compatible provider sends it."""
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "glm-5.3",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": dict(usage),
    }


def _from_provider(usage: Mapping[str, Any], *, cost_usd: float = 0.0004) -> LLMResponse:
    """Return what ``LiteLLMClient.respond`` gives for that provider body.

    litellm parsed the body, and ``raw`` is its dump. The cache count is read from ``raw``,
    because the normalised ``usage`` drops a reported zero.
    """
    parsed = convert_to_model_response_object(
        response_object=_provider_body(usage),
        model_response_object=ModelResponse(),
        response_type="completion",
    )
    normalised: dict[str, int] = {
        "prompt_tokens": parsed.usage.prompt_tokens,
        "completion_tokens": parsed.usage.completion_tokens,
        "total_tokens": parsed.usage.total_tokens,
    }
    details = getattr(parsed.usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None)
    if cached:  # the client's own rule: only a positive count reaches `usage`
        normalised["cache_read_input_tokens"] = cached
    return llm_response(usage=normalised, cost_usd=cost_usd, raw=parsed.model_dump())


_BASE = {"prompt_tokens": 1200, "completion_tokens": 40, "total_tokens": 1240}


class _Setup:
    def __init__(self, dispatcher: FakeDispatcher) -> None:
        self.ledger = FakeLedger(hash_token(_TOKEN), _MODEL)
        self.dispatcher = dispatcher
        self.route = ModelRoute(
            config=load_broker_config(),
            ledger=self.ledger,
            dispatcher=dispatcher,
            catalog=load_model_config().models,
            clock=FakeClock(_NOON),
        )

    async def post(self) -> httpx.Response:
        body = {"model": _MODEL, "messages": [{"role": "user", "content": "build it"}]}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(self.route)),
            base_url="http://broker",
        ) as client:
            return await client.post(
                "/v1/chat/completions",
                content=json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json"},
            )


def _responding(response: LLMResponse, *, delay: float = 0.0) -> FakeDispatcher:
    async def handler(_request: ModelRequest, _trace: TraceContext) -> LLMResponse:
        if delay:
            await asyncio.sleep(delay)
        return response

    return FakeDispatcher(handler)


async def _events_of(setup: _Setup) -> list[dict[str, Any]]:
    with structlog.testing.capture_logs() as captured:
        response = await setup.post()
    assert response.status_code in (200, 502, 504), response.text
    return [e for e in captured if e["event"] == _EVENT]


class TestTheEventOfAnAnsweredCall:
    async def test_it_holds_input_cached_output_tokens_cost_latency_and_model(self) -> None:
        usage = {**_BASE, "prompt_tokens_details": {"cached_tokens": 1024}}
        setup = _Setup(_responding(_from_provider(usage, cost_usd=0.0123), delay=0.05))

        [event] = await _events_of(setup)

        grant = setup.ledger.grant
        assert event["job_id"] == str(grant.job_id)
        assert event["trace_id"] == grant.trace_id.hex
        assert event["call_id"] == str(setup.ledger.settled[0][0].call_id)
        assert event["model"] == _MODEL
        assert event["outcome"] == "settled"
        assert event["input_tokens"] == 1200
        assert event["cache_read_tokens"] == 1024
        assert event["output_tokens"] == 40
        assert event["cost_usd"] == pytest.approx(0.0123)
        assert event["elapsed_ms"] >= 50

    async def test_a_provider_that_reports_no_cache_count_gives_null_not_zero(self) -> None:
        setup = _Setup(_responding(_from_provider(_BASE)))

        [event] = await _events_of(setup)

        assert "cache_read_tokens" in event
        assert event["cache_read_tokens"] is None
        assert event["input_tokens"] == 1200

    async def test_a_reported_zero_stays_zero(self) -> None:
        usage = {**_BASE, "prompt_tokens_details": {"cached_tokens": 0}}
        setup = _Setup(_responding(_from_provider(usage)))

        [event] = await _events_of(setup)

        assert event["cache_read_tokens"] == 0

    async def test_a_null_details_object_gives_null(self) -> None:
        usage = {**_BASE, "prompt_tokens_details": None}
        setup = _Setup(_responding(_from_provider(usage)))

        [event] = await _events_of(setup)

        assert event["cache_read_tokens"] is None

    async def test_the_settle_carries_the_same_cache_count(self) -> None:
        usage = {**_BASE, "prompt_tokens_details": {"cached_tokens": 64}}
        setup = _Setup(_responding(_from_provider(usage)))

        await _events_of(setup)

        [(_admitted, outcome)] = setup.ledger.settled
        assert outcome.cached_tokens == 64  # type: ignore[union-attr]

    async def test_the_event_passes_the_telemetry_vocabulary(self) -> None:
        usage = {**_BASE, "prompt_tokens_details": {"cached_tokens": 64}}
        setup = _Setup(_responding(_from_provider(usage)))

        [event] = await _events_of(setup)

        document = {
            "@timestamp": "2026-12-06T12:00:00Z",
            "event_type": event["event"],
            **{k: v for k, v in event.items() if k not in ("event", "log_level")},
        }
        validate_document(document)  # raises in the test environment


class TestCachedTokensOf:
    @pytest.mark.parametrize(
        ("raw_usage", "usage", "expected"),
        [
            ({"prompt_tokens_details": {"cached_tokens": 7}}, {}, 7),
            ({"prompt_tokens_details": {"cached_tokens": 0}}, {}, 0),
            ({"prompt_tokens_details": None}, {}, None),
            ({}, {}, None),
            ({"cache_read_input_tokens": 9}, {}, 9),
            ({"cache_read_input_tokens": 0, "prompt_tokens_details": None}, {}, 0),
            # No raw dump at all: the normalised count, when there is one.
            (None, {"cache_read_input_tokens": 5}, 5),
            (None, {}, None),
            # A value that is not a count is no report.
            ({"prompt_tokens_details": {"cached_tokens": True}}, {}, None),
            ({"prompt_tokens_details": {"cached_tokens": -3}}, {}, None),
            ({"prompt_tokens_details": {"cached_tokens": "12"}}, {}, None),
        ],
    )
    async def test_it_reads_what_the_provider_reported(
        self, raw_usage: dict[str, Any] | None, usage: dict[str, int], expected: int | None
    ) -> None:
        raw = {} if raw_usage is None else {"usage": raw_usage}
        response = llm_response(usage=usage, raw=raw)  # type: ignore[arg-type]

        assert cached_tokens_of(response) == expected


class TestTheEventOfAFailedCall:
    async def test_a_provider_failure_has_an_event_with_null_tokens(self) -> None:
        async def fail(_request: ModelRequest, _trace: TraceContext) -> LLMResponse:
            raise LLMClientError("provider said: the file /workspace/app.py holds secret-x")

        setup = _Setup(FakeDispatcher(fail))

        [event] = await _events_of(setup)

        assert event["outcome"] == "failed"
        assert event["input_tokens"] is None
        assert event["cache_read_tokens"] is None
        assert event["cost_usd"] is None

    async def test_no_error_text_reaches_an_event(self) -> None:
        async def fail(_request: ModelRequest, _trace: TraceContext) -> LLMResponse:
            raise LLMClientError("provider said: the file /workspace/app.py holds secret-x")

        setup = _Setup(FakeDispatcher(fail))
        with structlog.testing.capture_logs() as captured:
            await setup.post()

        assert captured
        assert "secret-x" not in json.dumps(captured, default=str)
