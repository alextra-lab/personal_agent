"""FRE-899 (ADR-0120 T0) -- ``perplexity_query`` records the cost of each call.

The bodies below have the shape of a Perplexity chat-completions response with ``usage``
(``prompt_tokens``, ``completion_tokens``, ``citation_tokens``, ``reasoning_tokens``,
``num_search_queries`` and a ``cost`` object). They are not captured from the live API. No
test calls a paid API.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.perplexity import perplexity_query_executor

_CTX = TraceContext.new_trace(session_id="11111111-1111-1111-1111-111111111111")


def _body(usage: Any = None, *, model: str = "sonar") -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": "answer"}}],
        "citations": ["https://example.test/a"],
    }
    if usage is not None:
        body["usage"] = usage
    return body


async def _run(
    body: dict[str, Any], *, mode: str = "ask", status: int = 200
) -> tuple[AsyncMock, dict[str, Any] | None, Exception | None]:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.is_error = status >= 400
    resp.json.return_value = body
    resp.text = ""
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    record = AsyncMock()
    result: dict[str, Any] | None = None
    error: Exception | None = None
    with (
        patch("personal_agent.tools.perplexity.settings") as mock_settings,
        patch("personal_agent.tools.perplexity.create_guarded_http_client", return_value=client),
        patch("personal_agent.tools.perplexity.record_vendor_cost", record),
    ):
        mock_settings.perplexity_api_key = "test-key"
        mock_settings.perplexity_base_url = "https://api.perplexity.ai"
        mock_settings.perplexity_timeout_seconds = 90
        try:
            result = await perplexity_query_executor(query="q", mode=mode, ctx=_CTX)
        except Exception as exc:  # noqa: BLE001 - the test asserts on the error
            error = exc
    return record, result, error


@pytest.mark.asyncio
async def test_records_the_vendor_reported_total_cost() -> None:
    """The row carries the vendor-reported cost, the tokens, the identity and the model."""
    usage = {
        "prompt_tokens": 12,
        "completion_tokens": 340,
        "total_tokens": 352,
        "cost": {"total_cost": 0.005352},
    }
    record, result, error = await _run(_body(usage))

    assert error is None and result is not None
    record.assert_awaited_once()
    kwargs = record.await_args.kwargs
    assert kwargs["provider"] == "perplexity"
    assert kwargs["model"] == "perplexity/sonar"
    assert kwargs["purpose"] == "perplexity"
    assert kwargs["tokens"] == 12
    assert kwargs["output_tokens"] == 340
    assert kwargs["cost_usd"] == pytest.approx(0.005352)
    assert kwargs["trace_id"] == _CTX.trace_id
    assert kwargs["session_id"] == _CTX.session_id
    assert isinstance(kwargs["latency_ms"], int)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "model", "usage", "expected"),
    [
        # sonar: USD 1 per million input tokens and output tokens, USD 0.005 per request.
        ("ask", "sonar", {"prompt_tokens": 1000, "completion_tokens": 3000}, 0.009),
        ("ask", "sonar", {"prompt_tokens": 2000, "completion_tokens": 6000}, 0.013),
        # sonar-reasoning-pro: USD 2 and USD 8 per million tokens, USD 0.006 per request.
        (
            "reason",
            "sonar-reasoning-pro",
            {"prompt_tokens": 1000, "completion_tokens": 3000},
            0.002 + 0.024 + 0.006,
        ),
        # sonar-deep-research: input 2, citation 2, reasoning 3, output 8 (USD per million
        # tokens) and USD 0.005 per search query. completion_tokens include reasoning_tokens.
        (
            "research",
            "sonar-deep-research",
            {
                "prompt_tokens": 100,
                "completion_tokens": 2000,
                "citation_tokens": 5000,
                "reasoning_tokens": 800,
                "num_search_queries": 7,
            },
            0.0002 + 0.01 + 0.0096 + 0.0024 + 0.035,
        ),
    ],
)
async def test_without_a_reported_cost_the_cost_follows_the_token_usage(
    mode: str, model: str, usage: dict[str, int], expected: float
) -> None:
    """With no reported cost, the cost is the token usage at the model rates."""
    record, _result, error = await _run(_body(usage, model=model), mode=mode)

    assert error is None
    record.assert_awaited_once()
    assert record.await_args.kwargs["model"] == f"perplexity/{model}"
    assert record.await_args.kwargs["cost_usd"] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        "not-a-dict",
        {"prompt_tokens": "12", "completion_tokens": 3},
        {"prompt_tokens": True, "completion_tokens": 3},
        {"prompt_tokens": -5, "completion_tokens": 3},
        {"prompt_tokens": 5, "completion_tokens": -3},
    ],
)
async def test_unusable_usage_records_nothing_and_the_tool_still_answers(usage: Any) -> None:
    """Missing or malformed usage writes no row and does not fail the tool."""
    record, result, error = await _run(_body(usage))

    assert error is None
    assert result is not None and result["answer"] == "answer"
    record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("total_cost", [-1.0, float("nan"), float("inf"), "0.5", True])
async def test_an_unusable_reported_cost_falls_back_to_the_token_cost(total_cost: Any) -> None:
    """A negative, non-finite, string or boolean total_cost is ignored."""
    usage = {"prompt_tokens": 1000, "completion_tokens": 3000, "cost": {"total_cost": total_cost}}
    record, _result, error = await _run(_body(usage))

    assert error is None
    assert record.await_args.kwargs["cost_usd"] == pytest.approx(0.009)


@pytest.mark.asyncio
async def test_a_failed_call_records_nothing() -> None:
    """An HTTP error writes no row."""
    record, _result, error = await _run({"error": {"message": "bad key"}}, status=401)

    assert error is not None
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_recording_failure_never_fails_the_tool() -> None:
    """An error in the cost write does not fail the tool."""
    usage = {"prompt_tokens": 1, "completion_tokens": 1}
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = 200
    resp.is_error = False
    resp.json.return_value = _body(usage)
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("personal_agent.tools.perplexity.settings") as mock_settings,
        patch("personal_agent.tools.perplexity.create_guarded_http_client", return_value=client),
        patch(
            "personal_agent.tools.perplexity.record_vendor_cost",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
    ):
        mock_settings.perplexity_api_key = "test-key"
        mock_settings.perplexity_base_url = "https://api.perplexity.ai"
        mock_settings.perplexity_timeout_seconds = 90
        result = await perplexity_query_executor(query="q", ctx=_CTX)

    assert result["answer"] == "answer"


@pytest.mark.asyncio
async def test_a_reported_cost_is_recorded_even_when_a_token_count_is_unusable() -> None:
    """The vendor states the cost: the money is spent, so the row exists with zero tokens."""
    usage = {"prompt_tokens": "many", "cost": {"total_cost": 0.007}}
    record, _result, error = await _run(_body(usage))

    assert error is None
    record.assert_awaited_once()
    assert record.await_args.kwargs["tokens"] == 0
    assert record.await_args.kwargs["cost_usd"] == pytest.approx(0.007)
