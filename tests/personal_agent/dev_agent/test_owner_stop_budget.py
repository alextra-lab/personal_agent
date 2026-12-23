# ruff: noqa: D101, D102, D103, D107
"""The owner stops a running job (ADR-0159 Amendment 2, A6; FRE-1948).

The file name holds ``budget`` so that the CI filter of the integration job (``dev_agent and
budget``) runs it: a stop is the owner's spend control, and the tests need the test database.

The store runs on the test stack. Docker, the agent and the pipeline are fakes. The first group
tests the request on its own. The second group runs a supervisor on a manual clock and checks that
the stop ends the job as ``stopped_by_owner`` with the work saved.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.delegation.protocols import DelegationOutcome, DelegationPackage
from personal_agent.dev_agent.budget import Extended
from personal_agent.dev_agent.jobs import END_STATES, DevJob, JobStore
from personal_agent.dev_agent.owner_stop import request_owner_stop
from personal_agent.dev_agent.supervisor import JobSupervisor, SupervisorPolicy
from personal_agent.dev_broker.tokens import issue_job_token

from .conftest import MakeJob
from .supervisor_fakes import (
    FakeAdapter,
    FakeLauncher,
    ManualClock,
    RecordingPipeline,
    adapter_factory,
    block_forever,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_FAST = SupervisorPolicy(
    budget_poll_seconds=2.0,
    pause_grace_seconds=0.05,
    interrupt_wait_seconds=1.0,
    db_retry_seconds=0.01,
)


async def _stop(pool: asyncpg.Pool, job: DevJob, **overrides: object) -> str:
    values: dict[str, object] = {
        "job_id": job.id,
        "session_id": job.session_id,
        "user_id": job.user_id,
    }
    values.update(overrides)
    return await request_owner_stop(pool, now=datetime.now(timezone.utc), **values)  # type: ignore[arg-type]


async def _token(pool: asyncpg.Pool, job: DevJob, *, status: str = "active") -> None:
    await issue_job_token(
        pool,
        job_id=job.id,
        model_key=job.model_id,
        trace_id=job.trace_id,
        session_id=job.session_id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        job_cap_usd=Decimal("5"),
    )
    if status == "paused":
        await pool.execute(
            "UPDATE dev_job_tokens SET status = 'paused', pause_reason = 'budget_step',"
            " pause_job_overflow_usd = 0.43, pause_month_overflow_usd = 0, pause_month = $2,"
            " paused_at = NOW() WHERE job_id = $1",
            job.id,
            datetime.now(timezone.utc).date().replace(year=2200),
        )
    elif status != "active":
        await pool.execute(
            "UPDATE dev_job_tokens SET status = $2 WHERE job_id = $1", job.id, status
        )


async def _token_row(pool: asyncpg.Pool, job_id: UUID) -> tuple[str, str | None]:
    row = await pool.fetchrow(
        "SELECT status, stop_reason FROM dev_job_tokens WHERE job_id = $1", job_id
    )
    return row["status"], row["stop_reason"]


class TestTheRequest:
    async def test_a_stop_sets_the_token_to_stopped_with_the_owner_reason(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job)
        assert await _stop(admin_pool, job) == "accepted"
        assert await _token_row(admin_pool, job.id) == ("stopped", "owner_stop")

    async def test_a_stop_during_the_budget_question_is_accepted(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job, status="paused")
        assert await _stop(admin_pool, job) == "accepted"
        assert await _token_row(admin_pool, job.id) == ("stopped", "owner_stop")

    async def test_a_second_stop_changes_nothing_and_says_so(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job)
        assert await _stop(admin_pool, job) == "accepted"
        before = await admin_pool.fetchrow("SELECT * FROM dev_job_tokens WHERE job_id = $1", job.id)
        assert await _stop(admin_pool, job) == "already_stopped"
        after = await admin_pool.fetchrow("SELECT * FROM dev_job_tokens WHERE job_id = $1", job.id)
        assert dict(before) == dict(after)

    async def test_a_stop_after_the_broker_stopped_the_token_keeps_the_broker_reason(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job)
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cap_reached'"
            " WHERE job_id = $1",
            job.id,
        )
        assert await _stop(admin_pool, job) == "already_stopped"
        assert await _token_row(admin_pool, job.id) == ("stopped", "cap_reached")

    @pytest.mark.parametrize("state", sorted(s.value for s in END_STATES))
    async def test_a_stop_after_the_end_changes_nothing_and_says_so(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob, state: str
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job, status="revoked")
        await admin_pool.execute(
            "UPDATE dev_jobs SET state = $2, ended_at = NOW() WHERE id = $1", job.id, state
        )
        assert await _stop(admin_pool, job) == "already_ended"
        assert await _token_row(admin_pool, job.id) == ("revoked", None)
        assert (
            await admin_pool.fetchval("SELECT state FROM dev_jobs WHERE id = $1", job.id)
        ) == state

    @pytest.mark.parametrize("state", ["checking", "delivering"])
    async def test_a_stop_after_the_agent_stopped_says_the_job_is_finishing(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob, state: str
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job, status="revoked")
        await admin_pool.execute("UPDATE dev_jobs SET state = $2 WHERE id = $1", job.id, state)
        assert await _stop(admin_pool, job) == "finishing"
        assert await _token_row(admin_pool, job.id) == ("revoked", None)

    async def test_a_job_with_no_token_yet_says_not_started(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        assert await _stop(admin_pool, job) == "not_started"
        assert (
            await admin_pool.fetchval("SELECT state FROM dev_jobs WHERE id = $1", job.id)
        ) == "queued"

    async def test_the_job_of_another_user_is_refused_and_nothing_changes(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _token(admin_pool, job)
        assert await _stop(admin_pool, job, user_id=uuid4()) == "not_found"
        assert await _stop(admin_pool, job, session_id=uuid4()) == "not_found"
        assert await _stop(admin_pool, job, job_id=uuid4()) == "not_found"
        assert await _token_row(admin_pool, job.id) == ("active", None)


class H:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool
        self.docker = FakeLauncher()
        self.timeouts: list[float] = []
        self.adapters: list[FakeAdapter] = []
        self.supervisors: list[JobSupervisor] = []
        self.clock = ManualClock()

    def supervisor(
        self,
        behaviour: Callable[[DelegationPackage, float], Awaitable[DelegationOutcome]],
        pipeline: RecordingPipeline,
    ) -> JobSupervisor:
        sup = JobSupervisor(
            store=JobStore(self.pool),
            launcher=self.docker,
            adapter_factory=adapter_factory(behaviour, self.timeouts, None, self.adapters),
            pipeline=pipeline,
            policy=_FAST,
            clock=self.clock,
            owner="sup-a",
        )
        self.supervisors.append(sup)
        return sup

    async def row(self, job_id: UUID) -> asyncpg.Record:
        return await self.pool.fetchrow(
            "SELECT state, failure_reason FROM dev_jobs WHERE id = $1", job_id
        )

    async def wait_for(self, check: Callable[[], Awaitable[bool]]) -> None:
        async with asyncio.timeout(10):
            while not await check():
                await asyncio.sleep(0.02)

    async def wait_token(self, job_id: UUID) -> None:
        async def exists() -> bool:
            return await self.pool.fetchval(
                "SELECT 1 FROM dev_job_tokens WHERE job_id = $1", job_id
            )

        await self.wait_for(exists)

    async def advance_until_done(self, sup: JobSupervisor, step: float = 10.0) -> None:
        async with asyncio.timeout(15):
            while sup._current is not None and not sup._current.done():
                await self.clock.advance(step)


@pytest_asyncio.fixture
async def h(admin_pool: asyncpg.Pool) -> AsyncIterator[H]:
    harness = H(admin_pool)
    yield harness
    for sup in harness.supervisors:
        await sup.stop()


class TestTheJobEnds:
    async def test_a_running_job_ends_stopped_by_the_owner_with_the_work_saved(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC 2 and 3: model calls stop at once, the work is saved, the end state is the owner's."""
        job = await make_job()
        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor(block_forever, pipeline)
        await sup.scan_once()
        await h.wait_token(job.id)

        assert await _stop(h.pool, job) == "accepted"
        # The broker refuses the next call from this moment: the token is no longer `active`.
        assert (await _token_row(h.pool, job.id))[0] == "stopped"
        await h.advance_until_done(sup)

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("stopped_by_owner", "owner_stop")
        assert pipeline.calls == ["prepare", "handoff"]  # the save step; no check, no delivery
        assert h.docker.ops(job.id) == ["start", "stop", "remove"]
        assert (await _token_row(h.pool, job.id))[0] == "revoked"
        assert h.adapters[0].prompts == []

    async def test_a_job_that_waits_for_the_budget_answer_ends_stopped_by_the_owner(
        self, h: H, make_job: MakeJob
    ) -> None:
        job = await make_job()
        pipeline = RecordingPipeline(result="abc123")
        month = datetime.now(timezone.utc).date().replace(year=2200)

        async def pausing(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            del timeout
            await h.pool.execute(
                "UPDATE dev_job_tokens SET status = 'paused', pause_reason = 'budget_step',"
                " pause_job_overflow_usd = 0.43, pause_month_overflow_usd = 0, pause_month = $2,"
                " paused_at = clock_timestamp() WHERE job_id = $1",
                UUID(package.task_id),
                month,
            )
            return DelegationOutcome(package.task_id, False, 3, "", "failed")

        sup = h.supervisor(pausing, pipeline)
        await sup.scan_once()

        async def waiting() -> bool:
            return (await h.row(job.id))["state"] == "awaiting_budget"

        await h.wait_for(waiting)
        assert await _stop(h.pool, job) == "accepted"
        await h.advance_until_done(sup, step=2.0)

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("stopped_by_owner", "owner_stop")
        assert pipeline.calls == ["prepare", "handoff"]
        # The question ends with the system's stop row, so a late Extend fails.
        answers = await h.pool.fetch(
            "SELECT decision, user_id FROM dev_job_extensions WHERE job_id = $1", job.id
        )
        assert [(a["decision"], a["user_id"]) for a in answers] == [("stop", None)]
        from personal_agent.dev_agent.budget import answer_step  # noqa: PLC0415

        late = await answer_step(
            h.pool,
            job_id=job.id,
            session_id=job.session_id,
            user_id=job.user_id,
            step=1,
            decision="extend",
            month_default_cap_usd=Decimal("35.40"),
            now=datetime.now(timezone.utc),
        )
        assert not isinstance(late, Extended)
        assert h.adapters[0].prompts == []

    async def test_a_stop_that_commits_while_the_job_revokes_its_token_still_ends_the_job(
        self, h: H, make_job: MakeJob
    ) -> None:
        """The stop and the revoke race: the revoke reads the token under a lock, so it sees the stop.

        The agent ends by itself with a success. The test holds the token row, so the supervisor
        reaches its revoke while the stop is not yet committed. A plain read would see an
        ``active`` token, and the job would go on to its check and delivery.
        """
        job = await make_job()
        release = asyncio.Event()

        async def finishes_when_released(
            package: DelegationPackage, timeout: float
        ) -> DelegationOutcome:
            del timeout
            await release.wait()
            return DelegationOutcome(package.task_id, True, 1, "done", "")

        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor(finishes_when_released, pipeline)
        await sup.scan_once()
        await h.wait_token(job.id)

        async with h.pool.acquire() as conn, conn.transaction():
            await conn.fetchval("SELECT 1 FROM dev_job_tokens WHERE job_id = $1 FOR UPDATE", job.id)
            release.set()

            async def revoke_is_waiting() -> bool:
                return bool(
                    await h.pool.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                        " AND query LIKE '%dev_job_tokens%'"
                    )
                )

            await h.wait_for(revoke_is_waiting)
            await conn.execute(
                "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'owner_stop'"
                " WHERE job_id = $1",
                job.id,
            )
        await h.advance_until_done(sup)

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("stopped_by_owner", "owner_stop")
        assert pipeline.calls == ["prepare", "handoff"]
