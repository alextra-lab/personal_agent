# ruff: noqa: D101, D102, D103, D107
"""A full volume ends the job through the save step (ADR-0159 Amendment 2, B2.4; AC-22; FRE-1964).

The real supervisor and job store run on the test stack. Docker, the agent and the pipeline are
fakes. The sampler is a fake that reports a volume over its cap, and the clock is manual, so the
15-second interval costs no time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.jobs import JobStore
from personal_agent.dev_agent.supervisor import JobSupervisor
from personal_agent.dev_agent.volume_watch import Sample, volume_watcher_factory

from .conftest import MakeJob
from .supervisor_fakes import (
    FakeLauncher,
    ManualClock,
    RecordingPipeline,
    adapter_factory,
    block_forever,
    until,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIB = 1024 * 1024


class _FullVolume:
    """A sampler that reports 6 GiB in /build, over the 5 GiB cap of the rust_agent profile."""

    def __init__(self) -> None:
        self.reads = 0

    async def sample(self, job_id: UUID, paths: Sequence[str]) -> Sample | None:
        self.reads += 1
        return Sample({"/build": 6 * 1024 * _MIB, "/workspace": 3 * _MIB}, 700 * _MIB)


class Rig:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool
        self.docker = FakeLauncher()
        self.pipeline = RecordingPipeline()
        self.clock = ManualClock()
        self.sampler = _FullVolume()
        self.timeouts: list[float] = []
        self.supervisor = JobSupervisor(
            store=JobStore(pool),
            launcher=self.docker,
            adapter_factory=adapter_factory(block_forever, self.timeouts),
            pipeline=self.pipeline,
            clock=self.clock,
            owner="sup-watch",
            volume_watch=volume_watcher_factory(load_profiles(), self.sampler),
        )

    async def row(self, job_id: UUID) -> asyncpg.Record:
        return await self.pool.fetchrow(
            "SELECT state, failure_reason FROM dev_jobs WHERE id = $1", job_id
        )


@pytest_asyncio.fixture
async def rig(admin_pool: asyncpg.Pool) -> AsyncIterator[Rig]:
    r = Rig(admin_pool)
    yield r
    await r.supervisor.stop()


async def _wait_end(sup: JobSupervisor) -> None:
    assert sup._current is not None
    await asyncio.wait_for(asyncio.shield(sup._current), timeout=20)


class TestAFullVolumeEndsTheJobThroughTheSaveStep:
    async def test_a_rust_job_that_fills_its_build_volume_fails_with_the_reason_and_is_saved(
        self, rig: Rig, make_job: MakeJob
    ) -> None:
        job = await make_job(kind="rust")
        await rig.supervisor.scan_once()
        await until(lambda: len(rig.timeouts) == 1)  # the agent runs
        await rig.clock.advance(15)  # the first read of the watcher
        await _wait_end(rig.supervisor)
        row = await rig.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("failed", "volume_too_large")
        # The container is stopped, the work is saved (the handoff runs), no check, and nothing is left.
        ops = rig.docker.ops(job.id)
        assert "stop" in ops
        assert "handoff" in rig.pipeline.calls
        assert "check" not in rig.pipeline.calls and "deliver" not in rig.pipeline.calls
        assert ops[-1] == "remove" and job.id not in rig.docker.containers

    async def test_the_agent_run_is_cut_and_not_left_to_run_to_its_time_limit(
        self, rig: Rig, make_job: MakeJob
    ) -> None:
        await make_job(kind="rust")
        await rig.supervisor.scan_once()
        await until(lambda: len(rig.timeouts) == 1)
        await rig.clock.advance(15)
        await _wait_end(rig.supervisor)
        assert rig.supervisor.keeper is not None
        assert rig.supervisor.keeper.stop_reason == "volume_too_large"


class TestAPageJobHasNoWatcher:
    async def test_a_job_of_a_kind_without_a_cap_is_not_read_and_not_stopped(
        self, rig: Rig, make_job: MakeJob
    ) -> None:
        job = await make_job()  # a page
        await rig.supervisor.scan_once()
        await until(lambda: len(rig.timeouts) == 1)
        await rig.clock.advance(15)
        await rig.clock.advance(15)
        assert rig.sampler.reads == 0
        assert (await rig.row(job.id))["state"] == "running"
