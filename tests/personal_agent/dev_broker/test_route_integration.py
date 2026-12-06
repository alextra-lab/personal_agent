# ruff: noqa: D102
"""The model route end to end on the test stack (FRE-1683 AC-1, AC-4, AC-6).

AC-1 and AC-6 drive ten parallel requests through the HTTP app, with the real ledger as the
broker's own role and a fake provider. AC-4 drives a call that hangs through the real
``LiteLLMClient`` and the real ``CostGate``: only ``litellm.acompletion`` is replaced.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import httpx
import litellm
import pytest
import pytest_asyncio
from litellm import ModelResponse
from litellm.types.utils import PromptTokensDetailsWrapper, Usage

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
from personal_agent.dev_broker.dispatch import LiteLLMDispatcher, ModelRequest
from personal_agent.dev_broker.ledger import SpendLedger
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.tokens import issue_job_token
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.llm_client.types import LLMResponse
from personal_agent.telemetry.trace import TraceContext

from .conftest import delete_job_rows
from .fakes import FakeClock, FakeDispatcher, llm_response

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MODEL = "deepseek-v4.1-flash-scaleway"
# A month in the far future keeps the month counter of these tests apart from real data.
_NOW = datetime(2911, 3, 10, 12, 0, tzinfo=timezone.utc)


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
        job_cap_usd=Decimal("2.36"),
    )
    try:
        yield _Job(job_id, trace_id, token)
    finally:
        await delete_job_rows(admin_pool, job_id)
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", _NOW.date().replace(day=1)
        )


def _request(token: str) -> tuple[bytes, dict[str, str]]:
    body = {"model": _MODEL, "messages": [{"role": "user", "content": "fix the page"}]}
    return json.dumps(body).encode(), {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


async def test_ten_parallel_calls_never_pass_the_job_cap(
    broker_pool: asyncpg.Pool, admin_pool: asyncpg.Pool, job: _Job
) -> None:
    """AC-1 and AC-6: the cap is the EUR 0.05 equivalent, and each call has one ledger row."""
    cap = Decimal("0.05") * Decimal("1.18")
    await admin_pool.execute(
        "UPDATE dev_job_tokens SET job_cap_usd = $2 WHERE job_id = $1", job.job_id, cap
    )

    async def provider(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
        await asyncio.sleep(0.05)  # keep the calls in flight together
        return llm_response(cost_usd=0.0002)

    dispatcher = FakeDispatcher(provider)
    route = ModelRoute(
        config=load_broker_config(),
        ledger=SpendLedger(broker_pool, month_cap_usd=Decimal("35.40")),
        dispatcher=dispatcher,
        catalog=load_model_config().models,
        clock=FakeClock(_NOW),
    )
    content, headers = _request(job.token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post("/v1/chat/completions", content=content, headers=headers)
                for _ in range(10)
            )
        )

    statuses = sorted(r.status_code for r in responses)
    admitted = statuses.count(200)
    assert admitted >= 1
    # A refusal while the admitted calls are in flight is temporary (429 cap_busy).
    assert set(statuses) <= {200, 429}
    rows = await broker_pool.fetch(
        "SELECT reserved_usd, status FROM dev_job_calls WHERE job_id = $1", job.job_id
    )
    reserved_total = sum((row["reserved_usd"] for row in rows), Decimal(0))
    assert reserved_total <= cap, f"admitted reservations {reserved_total} pass the cap {cap}"
    # AC-6: one row per dispatched call, and no row for a refused one.
    assert len(dispatcher.calls) == admitted == len(rows)
    assert {row["status"] for row in rows} == {"settled"}
    token = await broker_pool.fetchrow(
        "SELECT status, stop_reason FROM dev_job_tokens WHERE job_id = $1", job.job_id
    )
    # The admitted calls settled at a fraction of their worst case, so the job is not done.
    assert (token["status"], token["stop_reason"]) == ("active", None)


@pytest_asyncio.fixture
async def dev_agent_gate() -> AsyncIterator[CostGate]:
    """A real cost gate on the test stack with the dev_agent role, set as the process gate."""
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


async def test_a_call_held_past_the_limit_settles_before_the_gate_ttl(
    broker_pool: asyncpg.Pool,
    admin_pool: asyncpg.Pool,
    job: _Job,
    dev_agent_gate: CostGate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-4: the call is ended at the limit; the dev_agent reservation never reaches expired."""
    # The route's deadline is a real asyncio.Timeout, but it expires only once the call is in
    # flight. A wall-clock limit also had to cover respond()'s work before the gate reserves,
    # which took 555 ms on a CI runner: the limit then fired inside gate.reserve, with no row.
    real_timeout = asyncio.timeout
    deadlines: list[asyncio.Timeout] = []

    def held_deadline(delay: float | None) -> asyncio.Timeout:
        if delay != config.call_timeout_seconds:
            return real_timeout(delay)
        deadline = real_timeout(None)
        deadlines.append(deadline)
        return deadline

    async def hang(**_kwargs: object) -> None:
        [deadline] = deadlines
        deadline.reschedule(asyncio.get_running_loop().time())  # the limit is reached now
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "timeout", held_deadline)

    monkeypatch.setattr(settings, "scaleway_secret_key", "test-key")
    # CI has no budget.yaml (it is gitignored); respond() reads the role's estimate from it.
    example = repo_root() / "config" / "governance" / "budget.yaml.example"
    monkeypatch.setattr(
        "personal_agent.cost_gate.load_budget_config", lambda: load_budget_config(example)
    )
    register_model_pricing(load_model_config())
    config = load_broker_config().model_copy(update={"call_timeout_seconds": 0.5})
    route = ModelRoute(
        config=config,
        ledger=SpendLedger(broker_pool, month_cap_usd=Decimal("35.4")),
        dispatcher=LiteLLMDispatcher([_MODEL]),
        catalog=load_model_config().models,
        clock=FakeClock(_NOW),
    )
    content, headers = _request(job.token)
    try:
        with patch("litellm.acompletion", side_effect=hang):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=build_model_app(route)),
                base_url="http://broker",
            ) as client:
                response = await client.post(
                    "/v1/chat/completions", content=content, headers=headers
                )

        assert response.status_code == 504
        reservations = await admin_pool.fetch(
            "SELECT role, status, amount_usd, actual_cost_usd FROM budget_reservations "
            "WHERE trace_id = $1",
            job.trace_id,
        )
        assert [r["role"] for r in reservations] == ["dev_agent"]
        [reservation] = reservations
        # Settled at the estimate, now, by the cancellation branch: not active, not expired.
        assert reservation["status"] == "committed"
        assert reservation["actual_cost_usd"] == reservation["amount_usd"]
        call = await broker_pool.fetchrow(
            "SELECT status, reserved_usd, settled_usd FROM dev_job_calls WHERE job_id = $1",
            job.job_id,
        )
        assert call["status"] == "timed_out"
        assert call["settled_usd"] == call["reserved_usd"]
    finally:
        await admin_pool.execute(
            "DELETE FROM budget_reservations WHERE trace_id = $1", job.trace_id
        )
        await admin_pool.execute("DELETE FROM budget_counters WHERE role = 'dev_agent'")


_OWNER_MODELS = ("glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol")


@pytest.mark.parametrize("token_model", _OWNER_MODELS)
async def test_a_job_token_is_valid_for_its_own_model_and_for_no_other_route(
    broker_pool: asyncpg.Pool, admin_pool: asyncpg.Pool, token_model: str
) -> None:
    """FRE-1808 AC-2: the real ledger refuses a token on the route of another model."""
    job_id = uuid4()
    token = await issue_job_token(
        admin_pool,
        job_id=job_id,
        model_key=token_model,
        trace_id=uuid4(),
        session_id=uuid4(),
        expires_at=_NOW + timedelta(days=1),
        job_cap_usd=Decimal("2.36"),
    )
    dispatcher = FakeDispatcher()
    route = ModelRoute(
        config=load_broker_config(),
        ledger=SpendLedger(broker_pool, month_cap_usd=Decimal("35.4")),
        dispatcher=dispatcher,
        catalog=load_model_config().models,
        clock=FakeClock(_NOW),
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
        ) as client:
            statuses = {}
            for asked in _OWNER_MODELS:
                body = {"model": asked, "messages": [{"role": "user", "content": "hi"}]}
                response = await client.post(
                    "/v1/chat/completions", content=json.dumps(body).encode(), headers=headers
                )
                statuses[asked] = response.status_code
        assert statuses == {m: 200 if m == token_model else 403 for m in _OWNER_MODELS}
        assert [call[0].model_key for call in dispatcher.calls] == [token_model]
    finally:
        await delete_job_rows(admin_pool, job_id)
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", _NOW.date().replace(day=1)
        )


def _litellm_highest_cost(model_key: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    """What litellm bills a call at the highest cost that its size allows.

    Every prompt token is a five-minute cache write and the answer fills ``max_tokens``. litellm
    picks the tier from ``prompt_tokens`` itself, so this does not share a line with the broker.
    """
    entry = load_model_config().models[model_key]
    usage = Usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    usage.prompt_tokens_details = PromptTokensDetailsWrapper(cache_creation_tokens=prompt_tokens)
    cost = litellm.completion_cost(
        completion_response=ModelResponse(model=entry.id, usage=usage),
        model=f"{entry.provider}/{entry.id}",
    )
    assert cost > 0
    # The cost of a settled call is rounded to the micro-dollar, as actual_cost_for_response does.
    return Decimal(str(cost)).quantize(Decimal("0.000001"))


@pytest.mark.parametrize(
    ("model_key", "bounds", "statuses"),
    [
        # Sonnet has no tier. Small Sol calls reserve at the lower tier, so the job makes many
        # of them before it reaches the cap (None: the cap ends the run).
        ("claude_sonnet", [61_000] * 40, None),
        ("gpt-6.1-sol", [61_000] * 40, None),
        # Both sides of the 272,000 boundary. The lower call reserves $0.762, the upper $1.483.
        # The job cap is $2.36: one of each fits (in either order), a third call of the lower
        # size does not, and two upper calls do not.
        ("gpt-6.1-sol", [272_000, 272_001, 272_000], [200, 200, 403]),
        ("gpt-6.1-sol", [272_001, 272_000, 272_000], [200, 200, 403]),
        ("gpt-6.1-sol", [272_001, 272_001], [200, 403]),
        # One call above the tier first, then small calls until the cap ends the job.
        ("gpt-6.1-sol", [300_000] + [61_000] * 10, None),
    ],
)
async def test_calls_at_the_highest_price_never_pass_the_job_cap(
    broker_pool: asyncpg.Pool,
    admin_pool: asyncpg.Pool,
    model_key: str,
    bounds: list[int],
    statuses: list[int] | None,
) -> None:
    """FRE-1808 review C, FRE-1810 AC-2 and AC-3: the job cap holds at each tier.

    Each call settles at the highest price that litellm bills for a prompt of its size (all
    input as cache writes, the full output). If the reservation were below that, a call would
    settle above it (``cost_unknown``) and the job could pass the cap by the difference. The real
    ledger decides each call.
    """
    from personal_agent.dev_broker.model_route import prompt_token_bound

    config = load_broker_config()
    cap = Decimal("2.36")  # the old start cap: the bounds below were chosen for it
    job_id = uuid4()
    token = await issue_job_token(
        admin_pool,
        job_id=job_id,
        model_key=model_key,
        trace_id=uuid4(),
        session_id=uuid4(),
        expires_at=_NOW + timedelta(days=1),
        job_cap_usd=cap,
    )
    seen_bounds: list[int] = []

    async def highest_tier(request: ModelRequest, _t: TraceContext) -> LLMResponse:
        bound = prompt_token_bound(request.messages, request.tools, config.prompt_overhead_tokens)
        seen_bounds.append(bound)
        cost = _litellm_highest_cost(model_key, bound, request.max_tokens)
        return llm_response(cost_usd=float(cost))

    route = ModelRoute(
        config=config,
        ledger=SpendLedger(broker_pool, month_cap_usd=Decimal("35.4")),
        dispatcher=FakeDispatcher(highest_tier),
        catalog=load_model_config().models,
        clock=FakeClock(_NOW),
    )
    empty = prompt_token_bound(
        [{"role": "user", "content": ""}], None, config.prompt_overhead_tokens
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
        ) as client:
            got = []
            bodies = []
            for bound in bounds:
                body = {
                    "model": model_key,
                    "messages": [{"role": "user", "content": "x" * (bound - empty)}],
                }
                response = await client.post(
                    "/v1/chat/completions", content=json.dumps(body).encode(), headers=headers
                )
                got.append(response.status_code)
                bodies.append(response.text[:200])
                if statuses is None and response.status_code != 200:
                    break
        rows = await broker_pool.fetch(
            "SELECT reserved_usd, settled_usd, status FROM dev_job_calls WHERE job_id = $1",
            job_id,
        )
        spend = await broker_pool.fetchrow(
            "SELECT committed_usd, reserved_usd FROM dev_job_spend WHERE job_id = $1", job_id
        )
        token_row = await broker_pool.fetchrow(
            "SELECT status, stop_reason FROM dev_job_tokens WHERE job_id = $1", job_id
        )
        if statuses is None:
            assert got[-1] == 403, f"the job must reach its cap inside the sequence {bodies}"
            assert len(rows) >= 2, bodies
        else:
            assert got == statuses
        # The sizes are the ones that the test names: the boundary cases sit on the boundary.
        assert seen_bounds == [b for b, s in zip(bounds, got, strict=False) if s == 200]
        assert {row["status"] for row in rows} == {"settled"}  # none above its reservation
        assert all(row["settled_usd"] <= row["reserved_usd"] for row in rows)
        assert spend["committed_usd"] <= cap
        assert (token_row["status"], token_row["stop_reason"]) != ("stopped", "cost_unknown")
    finally:
        await delete_job_rows(admin_pool, job_id)
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", _NOW.date().replace(day=1)
        )


@pytest.mark.parametrize("model_key", ["glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol"])
async def test_a_job_approved_with_a_model_runs_every_call_on_that_model(
    admin_pool: asyncpg.Pool, broker_pool: asyncpg.Pool, model_key: str
) -> None:
    """FRE-1824, AC-16: a seeded approval for each model.

    The job row, the token and every ``dev_job_calls`` row name the model that the card chose.

    The job is created through the real store from a decision row that holds the model, the token
    is issued from the job row as the supervisor does, and the calls go through the model route.
    """
    from personal_agent.dev_agent.jobs import ApprovalEvidence, JobCreated, JobStore
    from personal_agent.dev_broker.clock import month_start

    session_id, request_id = uuid4(), f"fre1824-test-{uuid4()}"
    active = await admin_pool.fetchval(
        "SELECT 1 FROM dev_jobs WHERE state IN ('queued','running','awaiting_budget','checking','delivering') LIMIT 1"
    )
    if active:
        pytest.skip("a job is active on the test stack, so the one-job slot is taken")
    await admin_pool.execute(
        """
        INSERT INTO tool_approval_decisions
            (request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id, model_id)
        VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', 'approve', 't', $3)
        """,
        request_id,
        session_id,
        model_key,
    )
    created = await JobStore(admin_pool).create_approved_job(
        job_id=uuid4(),
        user_id=uuid4(),
        session_id=session_id,
        trace_id=uuid4(),
        approval=ApprovalEvidence(
            request_id=request_id,
            tool_call_id="call-1",
            tool="start_dev_job",
            args_hash="h",
            model_id=model_key,
        ),
        mode="build",
        task_text="Build a counter page.",
        model_id=model_key,
        month=month_start(_NOW),
        month_cap_usd=Decimal("1000000"),
    )
    assert isinstance(created, JobCreated), created
    job_row = created.job
    try:
        token = await issue_job_token(
            admin_pool,
            job_id=job_row.id,
            model_key=job_row.model_id,
            trace_id=job_row.trace_id,
            session_id=session_id,
            expires_at=_NOW + timedelta(days=1),
            job_cap_usd=Decimal("2.36"),
        )

        async def provider(_r: ModelRequest, _t: TraceContext) -> LLMResponse:
            return llm_response(cost_usd=0.0002)

        route = ModelRoute(
            config=load_broker_config(),
            ledger=SpendLedger(
                broker_pool, month_cap_usd=Decimal("35.40")
            ),
            dispatcher=FakeDispatcher(provider),
            catalog=load_model_config().models,
            clock=FakeClock(_NOW),
        )
        body = {"model": model_key, "messages": [{"role": "user", "content": "fix the page"}]}
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        statuses = []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_model_app(route)), base_url="http://broker"
        ) as client:
            for _ in range(2):
                response = await client.post(
                    "/v1/chat/completions", content=json.dumps(body).encode(), headers=headers
                )
                statuses.append(response.status_code)

        assert statuses == [200, 200]
        job_model = await admin_pool.fetchval(
            "SELECT model_id FROM dev_jobs WHERE id = $1", job_row.id
        )
        token_model = await broker_pool.fetchval(
            "SELECT model_key FROM dev_job_tokens WHERE job_id = $1", job_row.id
        )
        calls = await broker_pool.fetch(
            "SELECT model_key FROM dev_job_calls WHERE job_id = $1", job_row.id
        )
        assert job_model == token_model == model_key
        assert len(calls) == 2
        assert {row["model_key"] for row in calls} == {model_key}
    finally:
        await delete_job_rows(admin_pool, job_row.id)
        await admin_pool.execute("DELETE FROM dev_jobs WHERE id = $1", job_row.id)
        await admin_pool.execute(
            "DELETE FROM tool_approval_decisions WHERE request_id = $1", request_id
        )
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", _NOW.date().replace(day=1)
        )
