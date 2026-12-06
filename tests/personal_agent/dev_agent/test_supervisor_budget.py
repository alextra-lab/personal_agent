# ruff: noqa: D101, D102, D103, D107, E731
"""The supervisor and the budget steps (ADR-0159 Amendment 1, A1.4-A1.8, A5; AC-11, AC-15; FRE-1826).

The store runs on the test stack. Docker, the agent and the pipeline are fakes. The fake agent
plays the broker's part: its first run ends as a provider refusal would, after the test paused the
token. A manual clock drives the keeper, the wait for the answer and the 15-minute stop.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.delegation.protocols import DelegationOutcome, DelegationPackage
from personal_agent.dev_agent.budget import (
    Extended,
    Pause,
    Stopped,
    answer_step,
)
from personal_agent.dev_agent.job_card import CardContext, PoolJobEventSink
from personal_agent.dev_agent.jobs import DevJob, JobStore
from personal_agent.dev_agent.supervisor import JobSupervisor, SupervisorPolicy
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.transport import emit_dev_job

from .conftest import MakeJob, expire_lease
from .supervisor_fakes import (
    FakeAdapter,
    FakeLauncher,
    ManualClock,
    RecordingPipeline,
    adapter_factory,
    until,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MONTH_DEFAULT = Decimal("35.40")
_FAST = SupervisorPolicy(
    budget_poll_seconds=2.0,
    pause_grace_seconds=0.05,
    interrupt_wait_seconds=1.0,
    db_retry_seconds=0.01,
)


class Notifier:
    """Records the question that the supervisor asks, as the owner push does."""

    def __init__(self) -> None:
        self.asked: list[tuple[DevJob, Pause, Callable[[], Awaitable[bool]]]] = []

    def question_asked(
        self, job: DevJob, pause: Pause, is_unanswered: Callable[[], Awaitable[bool]]
    ) -> None:
        self.asked.append((job, pause, is_unanswered))


class H:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool
        self.docker = FakeLauncher()
        self.timeouts: list[float] = []
        self.adapters: list[FakeAdapter] = []
        self.supervisors: list[JobSupervisor] = []
        self.month = date(random.randint(2200, 9000), random.randint(1, 12), 1)

    def supervisor(
        self,
        owner: str,
        behaviour: Callable[[DelegationPackage, float], Awaitable[DelegationOutcome]],
        *,
        resume: Callable[[DelegationPackage, float], Awaitable[DelegationOutcome]] | None = None,
        pipeline: RecordingPipeline | None = None,
        clock: ManualClock | None = None,
        policy: SupervisorPolicy = _FAST,
        notifier: Notifier | None = None,
        events: PoolJobEventSink | None = None,
    ) -> JobSupervisor:
        sup = JobSupervisor(
            store=JobStore(self.pool),
            launcher=self.docker,
            adapter_factory=adapter_factory(behaviour, self.timeouts, resume, self.adapters),
            pipeline=pipeline or RecordingPipeline(),
            policy=policy,
            clock=clock or ManualClock(),
            owner=owner,
            budget_notifier=notifier,
            events=events,
        )
        self.supervisors.append(sup)
        return sup

    async def pause_the_token(
        self, job_id: UUID, *, overflow: str = "0.43", month_overflow: str = "0"
    ) -> None:
        """What the broker does at a refused call: the token goes to ``paused``."""
        await self.pool.execute(
            """
            UPDATE dev_job_tokens
               SET status = 'paused', pause_reason = 'budget_step', pause_job_overflow_usd = $2,
                   pause_month_overflow_usd = $4, pause_month = $3, paused_at = clock_timestamp()
             WHERE job_id = $1
            """,
            job_id,
            Decimal(overflow),
            self.month,
            Decimal(month_overflow),
        )

    async def row(self, job_id: UUID) -> asyncpg.Record:
        return await self.pool.fetchrow(
            "SELECT state, failure_reason, paused_seconds FROM dev_jobs WHERE id = $1", job_id
        )

    async def token(self, job_id: UUID) -> asyncpg.Record:
        return await self.pool.fetchrow(
            "SELECT status, stop_reason, job_cap_usd, start_cap_usd FROM dev_job_tokens"
            " WHERE job_id = $1",
            job_id,
        )

    async def answer_rows(self, job_id: UUID) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT step, decision, user_id FROM dev_job_extensions WHERE job_id = $1 ORDER BY step",
            job_id,
        )

    async def answer(self, job: DevJob, step: int, decision: str) -> object:
        return await answer_step(
            self.pool,
            job_id=job.id,
            session_id=job.session_id,
            user_id=job.user_id,
            step=step,
            decision=decision,
            month_default_cap_usd=_MONTH_DEFAULT,
            now=datetime.now(timezone.utc),
        )

    async def wait_state(self, job_id: UUID, state: str) -> None:
        async with asyncio.timeout(10):
            while (await self.row(job_id))["state"] != state:
                await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def h(admin_pool: asyncpg.Pool) -> AsyncIterator[H]:
    harness = H(admin_pool)
    yield harness
    for sup in harness.supervisors:
        await sup.stop()
    await admin_pool.execute("DELETE FROM dev_month_caps WHERE month_start = $1", harness.month)


async def _wait_end(sup: JobSupervisor) -> None:
    assert sup._current is not None
    await asyncio.wait_for(asyncio.shield(sup._current), timeout=20)


def _pausing(h: H, *, overflow: str = "0.43"):  # type: ignore[no-untyped-def]
    """An agent whose run ends as a provider refusal of the paused token ends it."""

    async def behaviour(package: DelegationPackage, timeout: float) -> DelegationOutcome:
        del timeout
        await h.pause_the_token(UUID(package.task_id), overflow=overflow)
        return DelegationOutcome(package.task_id, False, 3, "", "failed")

    return behaviour


async def _advance_until(
    clock: ManualClock, condition: Callable[[], bool], step: float = 2.0
) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await clock.advance(step)


class TestThePause:
    async def test_a_refused_call_moves_the_job_to_awaiting_budget_and_keeps_the_container(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (a): the pause row, the state, the paused token, the container still there."""
        job = await make_job()
        notifier = Notifier()
        pipeline = RecordingPipeline()
        sup = h.supervisor("sup-a", _pausing(h), pipeline=pipeline, notifier=notifier)
        await sup.scan_once()

        await h.wait_state(job.id, "awaiting_budget")

        pause = await h.pool.fetchrow("SELECT * FROM dev_job_pauses WHERE job_id = $1", job.id)
        assert (pause["step"], pause["binding_cap"], pause["job_amount_usd"]) == (
            1,
            "job",
            Decimal("5.000000"),
        )
        assert (await h.token(job.id))["status"] == "paused"
        assert h.docker.ops(job.id) == ["start"]  # no stop, no remove: OpenCode idles in it
        assert pipeline.calls == ["prepare"]  # no handoff, no end
        assert job.id in h.docker.containers
        assert await h.answer_rows(job.id) == []
        assert [(p.step, p.job_amount_usd) for _, p, _ in notifier.asked] == [
            (1, Decimal("5.000000"))
        ]

    async def test_the_one_job_slot_stays_taken_while_the_job_waits(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (e): a direct INSERT of a second active job is refused by the index."""
        job = await make_job()
        await h.supervisor("sup-a", _pausing(h)).scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        with pytest.raises(asyncpg.UniqueViolationError) as caught:
            await make_job()
        assert caught.value.constraint_name == "dev_jobs_one_active"

    async def test_the_card_carries_the_question(
        self, h: H, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-11 (a): spend, the cap that binds, the amount, Extend's step and the deadline."""
        cards: list[dict[str, object]] = []

        async def push(event: object, session_id: str) -> bool:
            envelope = to_agui_event(event)  # type: ignore[arg-type]
            if envelope["data"]["key"] == "dev_job":
                cards.append(envelope["data"]["value"])
            return True

        monkeypatch.setattr("personal_agent.transport.agui.transport._push_event", push)
        sink = PoolJobEventSink(
            h.pool, emit_dev_job, context=CardContext(cap_usd=Decimal("5"), repo_base_url=None)
        )
        job = await make_job()
        await h.supervisor("sup-a", _pausing(h), events=sink).scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await until(lambda: any(c["state"] == "awaiting_budget" for c in cards))

        card = next(c for c in cards if c["state"] == "awaiting_budget")
        assert card["ended"] is False
        assert card["cap_usd"] == "5.000000"  # the token column, not the config
        budget = card["budget"]
        assert isinstance(budget, dict)
        assert (budget["step"], budget["binding_cap"]) == (1, "job")
        assert budget["needed_usd"] == "0.430000"
        assert budget["extend_usd"] == "5.000000"
        assert budget["answer_by"]  # an instant, 15 minutes after the pause

    async def test_an_answered_question_leaves_the_card(
        self, h: H, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cards: list[dict[str, object]] = []

        async def push(event: object, session_id: str) -> bool:
            envelope = to_agui_event(event)  # type: ignore[arg-type]
            if envelope["data"]["key"] == "dev_job":
                cards.append(envelope["data"]["value"])
            return True

        monkeypatch.setattr("personal_agent.transport.agui.transport._push_event", push)
        sink = PoolJobEventSink(
            h.pool, emit_dev_job, context=CardContext(cap_usd=Decimal("5"), repo_base_url=None)
        )
        clock = ManualClock()
        job = await make_job()
        sup = h.supervisor("sup-a", _pausing(h), events=sink, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        assert isinstance(await h.answer(job, 1, "extend"), Extended)
        await _advance_until(clock, lambda: h.adapters and bool(h.adapters[0].prompts))
        await _wait_end(sup)
        running = [c for c in cards if c["state"] == "running"]
        assert running and all(c.get("budget") is None for c in running)


class TestExtend:
    async def test_extend_continues_the_same_session_with_one_prompt(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (b): the same adapter, one second prompt, the time limit left in the call."""
        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor("sup-a", _pausing(h), pipeline=pipeline, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await h.pool.execute(
            "UPDATE dev_jobs SET started_at = clock_timestamp() - interval '3500 seconds'"
            " WHERE id = $1",
            job.id,
        )
        await asyncio.sleep(0.3)  # the paused token has been paused for a while
        assert isinstance(await h.answer(job, 1, "extend"), Extended)

        await _advance_until(clock, lambda: bool(h.adapters and h.adapters[0].prompts))
        await _wait_end(sup)

        assert len(h.adapters) == 1  # one adapter, one OpenCode session
        [adapter] = h.adapters
        assert len(adapter.prompts) == 1
        assert "budget" in adapter.prompts[0].lower() and "continue" in adapter.prompts[0].lower()
        # 3600 s limit, 3500 s run, and the paused time does not count: about 100 s + the pause.
        assert 99 < adapter.resume_timeouts[0] < 103
        row = await h.row(job.id)
        assert row["state"] == "succeeded"
        assert (await h.token(job.id))["job_cap_usd"] == Decimal("10.000000")
        assert row["paused_seconds"] > 0.25
        assert pipeline.calls[:2] == ["prepare", "handoff"]

    async def test_the_token_is_active_again_before_the_prompt_goes(
        self, h: H, make_job: MakeJob
    ) -> None:
        job = await make_job()
        clock = ManualClock()
        seen: list[str] = []

        async def resume(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            seen.append((await h.token(job.id))["status"])
            return DelegationOutcome(package.task_id, True, 1, "done", "")

        sup = h.supervisor("sup-a", _pausing(h), resume=resume, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await h.answer(job, 1, "extend")
        await _advance_until(clock, lambda: bool(seen))
        assert seen == ["active"]
        await _wait_end(sup)

    async def test_a_second_pause_of_the_same_job_is_step_two(
        self, h: H, make_job: MakeJob
    ) -> None:
        job = await make_job()
        clock = ManualClock()

        async def pause_again(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            await h.pause_the_token(job.id, overflow="1.00")
            return DelegationOutcome(package.task_id, False, 1, "", "failed")

        sup = h.supervisor("sup-a", _pausing(h), resume=pause_again, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await h.answer(job, 1, "extend")
        await _advance_until(
            clock,
            lambda: len(h.adapters) == 1 and bool(h.adapters[0].prompts),
        )
        steps = lambda: h.pool.fetchval(
            "SELECT max(step) FROM dev_job_pauses WHERE job_id = $1", job.id
        )  # noqa: E731
        async with asyncio.timeout(10):
            while await steps() != 2:
                await clock.advance(2)
        assert (await h.row(job.id))["state"] == "awaiting_budget"
        assert isinstance(await h.answer(job, 2, "stop"), Stopped)
        await _advance_until(clock, lambda: sup._current is not None and sup._current.done())


class TestStop:
    async def test_the_owners_stop_ends_cap_reached_with_the_work_saved(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (c): revoke, stop, save, remove, end `cap_reached`. A stop row with the owner."""
        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor("sup-a", _pausing(h), pipeline=pipeline, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")

        assert isinstance(await h.answer(job, 1, "stop"), Stopped)
        await _advance_until(clock, lambda: sup._current is not None and sup._current.done())

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("cap_reached", "cap_reached")
        assert pipeline.calls == ["prepare", "handoff"]  # the save step; no check, no delivery
        assert h.docker.ops(job.id) == ["start", "stop", "remove"]
        assert (await h.token(job.id))["status"] == "revoked"
        assert [(r["decision"], r["user_id"]) for r in await h.answer_rows(job.id)] == [
            ("stop", job.user_id)
        ]
        assert h.adapters[0].prompts == []  # no second prompt

    async def test_no_answer_in_15_minutes_stops_the_job_and_a_late_extend_changes_nothing(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (c) and (d)."""
        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor("sup-a", _pausing(h), pipeline=pipeline, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")

        await clock.advance(899)
        assert (await h.row(job.id))["state"] == "awaiting_budget"
        await _advance_until(clock, lambda: sup._current is not None and sup._current.done(), 30)

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("cap_reached", "cap_reached")
        assert pipeline.calls == ["prepare", "handoff"]
        assert [(r["decision"], r["user_id"]) for r in await h.answer_rows(job.id)] == [
            ("stop", None)
        ]
        before = await h.token(job.id)

        late = await h.answer(job, 1, "extend")

        assert not isinstance(late, Extended)
        assert dict(await h.token(job.id)) == dict(before)
        assert len(await h.answer_rows(job.id)) == 1

    async def test_a_cost_unknown_stop_while_paused_ends_the_job_and_a_later_extend_does_not_restart_it(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-11 (f)."""
        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")
        sup = h.supervisor("sup-a", _pausing(h), pipeline=pipeline, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        # A call in flight settles with no cost: the broker stops the paused token (A1.3).
        await h.pool.execute(
            "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cost_unknown'"
            " WHERE job_id = $1",
            job.id,
        )

        await _advance_until(clock, lambda: sup._current is not None and sup._current.done())

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("cost_unknown", "cost_unknown")
        assert pipeline.calls == ["prepare", "handoff"]
        assert [(r["decision"], r["user_id"]) for r in await h.answer_rows(job.id)] == [
            ("stop", None)
        ]
        assert not isinstance(await h.answer(job, 1, "extend"), Extended)
        assert h.adapters[0].prompts == []

    async def test_a_cost_gate_refusal_ends_the_job_through_the_save_step(
        self, h: H, make_job: MakeJob
    ) -> None:
        """A1.10: `cost_gate_denied`, saved, not `agent: failed`."""
        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")

        async def gate_denied(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            await h.pool.execute(
                "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cost_gate_denied'"
                " WHERE job_id = $1",
                job.id,
            )
            return DelegationOutcome(package.task_id, False, 2, "", "failed")

        sup = h.supervisor("sup-a", gate_denied, pipeline=pipeline, clock=clock)
        await sup.scan_once()
        await _wait_end(sup)

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("failed", "cost_gate_denied")
        assert pipeline.calls == ["prepare", "handoff"]
        assert h.docker.ops(job.id) == ["start", "stop", "remove"]


class TestAnAgentThatDoesNotEnd:
    async def test_a_paused_token_with_a_running_agent_is_interrupted_after_the_grace(
        self, h: H, make_job: MakeJob
    ) -> None:
        """A1.4: the supervisor waits for the end event, and interrupts when none comes."""
        job = await make_job()
        clock = ManualClock()
        adapters = h.adapters

        async def never_ends(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            await h.pause_the_token(UUID(package.task_id))
            await adapters[0].interrupted.wait()
            return DelegationOutcome(package.task_id, False, 1, "", "interrupted")

        sup = h.supervisor("sup-a", never_ends, clock=clock)
        await sup.scan_once()
        await until(lambda: len(h.timeouts) == 1)
        await _advance_until(clock, lambda: bool(adapters and adapters[0].interrupts), 30)

        await h.wait_state(job.id, "awaiting_budget")
        assert adapters[0].interrupts == 1
        assert (await h.token(job.id))["status"] == "paused"

    async def test_a_run_that_ends_on_its_own_is_not_interrupted(
        self, h: H, make_job: MakeJob
    ) -> None:
        job = await make_job()
        await h.supervisor("sup-a", _pausing(h)).scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        assert h.adapters[0].interrupts == 0


class TestRecovery:
    async def test_a_recovered_waiting_job_writes_its_stop_row_and_ends(
        self, h: H, make_job: MakeJob
    ) -> None:
        """A1.8: recovery leaves `awaiting_budget` with a stop row, and a late Extend fails."""
        job = await make_job()
        a = h.supervisor("sup-a", _pausing(h))
        await a.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await a.stop()
        await expire_lease(h.pool, job.id)

        b = h.supervisor("sup-b", _pausing(h), pipeline=RecordingPipeline(result="abc123"))
        await b.scan_once()

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("failed", "supervisor_restart")
        assert [(r["decision"], r["user_id"]) for r in await h.answer_rows(job.id)] == [
            ("stop", None)
        ]
        assert not isinstance(await h.answer(job, 1, "extend"), Extended)
        assert job.id not in h.docker.containers


class TestThePushQuestion:
    async def test_the_notifier_reads_the_question_as_unanswered_until_the_owner_answers(
        self, h: H, make_job: MakeJob
    ) -> None:
        """AC-15: the supervisor hands the push a predicate that follows the answer row."""
        job = await make_job()
        notifier = Notifier()
        clock = ManualClock()
        sup = h.supervisor("sup-a", _pausing(h), notifier=notifier, clock=clock)
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        [(_, pause, is_unanswered)] = notifier.asked

        assert await is_unanswered() is True
        await h.answer(job, pause.step, "stop")
        assert await is_unanswered() is False
        await _advance_until(clock, lambda: sup._current is not None and sup._current.done())


class TestTheCardShowsBothAmounts:
    async def test_the_card_names_the_job_amount_and_the_month_amount(
        self, h: H, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review note 2: Extend adds USD 5 to the job and USD 10 to the month. The card says so."""
        cards: list[dict[str, object]] = []

        async def push(event: object, session_id: str) -> bool:
            envelope = to_agui_event(event)  # type: ignore[arg-type]
            if envelope["data"]["key"] == "dev_job":
                cards.append(envelope["data"]["value"])
            return True

        monkeypatch.setattr("personal_agent.transport.agui.transport._push_event", push)
        sink = PoolJobEventSink(
            h.pool, emit_dev_job, context=CardContext(cap_usd=Decimal("5"), repo_base_url=None)
        )

        async def both(package: DelegationPackage, timeout: float) -> DelegationOutcome:
            await h.pause_the_token(UUID(package.task_id), overflow="0.43", month_overflow="5.5")
            return DelegationOutcome(package.task_id, False, 3, "", "failed")

        job = await make_job()
        await h.supervisor("sup-a", both, events=sink).scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await until(lambda: any(c["state"] == "awaiting_budget" for c in cards))

        budget = next(c for c in cards if c["state"] == "awaiting_budget")["budget"]
        assert isinstance(budget, dict)
        assert (budget["job_amount_usd"], budget["month_amount_usd"]) == ("5.000000", "10.000000")


class TestADatabaseReadThatFailsWhileTheJobWaits:
    """Review note 6: one failed read must not end the job without a save."""

    async def test_a_read_that_fails_twice_is_retried_and_the_job_goes_on(
        self, h: H, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.dev_agent import supervisor as supervisor_mod

        real = supervisor_mod.read_answer
        failures = {"left": 2}

        async def flaky(pool: object, job_id: UUID, step: int) -> object:
            if failures["left"]:
                failures["left"] -= 1
                raise ConnectionError("seeded: the database dropped the connection")
            return await real(pool, job_id, step)  # type: ignore[arg-type]

        job = await make_job()
        clock = ManualClock()
        monkeypatch.setattr(supervisor_mod, "read_answer", flaky)
        sup = h.supervisor(
            "sup-a", _pausing(h), clock=clock, pipeline=RecordingPipeline(result="abc")
        )
        await sup.scan_once()
        await h.wait_state(job.id, "awaiting_budget")
        await h.answer(job, 1, "extend")
        await _advance_until(clock, lambda: bool(h.adapters and h.adapters[0].prompts))
        await _wait_end(sup)

        assert failures["left"] == 0
        assert (await h.row(job.id))["state"] == "succeeded"

    async def test_a_read_that_keeps_failing_ends_the_job_through_the_stop_path_with_the_save(
        self, h: H, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.dev_agent import supervisor as supervisor_mod

        async def broken(pool: object, job_id: UUID, step: int) -> object:
            raise ConnectionError("seeded: the database is gone")

        job = await make_job()
        clock = ManualClock()
        pipeline = RecordingPipeline(result="abc123")
        monkeypatch.setattr(supervisor_mod, "read_answer", broken)
        sup = h.supervisor("sup-a", _pausing(h), clock=clock, pipeline=pipeline)
        await sup.scan_once()
        await _advance_until(clock, lambda: sup._current is not None and sup._current.done())

        row = await h.row(job.id)
        assert (row["state"], row["failure_reason"]) == ("cap_reached", "cap_reached")
        assert pipeline.calls == ["prepare", "handoff"]  # the work is saved
        assert [(r["decision"], r["user_id"]) for r in await h.answer_rows(job.id)] == [
            ("stop", None)
        ]
