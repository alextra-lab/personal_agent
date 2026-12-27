"""FRE-2017: the queue of the facts check holds the old answers of a conversation behind new work.

No database: ``run_job`` is replaced, so these tests see only the order and the stops of the worker.
"""

# ruff: noqa: D103

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio

from personal_agent.fact_check import runner

USER = UUID("00000000-0000-4000-8000-000000000017")
SESSION = UUID("00000000-0000-4000-8000-000000000117")
OTHER_SESSION = UUID("00000000-0000-4000-8000-000000000217")


#: The reason code that the fake ``run_job`` returns for a message id. Empty: the job went well.
OUTCOMES: dict[str, str] = {}


@pytest_asyncio.fixture
async def worker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[runner.Job]]:
    """A clean queue and a worker whose ``run_job`` only notes the job. Yields the list of jobs it took."""
    monkeypatch.setattr(runner, "_queue", None)
    monkeypatch.setattr(runner, "_worker", None)
    monkeypatch.setattr(runner, "_runs", {})
    OUTCOMES.clear()
    taken: list[runner.Job] = []

    async def fake_run_job(job: runner.Job, *args: object, **kwargs: object) -> str:
        taken.append(job)
        return OUTCOMES.get(job.message_id, "")

    monkeypatch.setattr(runner, "run_job", fake_run_job)
    yield taken
    await runner.stop_worker()


async def _drain() -> None:
    queue = runner._queue
    assert queue is not None
    await asyncio.wait_for(queue.join(), 5)


@pytest.mark.asyncio
async def test_a_new_answer_and_check_this_go_before_the_waiting_old_answers(
    worker: list[runner.Job],
) -> None:
    runner.start_run(SESSION, USER, ["old3", "old2", "old1"])
    runner.enqueue(runner.Job(OTHER_SESSION, USER, "new", "auto"))
    runner.enqueue(runner.Job(OTHER_SESSION, USER, "ask", "ask", selection="x" * 10))
    await _drain()
    assert [j.message_id for j in worker] == ["new", "ask", "old3", "old2", "old1"]


@pytest.mark.asyncio
async def test_the_old_answers_go_newest_first_and_a_second_tap_queues_nothing_more(
    worker: list[runner.Job],
) -> None:
    first = runner.start_run(SESSION, USER, ["c", "b", "a"])
    second = runner.start_run(SESSION, USER, ["c", "b", "a"])
    assert second is first and first.total == 3
    await _drain()
    assert [j.message_id for j in worker] == ["c", "b", "a"]
    assert first.done == 3 and first.stopped == "" and not first.active


@pytest.mark.asyncio
async def test_a_stop_reason_drops_the_waiting_answers_and_a_later_tap_starts_again(
    worker: list[runner.Job],
) -> None:
    OUTCOMES["b"] = "daily_limit"
    run = runner.start_run(SESSION, USER, ["c", "b", "a"])
    await _drain()
    assert [j.message_id for j in worker] == [
        "c",
        "b",
    ]  # "a" waited, was dropped, ran no model call
    assert (run.done, run.stopped, run.active) == (1, "daily_limit", False)
    again = runner.start_run(SESSION, USER, ["b", "a"])
    assert again is not run and again.total == 2
    OUTCOMES.clear()
    await _drain()
    assert [j.message_id for j in worker][2:] == ["b", "a"]
    assert again.done == 2


@pytest.mark.asyncio
async def test_a_failure_that_belongs_to_one_answer_does_not_stop_the_run(
    worker: list[runner.Job],
) -> None:
    OUTCOMES["b"] = "ValueError"
    run = runner.start_run(SESSION, USER, ["c", "b", "a"])
    await _drain()
    assert [j.message_id for j in worker] == ["c", "b", "a"]
    assert run.stopped == ""


@pytest.mark.parametrize(
    ("reason", "stops"),
    [
        ("daily_limit", True),
        ("restart", True),
        ("not_allowed", True),
        ("search_unavailable", True),
        ("model_unavailable", True),
        ("error", False),
        ("search_limit", False),
        ("no_answer", False),
        ("", False),
    ],
)
def test_which_reasons_come_from_outside_the_answer(reason: str, stops: bool) -> None:
    from personal_agent.fact_check import store

    assert store.is_outside_reason(reason) is stops
