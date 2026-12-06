# ruff: noqa: D101, D102, D103
"""A seeded job through the real client path with a fake provider (FRE-1831 AC-1).

Only ``litellm.acompletion`` is replaced: the route, the real ``LiteLLMDispatcher`` and
``LiteLLMClient``, the real cost gate and the real ledger (as the broker's own role) all run. The
fake provider answers in the OpenAI chat format, with and without a cache count.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
import pytest_asyncio
import structlog
from litellm import ModelResponse
from litellm.utils import convert_to_model_response_object

from personal_agent.config import load_model_config, settings
from personal_agent.config.config_guard import repo_root
from personal_agent.cost_gate import (
    BudgetConfig,
    CapEntry,
    CostGate,
    OnDenialBehaviour,
    RoleConfig,
    load_budget_config,
    set_default_gate,
)
from personal_agent.dev_broker.config import load_broker_config
from personal_agent.dev_broker.dispatch import LiteLLMDispatcher
from personal_agent.dev_broker.ledger import SpendLedger
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.tokens import issue_job_token
from personal_agent.llm_client.pricing import register_model_pricing

from .conftest import delete_job_rows
from .fakes import FakeClock

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MODEL = "glm-5.3-scaleway"
_NOW = datetime(2912, 4, 10, 12, 0, tzinfo=timezone.utc)


class _Job:
    def __init__(self, job_id: UUID, trace_id: UUID, token: str) -> None:
        self.job_id = job_id
        self.trace_id = trace_id
        self.token = token


@pytest_asyncio.fixture
async def job(admin_pool: asyncpg.Pool) -> AsyncIterator[_Job]:
    job_id, trace_id = uuid4(), uuid4()
    token = await issue_job_token(
        admin_pool,
        job_id=job_id,
        model_key=_MODEL,
        trace_id=trace_id,
        session_id=uuid4(),
        expires_at=_NOW + timedelta(days=1),
        job_cap_usd=Decimal("5"),
    )
    try:
        yield _Job(job_id, trace_id, token)
    finally:
        await delete_job_rows(admin_pool, job_id)
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", _NOW.date().replace(day=1)
        )
        await admin_pool.execute("DELETE FROM budget_reservations WHERE trace_id = $1", trace_id)
        await admin_pool.execute("DELETE FROM budget_counters WHERE role = 'dev_agent'")


@pytest_asyncio.fixture
async def dev_agent_gate() -> AsyncIterator[CostGate]:
    config = BudgetConfig(
        version=1,
        roles={
            "dev_agent": RoleConfig(
                default_output_tokens=8192, safety_factor=1.0, on_denial=OnDenialBehaviour.RAISE
            )
        },
        caps=[CapEntry(time_window="daily", role="dev_agent", cap_usd=Decimal("50"))],
    )
    gate = CostGate(config=config, db_url=settings.database_url)
    await gate.connect()
    set_default_gate(gate)
    try:
        yield gate
    finally:
        set_default_gate(None)
        await gate.disconnect()


def _provider_answer(usage: dict[str, Any]) -> ModelResponse:
    """A completion as the Scaleway endpoint sends it, parsed the way litellm parses it."""
    body = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "glm-5.3",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "done"},
                "finish_reason": "stop",
            }
        ],
        "usage": usage,
    }
    return convert_to_model_response_object(  # type: ignore[no-any-return]
        response_object=body,
        model_response_object=ModelResponse(),
        response_type="completion",
    )


_USAGE = {"prompt_tokens": 2000, "completion_tokens": 30, "total_tokens": 2030}


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"prompt_tokens_details": {"cached_tokens": 1536}}, 1536),
        ({"prompt_tokens_details": {"cached_tokens": 0}}, 0),
        ({}, None),
    ],
    ids=["reported", "reported-zero", "not-reported"],
)
async def test_a_seeded_call_has_an_event_and_a_ledger_row_with_the_cache_count(
    broker_pool: asyncpg.Pool,
    job: _Job,
    dev_agent_gate: CostGate,
    monkeypatch: pytest.MonkeyPatch,
    details: dict[str, Any],
    expected: int | None,
) -> None:
    monkeypatch.setattr(settings, "scaleway_secret_key", "test-key")
    example = repo_root() / "config" / "governance" / "budget.yaml.example"
    monkeypatch.setattr(
        "personal_agent.cost_gate.load_budget_config", lambda: load_budget_config(example)
    )
    register_model_pricing(load_model_config())
    route = ModelRoute(
        config=load_broker_config(),
        ledger=SpendLedger(broker_pool, month_cap_usd=Decimal("35.4")),
        dispatcher=LiteLLMDispatcher([_MODEL]),
        catalog=load_model_config().models,
        clock=FakeClock(_NOW),
    )
    body = {"model": _MODEL, "messages": [{"role": "user", "content": "fix the page"}]}
    headers = {"Authorization": f"Bearer {job.token}", "Content-Type": "application/json"}

    bound_in_call: list[dict[str, Any]] = []

    async def provider(**_kwargs: object) -> ModelResponse:
        bound_in_call.append(dict(structlog.contextvars.get_contextvars()))
        return _provider_answer({**_USAGE, **details})

    with (
        structlog.testing.capture_logs() as captured,
        patch("litellm.acompletion", side_effect=provider),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
        ) as client:
            response = await client.post(
                "/v1/chat/completions", content=json.dumps(body).encode(), headers=headers
            )

    assert response.status_code == 200, response.text
    [event] = [e for e in captured if e["event"] == "dev_job_model_call"]
    assert event["job_id"] == str(job.job_id)
    assert event["trace_id"] == job.trace_id.hex
    assert event["model"] == _MODEL
    assert (event["input_tokens"], event["output_tokens"]) == (2000, 30)
    assert event["cache_read_tokens"] == expected
    assert event["cost_usd"] is not None and event["cost_usd"] > 0
    assert event["elapsed_ms"] >= 0
    # The client's own events of the call carry the job: the broker binds it for the dispatch
    # (configure_logging merges the context variables into every event) and unbinds it after.
    assert [b.get("job_id") for b in bound_in_call] == [str(job.job_id)]
    assert "job_id" not in structlog.contextvars.get_contextvars()

    row = await broker_pool.fetchrow(
        "SELECT status, input_tokens, output_tokens, cached_tokens FROM dev_job_calls "
        "WHERE job_id = $1",
        job.job_id,
    )
    assert row is not None
    assert (row["status"], row["input_tokens"], row["output_tokens"]) == ("settled", 2000, 30)
    assert row["cached_tokens"] == expected
