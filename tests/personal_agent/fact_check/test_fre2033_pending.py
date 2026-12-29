"""FRE-2033: the early read waits for the check of an answer. These tests prove the event it waits on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.fact_check import runner

SESSION = UUID("11111111-2222-4333-8444-555555555555")
USER = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


@pytest_asyncio.fixture
async def worker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """A clean queue and a worker whose job waits for the gate that this fixture yields."""
    monkeypatch.setattr(runner, "_queue", None)
    monkeypatch.setattr(runner, "_worker", None)
    monkeypatch.setattr(runner, "_runs", {})
    monkeypatch.setattr(runner, "_pending", {})
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    gate = asyncio.Event()

    async def fake_run_job(job: runner.Job, *args: object, **kwargs: object) -> str:
        await gate.wait()
        if job.message_id == "boom":
            raise RuntimeError("made-up fault")
        return ""

    monkeypatch.setattr(runner, "run_job", fake_run_job)
    yield gate
    gate.set()
    await runner.stop_worker()


@pytest.mark.asyncio
async def test_the_event_is_set_when_the_check_ends(worker: asyncio.Event) -> None:
    runner.schedule_after_answer(SESSION, USER, "t1", probe_turn=False)
    event = runner.pending_check(SESSION, "t1")
    assert event is not None and not event.is_set()
    worker.set()
    await asyncio.wait_for(event.wait(), 5)
    assert runner.pending_check(SESSION, "t1") is None


@pytest.mark.asyncio
async def test_a_job_that_crashes_still_sets_the_event(worker: asyncio.Event) -> None:
    runner.schedule_after_answer(SESSION, USER, "boom", probe_turn=False)
    event = runner.pending_check(SESSION, "boom")
    assert event is not None
    worker.set()
    await asyncio.wait_for(event.wait(), 5)


@pytest.mark.asyncio
async def test_each_answer_has_its_own_event(worker: asyncio.Event) -> None:
    runner.schedule_after_answer(SESSION, USER, "t1", probe_turn=False)
    runner.schedule_after_answer(SESSION, USER, "t2", probe_turn=False)
    assert runner.pending_check(SESSION, "t1") is not runner.pending_check(SESSION, "t2")
    assert runner.pending_check(UUID(int=7), "t1") is None


@pytest.mark.asyncio
async def test_no_event_when_no_check_is_queued(worker: asyncio.Event) -> None:
    runner.schedule_after_answer(SESSION, USER, "probe", probe_turn=True)
    runner.schedule_after_answer(SESSION, USER, "eval", probe_turn=False, eval_channel=True)
    assert runner.pending_check(SESSION, "probe") is None
    assert runner.pending_check(SESSION, "eval") is None


@pytest.mark.asyncio
async def test_no_event_when_the_switch_is_off(
    worker: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "fact_check_enabled", False)
    runner.schedule_after_answer(SESSION, USER, "t1", probe_turn=False)
    assert runner.pending_check(SESSION, "t1") is None


@pytest.mark.asyncio
async def test_a_job_that_could_not_be_queued_leaves_no_open_event(
    worker: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_put", lambda job, priority: False)
    runner.schedule_after_answer(SESSION, USER, "t1", probe_turn=False)
    assert runner.pending_check(SESSION, "t1") is None
