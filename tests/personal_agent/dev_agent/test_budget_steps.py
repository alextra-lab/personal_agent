# ruff: noqa: D101, D102, D103
"""The budget steps of a dev-agent job (ADR-0159 Amendment 1, A1.4-A1.9; AC-11, AC-2; FRE-1826).

The database tests run on the test stack (:5433) as ``seshat_app``, the gateway's role. Each test
seeds a job that waits at a pause (``awaiting_budget``, token ``paused``) and then answers it.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.dev_agent.budget import (
    AnswerRefused,
    Extended,
    Stopped,
    answer_step,
    read_answer,
    record_pause,
    step_amount,
    write_system_stop,
)
from personal_agent.dev_agent.jobs import DevJob, JobStore
from personal_agent.dev_broker.tokens import issue_job_token

from .conftest import MakeJob

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_STEP = Decimal("5")
_MONTH_DEFAULT = Decimal("35.40")


class TestStepAmount:
    """A1.5, Q4: the smallest multiple of USD 5 that fits the refused call."""

    @pytest.mark.parametrize(
        ("overflow", "expected"),
        [
            ("0", "0"),
            ("0.000001", "5"),
            ("0.43", "5"),
            ("5", "5"),
            ("5.000001", "10"),
            ("11.2", "15"),
        ],
    )
    def test_the_smallest_multiple_that_fits(self, overflow: str, expected: str) -> None:
        assert step_amount(Decimal(overflow), _STEP) == Decimal(expected)


@dataclass
class _Waiting:
    job: DevJob
    month: date
    now: datetime
    token: str


def _far_month() -> date:
    return date(random.randint(2200, 9000), random.randint(1, 12), 1)


@pytest_asyncio.fixture
async def waiting(admin_pool: asyncpg.Pool, make_job: MakeJob) -> AsyncIterator[_Waiting]:
    """A job at ``awaiting_budget``: token ``paused`` 30 s ago, job overflow USD 0.43."""
    job = await make_job()
    now = datetime.now(timezone.utc)
    month = _far_month()
    token = await issue_job_token(
        admin_pool,
        job_id=job.id,
        model_key=job.model_id,
        trace_id=job.trace_id,
        session_id=job.session_id,
        expires_at=now + timedelta(hours=1),
        job_cap_usd=_STEP,
    )
    await admin_pool.execute(
        """
        UPDATE dev_job_tokens
           SET status = 'paused', pause_reason = 'budget_step', pause_job_overflow_usd = 0.43,
               pause_month_overflow_usd = 0, pause_month = $2, paused_at = $3
         WHERE job_id = $1
        """,
        job.id,
        month,
        now - timedelta(seconds=30),
    )
    await admin_pool.execute(
        "UPDATE dev_jobs SET state = 'awaiting_budget', started_at = $2 WHERE id = $1",
        job.id,
        now - timedelta(minutes=10),
    )
    try:
        yield _Waiting(job, month, now, token)
    finally:
        await admin_pool.execute("DELETE FROM dev_month_caps WHERE month_start = $1", month)


async def _pause(pool: asyncpg.Pool, w: _Waiting) -> int:
    async with pool.acquire() as conn, conn.transaction():
        pause = await record_pause(conn, w.job.id, step_usd=_STEP, now=w.now)
    return pause.step


async def _answer(
    pool: asyncpg.Pool, w: _Waiting, step: int, decision: str, **overrides: object
) -> Extended | Stopped | AnswerRefused:
    args: dict[str, object] = {
        "job_id": w.job.id,
        "session_id": w.job.session_id,
        "user_id": w.job.user_id,
        "step": step,
        "decision": decision,
        "month_default_cap_usd": _MONTH_DEFAULT,
        "now": w.now,
    }
    args.update(overrides)
    return await answer_step(pool, **args)  # type: ignore[arg-type]


async def _token(pool: asyncpg.Pool, job_id: UUID) -> asyncpg.Record:
    row = await pool.fetchrow("SELECT * FROM dev_job_tokens WHERE job_id = $1", job_id)
    assert row is not None
    return row


class TestRecordPause:
    async def test_the_pause_row_holds_the_binding_cap_and_the_amounts(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        row = await admin_pool.fetchrow(
            "SELECT * FROM dev_job_pauses WHERE job_id = $1", waiting.job.id
        )
        assert step == 1
        assert row["binding_cap"] == "job"
        assert row["needed_usd"] == Decimal("0.430000")
        assert row["job_amount_usd"] == Decimal("5.000000")
        assert row["month_amount_usd"] == Decimal("0")
        assert row["month_start"] == waiting.month

    async def test_a_month_that_binds_asks_for_a_month_step(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET pause_job_overflow_usd = 0, pause_month_overflow_usd = 5.5"
            " WHERE job_id = $1",
            waiting.job.id,
        )
        await _pause(admin_pool, waiting)
        row = await admin_pool.fetchrow(
            "SELECT binding_cap, needed_usd, job_amount_usd, month_amount_usd FROM dev_job_pauses"
            " WHERE job_id = $1",
            waiting.job.id,
        )
        assert dict(row) == {
            "binding_cap": "month",
            "needed_usd": Decimal("5.500000"),
            "job_amount_usd": Decimal("0"),
            "month_amount_usd": Decimal("10.000000"),
        }

    async def test_both_caps_bind_and_the_pause_records_both_amounts(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET pause_month_overflow_usd = 0.1 WHERE job_id = $1",
            waiting.job.id,
        )
        await _pause(admin_pool, waiting)
        row = await admin_pool.fetchrow(
            "SELECT binding_cap, job_amount_usd, month_amount_usd FROM dev_job_pauses"
            " WHERE job_id = $1",
            waiting.job.id,
        )
        assert row["binding_cap"] == "job"
        assert (row["job_amount_usd"], row["month_amount_usd"]) == (_STEP, _STEP)

    async def test_a_second_pause_is_the_next_step(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        first = await _pause(admin_pool, waiting)
        assert isinstance(await _answer(admin_pool, waiting, first, "extend"), Extended)
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET status = 'paused', paused_at = $2, pause_reason ="
            " 'budget_step', pause_job_overflow_usd = 1, pause_month_overflow_usd = 0,"
            " pause_month = $3 WHERE job_id = $1",
            waiting.job.id,
            waiting.now,
            waiting.month,
        )
        await admin_pool.execute(
            "UPDATE dev_jobs SET state = 'awaiting_budget' WHERE id = $1", waiting.job.id
        )
        assert await _pause(admin_pool, waiting) == first + 1

    async def test_it_refuses_a_token_that_is_not_paused(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cost_unknown'"
            " WHERE job_id = $1",
            waiting.job.id,
        )
        with pytest.raises(LookupError):
            await _pause(admin_pool, waiting)
        assert (
            await admin_pool.fetchval(
                "SELECT count(*) FROM dev_job_pauses WHERE job_id = $1", waiting.job.id
            )
            == 0
        )


class TestExtend:
    """A1.7: one transaction raises the cap, moves the expiry, and activates the token."""

    async def test_extend_raises_the_cap_moves_the_expiry_and_activates_the_token(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        before = await _token(admin_pool, waiting.job.id)

        result = await _answer(admin_pool, waiting, step, "extend")

        assert isinstance(result, Extended)
        assert result.job_amount_usd == Decimal("5.000000")
        after = await _token(admin_pool, waiting.job.id)
        assert after["status"] == "active"
        assert after["job_cap_usd"] == Decimal("10.000000")
        assert after["start_cap_usd"] == Decimal("5.000000")  # never changes
        assert after["expires_at"] == before["expires_at"] + timedelta(seconds=30)
        assert after["pause_reason"] is None and after["paused_at"] is None
        assert await admin_pool.fetchval(
            "SELECT paused_seconds FROM dev_jobs WHERE id = $1", waiting.job.id
        ) == pytest.approx(30.0)
        row = await admin_pool.fetchrow(
            "SELECT decision, job_amount_usd, month_amount_usd, user_id FROM dev_job_extensions"
            " WHERE job_id = $1 AND step = $2",
            waiting.job.id,
            step,
        )
        assert dict(row) == {
            "decision": "extend",
            "job_amount_usd": Decimal("5.000000"),
            "month_amount_usd": Decimal("0"),
            "user_id": waiting.job.user_id,
        }

    async def test_a_month_step_creates_the_ceiling_row_from_the_default(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET pause_month_overflow_usd = 0.1 WHERE job_id = $1",
            waiting.job.id,
        )
        step = await _pause(admin_pool, waiting)

        await _answer(admin_pool, waiting, step, "extend")

        cap = await admin_pool.fetchval(
            "SELECT cap_usd FROM dev_month_caps WHERE month_start = $1", waiting.month
        )
        assert cap == _MONTH_DEFAULT + _STEP

    async def test_a_second_month_step_adds_to_the_row(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "INSERT INTO dev_month_caps (month_start, cap_usd) VALUES ($1, 50)", waiting.month
        )
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET pause_month_overflow_usd = 0.1 WHERE job_id = $1",
            waiting.job.id,
        )
        step = await _pause(admin_pool, waiting)

        await _answer(admin_pool, waiting, step, "extend")

        assert await admin_pool.fetchval(
            "SELECT cap_usd FROM dev_month_caps WHERE month_start = $1", waiting.month
        ) == Decimal("55.000000")

    async def test_a_job_step_alone_leaves_the_month_ceiling_alone(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        await _answer(admin_pool, waiting, step, "extend")
        assert (
            await admin_pool.fetchval(
                "SELECT count(*) FROM dev_month_caps WHERE month_start = $1", waiting.month
            )
            == 0
        )

    async def test_the_amounts_come_from_the_pause_row_not_from_the_caller(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        """No parameter of the answer names an amount: a client cannot choose a bigger step."""
        step = await _pause(admin_pool, waiting)
        with pytest.raises(TypeError):
            await answer_step(  # type: ignore[call-arg]
                admin_pool,
                job_id=waiting.job.id,
                session_id=waiting.job.session_id,
                user_id=waiting.job.user_id,
                step=step,
                decision="extend",
                month_default_cap_usd=_MONTH_DEFAULT,
                now=waiting.now,
                job_amount_usd=Decimal("500"),
            )


class TestAnswersThatChangeNothing:
    """AC-11 (d): a second answer, an old step, a late Extend and a wrong asker change nothing."""

    async def _snapshot(self, pool: asyncpg.Pool, w: _Waiting) -> tuple[object, ...]:
        token = await _token(pool, w.job.id)
        return (
            token["status"],
            token["job_cap_usd"],
            token["expires_at"],
            await pool.fetchval(
                "SELECT count(*) FROM dev_job_extensions WHERE job_id = $1", w.job.id
            ),
            await pool.fetchval("SELECT paused_seconds FROM dev_jobs WHERE id = $1", w.job.id),
            await pool.fetchval(
                "SELECT count(*) FROM dev_month_caps WHERE month_start = $1", w.month
            ),
        )

    async def test_a_second_answer_to_the_same_step(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        assert isinstance(await _answer(admin_pool, waiting, step, "extend"), Extended)
        before = await self._snapshot(admin_pool, waiting)

        for decision in ("extend", "stop"):
            refused = await _answer(admin_pool, waiting, step, decision)
            assert refused == AnswerRefused("not_waiting") or refused == AnswerRefused(
                "already_answered"
            )

        assert await self._snapshot(admin_pool, waiting) == before

    async def test_an_answer_to_an_older_step(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        before = await self._snapshot(admin_pool, waiting)
        refused = await _answer(admin_pool, waiting, step + 1, "extend")
        assert refused == AnswerRefused("stale_step")
        assert await self._snapshot(admin_pool, waiting) == before

    async def test_a_late_extend_after_the_stop_row_of_the_system(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        stop = await write_system_stop(admin_pool, waiting.job.id, step, now=waiting.now)
        assert stop.decision == "stop" and stop.user_id is None
        before = await self._snapshot(admin_pool, waiting)

        refused = await _answer(admin_pool, waiting, step, "extend")

        assert refused == AnswerRefused("already_answered")
        assert await self._snapshot(admin_pool, waiting) == before
        assert (await _token(admin_pool, waiting.job.id))["status"] == "paused"

    async def test_an_extend_for_a_token_that_a_settle_stopped(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        """AC-11 (f): a `cost_unknown` stop while paused wins; a later Extend does not restart it."""
        step = await _pause(admin_pool, waiting)
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET status = 'stopped', stop_reason = 'cost_unknown'"
            " WHERE job_id = $1",
            waiting.job.id,
        )

        refused = await _answer(admin_pool, waiting, step, "extend")

        assert refused == AnswerRefused("not_paused")
        token = await _token(admin_pool, waiting.job.id)
        assert (token["status"], token["stop_reason"], token["job_cap_usd"]) == (
            "stopped",
            "cost_unknown",
            Decimal("5.000000"),
        )
        assert (
            await admin_pool.fetchval(
                "SELECT count(*) FROM dev_job_extensions WHERE job_id = $1", waiting.job.id
            )
            == 0
        )

    @pytest.mark.parametrize(
        "override",
        [{"user_id": "other"}, {"session_id": "other"}, {"job_id": "other"}],
    )
    async def test_the_wrong_owner_session_or_job(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting, override: dict[str, str]
    ) -> None:
        step = await _pause(admin_pool, waiting)
        before = await self._snapshot(admin_pool, waiting)
        key = next(iter(override))
        refused = await _answer(admin_pool, waiting, step, "extend", **{key: uuid4()})
        assert refused == AnswerRefused("not_found")
        assert await self._snapshot(admin_pool, waiting) == before

    async def test_a_job_that_does_not_wait(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        await admin_pool.execute(
            "UPDATE dev_jobs SET state = 'running' WHERE id = $1", waiting.job.id
        )
        assert await _answer(admin_pool, waiting, step, "extend") == AnswerRefused("not_waiting")

    async def test_an_unknown_decision(self, admin_pool: asyncpg.Pool, waiting: _Waiting) -> None:
        step = await _pause(admin_pool, waiting)
        assert await _answer(admin_pool, waiting, step, "approve") == AnswerRefused("bad_decision")


class TestStop:
    async def test_stop_writes_a_stop_row_and_changes_no_cap(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)

        result = await _answer(admin_pool, waiting, step, "stop")

        assert isinstance(result, Stopped)
        row = await read_answer(admin_pool, waiting.job.id, step)
        assert row is not None
        assert (row.decision, row.job_amount_usd, row.user_id) == (
            "stop",
            Decimal("0"),
            waiting.job.user_id,
        )
        token = await _token(admin_pool, waiting.job.id)
        assert (token["status"], token["job_cap_usd"]) == ("paused", Decimal("5.000000"))

    async def test_the_system_stop_returns_the_answer_that_won(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        assert isinstance(await _answer(admin_pool, waiting, step, "extend"), Extended)

        answer = await write_system_stop(admin_pool, waiting.job.id, step, now=waiting.now)

        assert answer.decision == "extend"  # the owner's answer stands; no second row
        assert (
            await admin_pool.fetchval(
                "SELECT count(*) FROM dev_job_extensions WHERE job_id = $1", waiting.job.id
            )
            == 1
        )


class TestRaces:
    async def test_extend_and_a_system_stop_at_the_same_time_leave_one_row(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)

        results = await asyncio.gather(
            _answer(admin_pool, waiting, step, "extend"),
            write_system_stop(admin_pool, waiting.job.id, step, now=waiting.now),
        )

        decisions = await admin_pool.fetch(
            "SELECT decision FROM dev_job_extensions WHERE job_id = $1", waiting.job.id
        )
        assert len(decisions) == 1
        token = await _token(admin_pool, waiting.job.id)
        if decisions[0]["decision"] == "extend":
            assert isinstance(results[0], Extended)
            assert token["status"] == "active"
            assert token["job_cap_usd"] == Decimal("10.000000")
        else:
            assert isinstance(results[0], AnswerRefused)
            assert token["status"] == "paused"
            assert token["job_cap_usd"] == Decimal("5.000000")

    async def test_two_extends_at_the_same_time_raise_the_cap_once(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)

        results = await asyncio.gather(
            _answer(admin_pool, waiting, step, "extend"),
            _answer(admin_pool, waiting, step, "extend"),
        )

        assert sorted(type(r).__name__ for r in results) == ["AnswerRefused", "Extended"]
        assert (await _token(admin_pool, waiting.job.id))["job_cap_usd"] == Decimal("10.000000")


class TestTheOneJobSlot:
    async def test_a_second_active_job_is_refused_while_one_waits(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting, make_job: MakeJob
    ) -> None:
        """AC-11 (e): a direct INSERT is refused by the one-job index, not by the code."""
        with pytest.raises(asyncpg.UniqueViolationError) as caught:
            await make_job()
        assert caught.value.constraint_name == "dev_jobs_one_active"


class TestTheTimeLimit:
    async def test_paused_time_does_not_count_against_the_limit(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        """A1.7 (AC-17): started 10 min ago, 3 min of it paused: the limit leaves 53 min."""
        store = JobStore(admin_pool)
        await admin_pool.execute(
            "UPDATE dev_jobs SET paused_seconds = 180, started_at = clock_timestamp() - interval"
            " '10 minutes' WHERE id = $1",
            waiting.job.id,
        )
        left = await store.seconds_left(waiting.job.id, 3600.0)
        assert left == pytest.approx(3600 - 600 + 180, abs=5)


class TestTheSpendBounds:
    """AC-2 of the ticket: spend never passes a cap that the owner approved."""

    @staticmethod
    async def violations(pool: asyncpg.Pool, job_id: UUID, month: date) -> list[str]:
        problems: list[str] = []
        job = await pool.fetchrow(
            """
            SELECT t.start_cap_usd, t.job_cap_usd,
                   COALESCE(SUM(e.job_amount_usd) FILTER (WHERE e.decision = 'extend'), 0) AS steps,
                   COALESCE(s.committed_usd + s.reserved_usd, 0) AS spent
              FROM dev_job_tokens t
              LEFT JOIN dev_job_extensions e ON e.job_id = t.job_id
              LEFT JOIN dev_job_spend s ON s.job_id = t.job_id
             WHERE t.job_id = $1
             GROUP BY t.start_cap_usd, t.job_cap_usd, s.committed_usd, s.reserved_usd
            """,
            job_id,
        )
        assert job is not None
        if job["job_cap_usd"] != job["start_cap_usd"] + job["steps"]:
            problems.append("the job cap is not the start cap plus the approved steps")
        if job["spent"] > job["start_cap_usd"] + job["steps"]:
            problems.append("job spend passes the start cap plus the approved steps")
        month_steps = await pool.fetchval(
            "SELECT COALESCE(SUM(e.month_amount_usd), 0) FROM dev_job_extensions e"
            " JOIN dev_job_pauses p ON p.job_id = e.job_id AND p.step = e.step"
            " WHERE e.job_id = $1 AND p.month_start = $2 AND e.decision = 'extend'",
            job_id,
            month,
        )
        cap = await pool.fetchval(
            "SELECT cap_usd FROM dev_month_caps WHERE month_start = $1", month
        )
        if cap is not None and cap != _MONTH_DEFAULT + month_steps:
            problems.append("the month ceiling is not the default plus the approved steps")
        return problems

    async def test_after_extends_the_caps_equal_the_start_plus_the_approved_steps(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET pause_month_overflow_usd = 0.1 WHERE job_id = $1",
            waiting.job.id,
        )
        step = await _pause(admin_pool, waiting)
        await _answer(admin_pool, waiting, step, "extend")
        assert await self.violations(admin_pool, waiting.job.id, waiting.month) == []

    async def test_the_check_has_teeth_it_finds_a_cap_that_grew_without_a_row(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET job_cap_usd = 50 WHERE job_id = $1", waiting.job.id
        )
        found = await self.violations(admin_pool, waiting.job.id, waiting.month)
        assert "the job cap is not the start cap plus the approved steps" in found


class TestTheReceiverIsNotBlocked:
    """FRE-1826 review, note 4: a held job row must not stall the answer for a long time."""

    async def test_an_answer_that_waits_for_the_job_row_returns_busy_and_changes_nothing(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        step = await _pause(admin_pool, waiting)
        async with admin_pool.acquire() as holder, holder.transaction():
            await holder.fetchval(
                "SELECT id FROM dev_jobs WHERE id = $1 FOR UPDATE", waiting.job.id
            )
            started = asyncio.get_running_loop().time()
            refused = await _answer(admin_pool, waiting, step, "extend", lock_timeout_ms=200)
            waited = asyncio.get_running_loop().time() - started

        assert refused == AnswerRefused("busy")
        assert waited < 2.0
        assert await read_answer(admin_pool, waiting.job.id, step) is None
        assert (await _token(admin_pool, waiting.job.id))["status"] == "paused"
        # The owner can try again when the row is free.
        assert isinstance(await _answer(admin_pool, waiting, step, "extend"), Extended)

    async def test_the_default_wait_for_the_row_is_short(self) -> None:
        import inspect

        default = inspect.signature(answer_step).parameters["lock_timeout_ms"].default
        assert 0 < default <= 3000


class TestThePausedTimeIsBounded:
    """FRE-1826 review, note 7: the extra time cannot pass the question window plus a minute."""

    async def test_a_pause_older_than_the_window_adds_at_most_the_window_and_a_minute(
        self, admin_pool: asyncpg.Pool, waiting: _Waiting
    ) -> None:
        from personal_agent.dev_agent.budget import BUDGET_WAIT_SECONDS

        step = await _pause(admin_pool, waiting)
        before = await _token(admin_pool, waiting.job.id)
        await admin_pool.execute(
            "UPDATE dev_job_tokens SET paused_at = $2 WHERE job_id = $1",
            waiting.job.id,
            waiting.now - timedelta(hours=3),
        )

        assert isinstance(await _answer(admin_pool, waiting, step, "extend"), Extended)

        limit = BUDGET_WAIT_SECONDS + 60
        assert await admin_pool.fetchval(
            "SELECT paused_seconds FROM dev_jobs WHERE id = $1", waiting.job.id
        ) == pytest.approx(limit)
        after = await _token(admin_pool, waiting.job.id)
        assert after["expires_at"] == before["expires_at"] + timedelta(seconds=limit)
