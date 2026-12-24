# ruff: noqa: D101, D102, D103, D107
"""The broker switch on the real database (FRE-1984): the activity query, the lock, the supervisor.

The database is the test stack (:5433), as the gateway's role ``seshat_app``. Docker is a fake.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest

from personal_agent.dev_agent.broker_power import (
    BROKER_NOT_STARTED,
    BrokerPower,
    PgBrokerPowerStore,
)
from personal_agent.dev_agent.jobs import ACTIVE_STATES, END_STATES, JobState, JobStore
from personal_agent.dev_agent.supervisor import JobSupervisor
from personal_agent.exceptions import DevJobRefusedError

from .conftest import MakeJob
from .supervisor_fakes import (
    FakeLauncher,
    ManualClock,
    RecordingPipeline,
    adapter_factory,
    succeed,
    until,
)
from .test_fre1984_broker_power import NAME, FakeClock, FakeDocker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _set_state(pool: asyncpg.Pool, job_id: UUID, state: JobState) -> None:
    await pool.execute(
        "UPDATE dev_jobs SET state = $2, ended_at = CASE WHEN $3 THEN clock_timestamp() END "
        "WHERE id = $1",
        job_id,
        state.value,
        state in END_STATES,
    )


async def _call(pool: asyncpg.Pool, job_id: UUID, status: str, *, minutes_ago: float = 0) -> None:
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    await pool.execute(
        """
        INSERT INTO dev_job_calls (call_id, job_id, model_key, month_start, prompt_token_bound,
                                   max_output_tokens, reserved_usd, status, created_at, settled_at)
        VALUES ($1, $2, 'm', date_trunc('month', $3::timestamptz)::date, 1, 1, $4, $5, $3,
                CASE WHEN $5 = 'reserved' THEN NULL ELSE $3 END)
        """,
        uuid4(),
        job_id,
        at,
        Decimal("0.01"),
        status,
    )


class TestActivity:
    @pytest.mark.parametrize("state", sorted(ACTIVE_STATES, key=lambda s: s.value))
    async def test_every_active_state_counts_as_a_job_that_needs_the_broker(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob, state: JobState
    ) -> None:
        # queued, running, checking and delivering. awaiting_budget is the one that waits for the owner.
        job = await make_job()
        await _set_state(admin_pool, job.id, state)
        assert (await PgBrokerPowerStore(admin_pool).activity()).active_jobs == 1

    async def test_the_states_of_the_active_set_are_the_ones_that_hold_the_job_slot(self) -> None:
        assert JobState.AWAITING_BUDGET in ACTIVE_STATES
        assert JobState.QUEUED in ACTIVE_STATES

    @pytest.mark.parametrize("state", sorted(END_STATES, key=lambda s: s.value))
    async def test_an_ended_job_does_not_count_and_its_end_is_the_last_activity(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob, state: JobState
    ) -> None:
        job = await make_job()
        await _set_state(admin_pool, job.id, state)
        activity = await PgBrokerPowerStore(admin_pool).activity()
        assert activity.active_jobs == 0
        assert activity.last_activity_at is not None
        assert abs(activity.last_activity_at - datetime.now(timezone.utc)) < timedelta(minutes=2)

    async def test_a_reserved_call_is_in_flight_and_a_settled_call_is_not(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _set_state(admin_pool, job.id, JobState.FAILED)  # the job is over, the call is not
        await _call(admin_pool, job.id, "reserved", minutes_ago=1)
        store = PgBrokerPowerStore(admin_pool)
        assert (await store.activity()).calls_in_flight == 1
        await admin_pool.execute(
            "UPDATE dev_job_calls SET status = 'settled', settled_at = clock_timestamp() "
            "WHERE job_id = $1",
            job.id,
        )
        activity = await store.activity()
        assert activity.calls_in_flight == 0
        assert activity.last_activity_at is not None

    async def test_the_last_activity_is_the_newest_of_job_end_and_calls(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await _set_state(admin_pool, job.id, JobState.SUCCEEDED)
        await admin_pool.execute(
            "UPDATE dev_jobs SET ended_at = clock_timestamp() - interval '3 hours' WHERE id = $1",
            job.id,
        )
        await _call(admin_pool, job.id, "settled", minutes_ago=30)
        activity = await PgBrokerPowerStore(admin_pool).activity()
        assert activity.last_activity_at is not None
        age = datetime.now(timezone.utc) - activity.last_activity_at
        assert timedelta(minutes=29) < age < timedelta(minutes=31)


class TestLock:
    async def test_the_lock_is_taken_by_one_holder_and_freed_at_the_end(
        self, admin_pool: asyncpg.Pool
    ) -> None:
        store = PgBrokerPowerStore(admin_pool)
        async with store.exclusive(0) as first:
            assert first is True
            async with store.exclusive(0) as second:
                assert second is False
            async with store.exclusive(0.3) as waited:
                assert waited is False  # a wait that ends is not an error
        async with store.exclusive(0) as again:
            assert again is True

    async def test_a_waiter_gets_the_lock_when_the_holder_leaves(
        self, admin_pool: asyncpg.Pool
    ) -> None:
        store = PgBrokerPowerStore(admin_pool)
        order: list[str] = []
        release = asyncio.Event()

        async def holder() -> None:
            async with store.exclusive(0):
                order.append("holder in")
                await release.wait()
                order.append("holder leaves")

        task = asyncio.create_task(holder())
        await until(lambda: order == ["holder in"])
        waiter = asyncio.create_task(_wait(store, order))
        await asyncio.sleep(0.2)
        assert order == ["holder in"]
        release.set()
        await waiter
        await task
        assert order == ["holder in", "holder leaves", "waiter in"]


async def _wait(store: PgBrokerPowerStore, order: list[str]) -> None:
    async with store.exclusive(10) as held:
        assert held
        order.append("waiter in")


def _power(pool: asyncpg.Pool, docker: FakeDocker, clock: FakeClock, probe) -> BrokerPower:  # type: ignore[no-untyped-def]
    return BrokerPower(
        container=NAME,
        store=PgBrokerPowerStore(pool),
        runner=docker,
        stop_runner=docker,
        probe=probe,
        idle_seconds=600,
        start_timeout_seconds=90,
        now=clock.now,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


class TestRaceOnTheDatabase:
    async def test_a_job_that_starts_during_the_stop_waits_and_then_starts_the_broker(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        clock = FakeClock()
        docker = FakeDocker(clock)
        docker.running = True
        docker.stop_gate = asyncio.Event()

        async def probe() -> bool:
            return docker.running

        power = _power(admin_pool, docker, clock, probe)
        # No job, no call: the stop starts. The job row appears while `docker stop` runs.
        stopper = asyncio.create_task(power.stop_if_idle())
        await docker.in_stop.wait()
        job = await make_job()
        assert job.state is JobState.QUEUED
        starter = asyncio.create_task(power.ensure_running())
        await asyncio.sleep(0.3)
        assert not starter.done()
        docker.stop_gate.set()
        assert await stopper is True
        await starter
        assert docker.running
        assert [v for v in docker.verbs() if v in ("stop", "start")] == ["stop", "start"]

    async def test_a_queued_job_keeps_an_idle_broker_up(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        clock = FakeClock()
        docker = FakeDocker(clock)
        docker.running = True

        async def probe() -> bool:
            return True

        await make_job()
        assert await _power(admin_pool, docker, clock, probe).stop_if_idle() is False
        assert docker.running


class _FailingBroker:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def ensure_running(self) -> None:
        self.calls.append("ensure")
        raise DevJobRefusedError(BROKER_NOT_STARTED)

    async def stop_if_idle(self) -> bool:
        self.calls.append("stop_if_idle")
        return False


class _OkBroker(_FailingBroker):
    async def ensure_running(self) -> None:
        self.calls.append("ensure")


class _Pipeline(RecordingPipeline):
    def __init__(self, broker: _FailingBroker) -> None:
        super().__init__()
        self.broker = broker

    async def prepare(self, job, fence):  # type: ignore[no-untyped-def]
        self.broker.calls.append("prepare")
        return await super().prepare(job, fence)


class TestSupervisor:
    async def _supervisor(
        self, pool: asyncpg.Pool, broker: _FailingBroker
    ) -> tuple[JobSupervisor, FakeLauncher, _Pipeline]:
        launcher = FakeLauncher()
        pipeline = _Pipeline(broker)
        sup = JobSupervisor(
            store=JobStore(pool),
            launcher=launcher,
            adapter_factory=adapter_factory(succeed, []),
            pipeline=pipeline,
            clock=ManualClock(),
            owner="sup-broker",
            broker=broker,
        )
        return sup, launcher, pipeline

    async def test_a_failed_broker_start_ends_the_job_with_the_reason_and_no_spend_row(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        broker = _FailingBroker()
        sup, launcher, _ = await self._supervisor(admin_pool, broker)
        await sup.scan_once()
        assert sup._current is not None
        await asyncio.wait_for(asyncio.shield(sup._current), timeout=20)
        row = await admin_pool.fetchrow(
            "SELECT state, failure_reason FROM dev_jobs WHERE id = $1", job.id
        )
        assert (row["state"], row["failure_reason"]) == ("failed", BROKER_NOT_STARTED)
        # The start ran before the repo work and before any token: nothing was spent or issued.
        assert broker.calls == ["ensure"]
        assert launcher.ops(job.id) == ["remove"]
        for table in ("dev_job_tokens", "dev_job_spend", "dev_job_calls"):
            assert (
                await admin_pool.fetchval(f"SELECT count(*) FROM {table} WHERE job_id = $1", job.id)
                == 0
            )  # noqa: S608
        await sup.stop()

    async def test_the_broker_starts_before_the_repo_work(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        job = await make_job()
        broker = _OkBroker()
        sup, _, _ = await self._supervisor(admin_pool, broker)
        await sup.scan_once()
        await until(lambda: "prepare" in broker.calls)
        assert broker.calls[:2] == ["ensure", "prepare"]
        assert job.id
        await sup.stop()

    async def test_a_scan_with_no_job_checks_for_an_idle_broker_and_a_busy_one_does_not(
        self, admin_pool: asyncpg.Pool, make_job: MakeJob
    ) -> None:
        broker = _OkBroker()
        sup, _, _ = await self._supervisor(admin_pool, broker)
        await sup.scan_once()
        assert broker.calls == ["stop_if_idle"]
        await make_job()
        await sup.scan_once()  # takes the job: no stop check in a scan that starts a job
        assert "stop_if_idle" not in broker.calls[1:]
        await sup.stop()
