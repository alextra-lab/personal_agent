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
from pathlib import Path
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
    Failed,
    Refusal,
    Settled,
    SpendLedger,
    TimedOut,
    _token_refusal,
)
from personal_agent.dev_broker.model_route import (
    _BYTES_PER_PROMPT_TOKEN,
    ModelRoute,
    build_model_app,
    prompt_payload_bytes,
)
from personal_agent.dev_broker.request_filter import clean_messages
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.llm_client.models import ModelDefinition
from personal_agent.llm_client.types import LLMResponse
from personal_agent.telemetry.trace import TraceContext

from .fakes import FakeClock, FakeDispatcher, FakeLedger, llm_response

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-1"
_QWEN4 = "qwen4-35b-a3b"
_PAID = "deepseek-v4.1-flash-scaleway"
_REPO = Path(__file__).resolve().parents[3]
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


class TestAFreeModelNeverEndsAsCostUnknown:
    """FRE-1864 review: only the success branch passed `free`. Every other path must too."""

    async def test_an_error_after_the_answer_does_not_stop_the_job(self) -> None:
        """A parse error on a malformed tool call is not an LLMClientError: it was CostUnknown."""

        async def broken(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise ValueError("malformed tool call arguments")

        setup = _Setup(dispatcher=FakeDispatcher(broken))

        response = await setup.post()

        assert response.status_code == 502
        [(_, outcome)] = setup.ledger.settled
        assert not isinstance(outcome, CostUnknown)
        assert outcome == Failed()

    async def test_a_timeout_raised_inside_the_call_does_not_stop_the_job_either(self) -> None:
        async def stall(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise TimeoutError("command timeout")

        setup = _Setup(dispatcher=FakeDispatcher(stall))

        await setup.post()

        [(_, outcome)] = setup.ledger.settled
        assert not isinstance(outcome, CostUnknown)

    async def test_a_paid_model_keeps_cost_unknown_after_the_same_error(self) -> None:
        async def broken(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise ValueError("malformed tool call arguments")

        setup = _Setup(_PAID, dispatcher=FakeDispatcher(broken))

        await setup.post()

        [(_, outcome)] = setup.ledger.settled
        assert outcome == CostUnknown()

    async def test_the_failure_of_a_free_call_leaves_the_token_running(self) -> None:
        _, _, stop_reason, _, _ = SpendLedger._resolve(
            Admitted(uuid4(), uuid4(), uuid4(), uuid4(), Decimal(0)), Failed()
        )
        assert stop_reason is None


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

        config = load_broker_config().model_copy(update={"local_call_timeout_seconds": 0.05})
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


def _config(**update: Any) -> BrokerConfig:
    return load_broker_config().model_copy(update=update)


class TestTheLocalRouteHasItsOwnLimits:
    """FRE-1983: 32,768 output tokens and 720 s for a local model; paid routes keep theirs."""

    def test_the_committed_values(self) -> None:
        config = load_broker_config()
        assert config.local_max_output_tokens == 32768
        assert config.local_call_timeout_seconds == 720
        assert config.local_prompt_window_tokens == 80000
        assert config.local_max_concurrent_calls == 1
        # The paid bounds are unchanged.
        assert config.max_output_tokens == 8192
        assert config.call_timeout_seconds == 150

    def test_a_full_window_of_prefill_and_a_full_output_fit_the_deadline(self) -> None:
        """A full window at about 1.2 ms a token, then a full output at about 57 tok/s (the slow end)."""
        config = load_broker_config()
        needed = config.local_prompt_window_tokens * 0.0012 + config.local_max_output_tokens / 57
        assert needed < config.local_call_timeout_seconds

    @pytest.mark.parametrize(
        ("model", "asked", "expected"),
        [
            (_QWEN4, None, 32768),
            (_QWEN4, 100_000, 32768),
            (_QWEN4, 300, 300),
            (_PAID, None, 8192),
            (_PAID, 100_000, 8192),
        ],
    )
    async def test_the_output_cap_follows_the_route(
        self, model: str, asked: int | None, expected: int
    ) -> None:
        setup = _Setup(model)

        await setup.post(**({} if asked is None else {"max_tokens": asked}))

        request, _ = setup.dispatcher.calls[0]
        assert request.max_tokens == expected
        assert setup.ledger.reserved[0][2] == expected

    @pytest.mark.parametrize(
        ("model", "limit_name", "answered"),
        [(_QWEN4, "call_timeout_seconds", 200), (_PAID, "local_call_timeout_seconds", 504)],
    )
    async def test_the_deadline_follows_the_route(
        self, model: str, limit_name: str, answered: int
    ) -> None:
        """A call that takes 0.2 s: past the paid limit (0.05 s), inside the local one (5 s)."""

        async def slow(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            await asyncio.sleep(0.2)
            return llm_response()

        config = _config(call_timeout_seconds=0.05, local_call_timeout_seconds=5)
        setup = _Setup(model, dispatcher=FakeDispatcher(slow), config=config)

        response = await setup.post()

        assert response.status_code == answered

    async def test_a_local_call_past_its_own_deadline_is_timed_out(self) -> None:
        async def hang(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            await asyncio.sleep(30)
            return llm_response()

        config = _config(call_timeout_seconds=150, local_call_timeout_seconds=0.05)
        setup = _Setup(dispatcher=FakeDispatcher(hang), config=config)

        response = await setup.post()

        assert response.status_code == 504
        assert [outcome for _, outcome in setup.ledger.settled] == [TimedOut()]


def _big(bytes_: int) -> list[dict[str, str]]:
    return [{"role": "user", "content": "x" * bytes_}]


class TestAPromptAboveTheWindowIsRefused:
    """FRE-1864 review: a clear 4xx, so that OpenCode compacts and does not retry the same prompt."""

    async def test_a_prompt_above_the_window_is_a_400_with_the_openai_code(self) -> None:
        setup = _Setup(config=_config(local_prompt_window_tokens=1000))

        response = await setup.post(messages=_big(4000))  # about 1,334 tokens at 3 bytes each

        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == "context_length_exceeded"
        assert "maximum context length is 1000 tokens" in error["message"]
        assert setup.ledger.reserved == []
        assert setup.dispatcher.calls == []

    async def test_a_prompt_inside_the_window_goes_through(self) -> None:
        setup = _Setup(config=_config(local_prompt_window_tokens=1000))

        response = await setup.post(messages=_big(2000))  # about 667 tokens

        assert response.status_code == 200

    async def test_the_estimate_is_not_the_worst_case_bound(self) -> None:
        """The estimate is 3 bytes a token, not the worst-case bound of 1 byte a token.

        The bound would refuse at about 96 KB. A 200 KB prompt is about 67,000 tokens, inside the
        80,000 window.
        """
        setup = _Setup()

        response = await setup.post(messages=_big(200_000))

        assert response.status_code == 200

    async def test_a_paid_model_has_no_window_check(self) -> None:
        setup = _Setup(_PAID, config=_config(local_prompt_window_tokens=10))

        response = await setup.post(messages=_big(4000))

        assert response.status_code == 200


class TestTheLocalLimitsFitTheContextOfTheModel:
    """FRE-1983: the largest prompt and the largest output fit the model's context together."""

    def test_the_chat_keeps_the_catalog_cap_of_16384(self) -> None:
        """The job route has its own output limit. The catalog value binds the chat and is unchanged."""
        assert load_model_config().models[_QWEN4].max_tokens == 16384

    def test_a_prompt_at_the_window_plus_the_largest_output_fits_the_context(self) -> None:
        """The largest admitted prompt and the largest output fit the pool.

        The estimate counts 3 bytes a token. Dense JSON runs at 2.5, so a prompt that the check
        admits can hold 1.2 times the window in real tokens. Add the template overhead and the output.
        """
        config = load_broker_config()
        context = load_model_config().models[_QWEN4].context_length
        densest_bytes_per_token = 2.5
        worst_prompt = (
            config.local_prompt_window_tokens * _BYTES_PER_PROMPT_TOKEN / densest_bytes_per_token
        )
        assert (
            worst_prompt + config.prompt_overhead_tokens + config.local_max_output_tokens <= context
        )

    def test_opencode_is_told_the_same_window_and_output(self) -> None:
        """OpenCode compacts against its own limit: it must be the route's, or the route refuses first."""
        config = load_broker_config()
        text = (_REPO / "docker" / "dev-agent" / "opencode.json").read_text(encoding="utf-8")
        limit = json.loads(text)["provider"]["seshat"]["models"][_QWEN4]["limit"]
        assert limit == {
            "context": config.local_prompt_window_tokens,
            "output": config.local_max_output_tokens,
        }

    def test_opencode_waits_for_the_answer_longer_than_the_broker_does(self) -> None:
        """OpenCode 2.6.6 gives up after `headerTimeout` (default 300 s) and sends the call again.

        The broker sends no header until the model's answer is complete, so a long call would be
        aborted and repeated while the first still runs. Measured on the pinned image, FRE-1983.
        """
        config = load_broker_config()
        text = (_REPO / "docker" / "dev-agent" / "opencode.json").read_text(encoding="utf-8")
        options = json.loads(text)["provider"]["seshat"]["options"]
        assert options["headerTimeout"] / 1000 > config.local_call_timeout_seconds

    async def test_a_prompt_at_the_window_goes_through_and_one_token_above_is_refused(self) -> None:
        """The committed window, not a small one: the route refuses at 3 bytes a token above it."""
        config = load_broker_config()
        edge = config.local_prompt_window_tokens * _BYTES_PER_PROMPT_TOKEN
        base = prompt_payload_bytes(clean_messages(_big(0)), None)

        at_edge = await _Setup().post(messages=_big(edge + _BYTES_PER_PROMPT_TOKEN - 1 - base))
        above = await _Setup().post(messages=_big(edge + _BYTES_PER_PROMPT_TOKEN - base))

        assert at_edge.status_code == 200
        assert above.status_code == 400
        assert above.json()["error"]["code"] == "context_length_exceeded"

    async def test_a_local_call_carries_its_own_deadline_to_the_client_and_a_paid_call_none(
        self,
    ) -> None:
        local = _Setup()
        paid = _Setup(_PAID)

        await local.post()
        await paid.post()

        assert local.dispatcher.calls[0][0].timeout_seconds == 720
        assert paid.dispatcher.calls[0][0].timeout_seconds is None


async def _within(awaitable: Any) -> Any:
    """Fail a test that would wait for ever (a second call that is not held back)."""
    return await asyncio.wait_for(awaitable, timeout=5)


class TestTheBrokerHoldsOneLocalSlot:
    """FRE-1864 review: the gateway's primary model shares the three server slots."""

    @staticmethod
    def _gated() -> tuple[asyncio.Event, asyncio.Event, FakeDispatcher]:
        started, release = asyncio.Event(), asyncio.Event()

        async def gated(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            started.set()
            await release.wait()
            return llm_response()

        return started, release, FakeDispatcher(gated)

    async def test_a_second_local_call_waits_and_is_refused_as_busy(self) -> None:
        started, release, dispatcher = self._gated()
        setup = _Setup(dispatcher=dispatcher)
        setup.route._slot_wait_seconds = 0.05

        first = asyncio.create_task(setup.post())
        await _within(started.wait())
        try:
            second = await _within(setup.post())
        finally:
            release.set()
        first_response = await _within(first)

        assert second.status_code == 429
        assert second.json()["error"]["code"] == "model_busy"
        assert first_response.status_code == 200
        assert len(setup.dispatcher.calls) == 1
        assert len(setup.ledger.reserved) == 1  # the refused call reserved nothing

    async def test_the_second_call_runs_when_the_first_ends_in_time(self) -> None:
        started, release, dispatcher = self._gated()
        setup = _Setup(dispatcher=dispatcher)
        setup.route._slot_wait_seconds = 5

        first = asyncio.create_task(setup.post())
        await _within(started.wait())
        second = asyncio.create_task(setup.post())
        await asyncio.sleep(0.05)
        release.set()

        release_all = (await _within(first)).status_code, (await _within(second)).status_code
        assert release_all == (200, 200)

    async def test_the_slot_comes_back_after_a_failed_call(self) -> None:
        async def broken(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            raise ValueError("boom")

        setup = _Setup(dispatcher=FakeDispatcher(broken))
        setup.route._slot_wait_seconds = 0.05

        assert (await setup.post()).status_code == 502
        assert (await setup.post()).status_code == 502  # not 429: the slot was released

    async def test_paid_calls_are_not_limited(self) -> None:
        started, release, dispatcher = self._gated()
        setup = _Setup(_PAID, dispatcher=dispatcher)
        setup.route._slot_wait_seconds = 0.05

        first = asyncio.create_task(setup.post())
        await _within(started.wait())
        second = asyncio.create_task(setup.post())
        await asyncio.sleep(0.05)
        release.set()

        release_all = (await _within(first)).status_code, (await _within(second)).status_code
        assert release_all == (200, 200)
