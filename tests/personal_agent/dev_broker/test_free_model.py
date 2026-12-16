# ruff: noqa: D101, D102
"""A model that costs nothing: Qwen4 on the owner's Mac (FRE-1864 AC-2).

The cap must not stop a job whose calls cost 0, and the time limit must still stop it. The paid
route rules stay: a cloud model with no price is refused (a zero price would hide real spend).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest

from personal_agent.config import load_model_config
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.dispatch import ModelRequest
from personal_agent.dev_broker.ledger import (
    Admitted,
    CostUnknown,
    Refusal,
    Settled,
    SpendLedger,
    TimedOut,
    _token_refusal,
)
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client.models import ModelDefinition
from personal_agent.llm_client.types import LLMResponse
from personal_agent.telemetry.trace import TraceContext

from .fakes import FakeClock, FakeDispatcher, FakeLedger, llm_response

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_QWEN4 = "qwen4-35b-a3b"
_PAID = "deepseek-v4.1-flash-scaleway"
_NOON = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
_MESSAGES = [{"role": "user", "content": "build a page"}]


class _Setup:
    def __init__(
        self,
        model_key: str = _QWEN4,
        *,
        dispatcher: FakeDispatcher | None = None,
        config: BrokerConfig | None = None,
        catalog: dict[str, ModelDefinition] | None = None,
        with_providers: bool = True,
    ) -> None:
        model_config = load_model_config()
        self.model_key = model_key
        self.ledger = FakeLedger(hash_token(_TOKEN), model_key)
        self.dispatcher = dispatcher or FakeDispatcher()
        self.route = ModelRoute(
            config=config or load_broker_config(),
            ledger=self.ledger,
            dispatcher=self.dispatcher,
            catalog=catalog or model_config.models,
            clock=FakeClock(_NOON),
            providers=model_config.providers if with_providers else None,
        )

    async def post(self, **extra: Any) -> httpx.Response:
        body = {"model": self.model_key, "messages": _MESSAGES, **extra}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(self.route)),
            base_url="http://broker",
        ) as client:
            return await client.post(
                "/v1/chat/completions",
                content=json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json"},
            )


class TestAFreeCallIsNotMetered:
    async def test_the_reservation_is_zero_and_the_call_settles_as_a_known_zero(self) -> None:
        setup = _Setup()

        response = await setup.post()

        assert response.status_code == 200
        [(amount, _bound, _max, _now)] = setup.ledger.reserved
        assert amount == Decimal(0)
        # The default response of the fake reports cost 0.4 millicent; a local call reports none.
        # Either way the cost of this call is known and it is 0.
        [(_, outcome)] = setup.ledger.settled
        assert outcome == Settled(Decimal(0), 12, 5)

    async def test_a_zero_cost_from_the_client_is_still_a_known_cost(self) -> None:
        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(cost_usd=0.0)

        setup = _Setup(dispatcher=FakeDispatcher(handler))

        await setup.post()

        [(_, outcome)] = setup.ledger.settled
        assert outcome == Settled(Decimal(0), 12, 5)

    async def test_a_call_with_no_usage_settles_at_zero_and_does_not_stop_the_job(self) -> None:
        """No count, no cost at risk: CostUnknown would stop the token (`cost_unknown`)."""

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(usage={}, cost_usd=0.0)

        setup = _Setup(dispatcher=FakeDispatcher(handler))

        await setup.post()

        [(_, outcome)] = setup.ledger.settled
        assert outcome == Settled(Decimal(0), 0, 0)

    async def test_a_paid_call_with_zero_cost_is_still_cost_unknown(self) -> None:
        """The paid rule is unchanged: a reported cost of 0 is not a known cost on a paid route."""

        async def handler(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(cost_usd=0.0)

        setup = _Setup(_PAID, dispatcher=FakeDispatcher(handler))

        await setup.post()

        [(_, outcome)] = setup.ledger.settled
        assert outcome == CostUnknown()


class TestAPaidModelNeedsAPrice:
    @pytest.mark.parametrize("price", [None, 0.0])
    async def test_a_cloud_model_with_no_price_is_refused(self, price: float | None) -> None:
        catalog = dict(load_model_config().models)
        catalog[_PAID] = catalog[_PAID].model_copy(
            update={"input_cost_per_token": price, "output_cost_per_token": price}
        )
        setup = _Setup(_PAID, catalog=catalog)

        response = await setup.post()

        assert response.status_code == 500
        assert response.json()["error"]["code"] == "model_unpriced"
        assert setup.ledger.reserved == []
        assert setup.dispatcher.calls == []

    async def test_a_model_whose_provider_the_route_does_not_know_is_not_free(self) -> None:
        setup = _Setup(with_providers=False)

        response = await setup.post()

        assert response.status_code == 500
        assert response.json()["error"]["code"] == "model_unpriced"


class TestTheTimeLimitStillStopsAFreeJob:
    async def test_the_call_limit_ends_a_call_that_hangs(self) -> None:
        async def hang(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            await asyncio.sleep(30)
            return llm_response()

        config = load_broker_config().model_copy(update={"call_timeout_seconds": 0.05})
        setup = _Setup(dispatcher=FakeDispatcher(hang), config=config)

        response = await setup.post()

        assert response.status_code == 504
        assert [outcome for _, outcome in setup.ledger.settled] == [TimedOut()]

    async def test_an_expired_token_is_refused_whatever_the_price(self) -> None:
        """The job's time limit is the token's expiry (supervisor: limit + grace).

        The token row holds no price, so a free model cannot outlive it.
        """
        row = {
            "status": "active",
            "expires_at": _NOON - timedelta(seconds=1),
            "model_key": _QWEN4,
            "trace_id": uuid4(),
        }

        refusal = _token_refusal(row, _QWEN4, _NOON)

        assert isinstance(refusal, Refusal)
        assert refusal.reason == "expired_token"

    async def test_a_token_inside_its_time_is_accepted(self) -> None:
        row = {
            "status": "active",
            "expires_at": _NOON + timedelta(seconds=1),
            "model_key": _QWEN4,
            "trace_id": uuid4(),
        }
        assert _token_refusal(row, _QWEN4, _NOON) is None


class TestTheLedgerKeepsAFreeJobRunning:
    def _admitted(self) -> Admitted:
        return Admitted(uuid4(), uuid4(), uuid4(), uuid4(), Decimal(0))

    async def test_a_settled_zero_does_not_stop_the_token(self) -> None:
        status, spent, stop_reason, tokens_in, tokens_out = SpendLedger._resolve(
            self._admitted(), Settled(Decimal(0), 100, 10)
        )

        assert (status, stop_reason, tokens_in, tokens_out) == ("settled", None, 100, 10)
        assert spent == Decimal(0)

    async def test_a_cost_unknown_stops_it_which_is_why_a_free_call_must_settle_as_zero(
        self,
    ) -> None:
        _, _, stop_reason, _, _ = SpendLedger._resolve(self._admitted(), CostUnknown())

        assert stop_reason == "cost_unknown"
