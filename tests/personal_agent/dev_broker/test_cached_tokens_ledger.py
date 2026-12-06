# ruff: noqa: D101, D102, D103
"""The cache-read count of a call in ``dev_job_calls`` (FRE-1831 AC-1).

Runs on the test stack as the broker's own role (migration 0048 applied). The count is telemetry:
a write that fails must never fail the settle (the spend is the record).
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.dev_broker.ledger import Admitted, Settled, SpendLedger
from personal_agent.dev_broker.tokens import hash_token, issue_job_token
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

from .conftest import delete_job_rows

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MODEL = "glm-5.3-scaleway"


class _Job:
    def __init__(self, job_id: UUID, token: str, now: datetime) -> None:
        self.job_id = job_id
        self.token_hash = hash_token(token)
        self.now = now


@pytest_asyncio.fixture
async def job(admin_pool: asyncpg.Pool) -> AsyncIterator[_Job]:
    now = datetime(random.randint(2200, 9000), random.randint(1, 12), 15, 12, tzinfo=timezone.utc)
    job_id = uuid4()
    token = await issue_job_token(
        admin_pool,
        job_id=job_id,
        model_key=_MODEL,
        trace_id=uuid4(),
        session_id=uuid4(),
        expires_at=now + timedelta(days=60),
        job_cap_usd=Decimal("5"),
    )
    try:
        yield _Job(job_id, token, now)
    finally:
        await delete_job_rows(admin_pool, job_id)
        await admin_pool.execute(
            "DELETE FROM dev_month_spend WHERE month_start = $1", now.replace(day=1).date()
        )


async def _admit(ledger: SpendLedger, job: _Job) -> Admitted:
    admitted = await ledger.reserve(
        token_hash=job.token_hash,
        model_key=_MODEL,
        amount_usd=Decimal("1"),
        prompt_token_bound=100,
        max_output_tokens=50,
        now=job.now,
    )
    assert isinstance(admitted, Admitted)
    return admitted


async def _row(pool: asyncpg.Pool, admitted: Admitted) -> asyncpg.Record:
    row = await pool.fetchrow(
        "SELECT status, settled_usd, input_tokens, output_tokens, cached_tokens "
        "FROM dev_job_calls WHERE call_id = $1",
        admitted.call_id,
    )
    assert row is not None
    return row


@pytest.mark.parametrize("cached", [64, 0, None])
async def test_the_settle_stores_the_count_the_provider_reported(
    broker_pool: asyncpg.Pool, job: _Job, cached: int | None
) -> None:
    ledger = SpendLedger(broker_pool, month_cap_usd=Decimal("35.4"))
    admitted = await _admit(ledger, job)

    await ledger.settle(admitted, Settled(Decimal("0.02"), 1200, 40, cached), now=job.now)

    row = await _row(broker_pool, admitted)
    assert row["status"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (1200, 40)
    assert row["cached_tokens"] == cached  # None stays NULL, 0 stays 0


async def test_a_refused_count_never_fails_the_settle(broker_pool: asyncpg.Pool, job: _Job) -> None:
    """The column refuses a negative count. The spend and the status still commit."""
    ledger = SpendLedger(broker_pool, month_cap_usd=Decimal("35.4"))
    admitted = await _admit(ledger, job)

    await ledger.settle(admitted, Settled(Decimal("0.02"), 1200, 40, -5), now=job.now)

    row = await _row(broker_pool, admitted)
    assert row["status"] == "settled"
    assert row["settled_usd"] == Decimal("0.02")
    assert row["cached_tokens"] is None
    committed = await broker_pool.fetchval(
        "SELECT committed_usd FROM dev_job_spend WHERE job_id = $1", job.job_id
    )
    assert committed == Decimal("0.02")


async def test_a_missing_column_never_fails_the_settle(
    broker_pool: asyncpg.Pool, job: _Job
) -> None:
    """The deploy order: the broker image runs before the migration. The column is renamed away."""
    ledger = SpendLedger(broker_pool, month_cap_usd=Decimal("35.4"))
    admitted = await _admit(ledger, job)
    ddl = await asyncpg.connect(_normalize_asyncpg_dsn(settings.database_admin_url))
    await ddl.execute("ALTER TABLE dev_job_calls RENAME COLUMN cached_tokens TO cached_gone")
    try:
        await ledger.settle(admitted, Settled(Decimal("0.02"), 1200, 40, 64), now=job.now)
        row = await broker_pool.fetchrow(
            "SELECT status, settled_usd FROM dev_job_calls WHERE call_id = $1", admitted.call_id
        )
    finally:
        await ddl.execute("ALTER TABLE dev_job_calls RENAME COLUMN cached_gone TO cached_tokens")
        await ddl.close()

    assert row is not None
    assert (row["status"], row["settled_usd"]) == ("settled", Decimal("0.02"))
