"""The budget steps of a dev-agent job (ADR-0159 Amendment 1, A1.4-A1.9; FRE-1826).

A job starts with a cap of USD 5. When the broker refuses a call that does not fit a cap, it pauses
the job's token. The supervisor then writes a **pause row** (:func:`record_pause`) and the job
waits for the owner. The owner's answer is one row in ``dev_job_extensions``, unique for each job
and step. Three paths write that row, and the unique key lets only one of them win:

* :func:`answer_step` for the owner's Extend or Stop. It is the only code that raises a cap, and
  the PWA answer path is its only caller. No tool and no model path reaches it (D10.4);
* :func:`write_system_stop` for the stop of the system: no answer in 15 minutes, a token stop
  (``cost_unknown``, a cost-gate refusal) and recovery. It writes no amount.

The amounts of an Extend come from the pause row. The caller of :func:`answer_step` names the job,
the step and the decision, never an amount, so a client cannot choose a bigger step.

Lock order. :func:`answer_step` locks the job row, then the token row. The broker locks the token
row, then the counters, and never touches ``dev_jobs``, so the two orders cannot form a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Literal
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog

log = structlog.get_logger(__name__)

#: How long a budget question waits for the owner (A1.5).
BUDGET_WAIT_SECONDS = 900.0

#: The most paused time that one answer can add to a job: the window and one minute of slack
#: (a late supervisor poll). It bounds a clock skew or an old ``paused_at`` (FRE-1826 review).
MAX_PAUSED_SECONDS = BUDGET_WAIT_SECONDS + 60.0

#: How long an answer waits for the job row before it replies ``busy``. The row is held by a
#: fenced action of the supervisor, which can last long (the save step).
ANSWER_LOCK_TIMEOUT_MS = 2000

Decision = Literal["extend", "stop"]
BindingCap = Literal["job", "month"]
RefusalReason = Literal[
    "bad_decision",
    "not_found",
    "already_answered",
    "not_waiting",
    "stale_step",
    "not_paused",
    "busy",
]


@dataclass(frozen=True)
class Pause:
    """One ``dev_job_pauses`` row.

    Attributes:
        job_id: The job.
        step: The step number, from 1.
        binding_cap: The cap that the refused call did not fit: ``job``, or ``month`` when only the
            month ceiling lacked room.
        needed_usd: The amount that the binding cap lacked for the refused call.
        job_amount_usd: What an Extend adds to the job cap (A1.5): the smallest multiple of the
            step that fits the call, or 0 when the job cap had room.
        month_amount_usd: What an Extend adds to the ceiling of ``month_start``, or 0.
        month_start: The UTC month of the refused call.
        started_at: When the supervisor wrote the row.
    """

    job_id: UUID
    step: int
    binding_cap: BindingCap
    needed_usd: Decimal
    job_amount_usd: Decimal
    month_amount_usd: Decimal
    month_start: date
    started_at: datetime


@dataclass(frozen=True)
class Answer:
    """One ``dev_job_extensions`` row.

    Attributes:
        decision: ``extend`` or ``stop``.
        job_amount_usd: What the answer added to the job cap. 0 for a stop.
        month_amount_usd: What the answer added to the month ceiling. 0 for a stop.
        user_id: The owner, or ``None`` for a stop that the system wrote.
    """

    decision: Decision
    job_amount_usd: Decimal
    month_amount_usd: Decimal
    user_id: UUID | None


@dataclass(frozen=True)
class Extended:
    """The owner's Extend committed. The token is ``active`` again."""

    step: int
    job_amount_usd: Decimal
    month_amount_usd: Decimal


@dataclass(frozen=True)
class Stopped:
    """The owner's Stop is recorded. The supervisor ends the job."""

    step: int


@dataclass(frozen=True)
class AnswerRefused:
    """The answer changed nothing.

    Attributes:
        reason: ``bad_decision``; ``not_found`` (no such job, or not this owner's or session's);
            ``already_answered`` (a second answer, or the stop of the system came first);
            ``not_waiting`` (the job is not at ``awaiting_budget``); ``stale_step`` (not the step
            that waits); ``not_paused`` (a stop won over the pause, A1.3); ``busy`` (the job row
            stayed locked past the lock timeout: nothing changed, try again).
    """

    reason: RefusalReason


def step_amount(overflow: Decimal, step_usd: Decimal) -> Decimal:
    """Return the smallest multiple of ``step_usd`` that covers ``overflow`` (A1.5, Q4).

    Args:
        overflow: The amount that a cap lacks.
        step_usd: The size of one step.

    Returns:
        0 when nothing lacks, else a positive multiple of the step.
    """
    if overflow <= 0:
        return Decimal(0)
    return (overflow / step_usd).to_integral_value(rounding=ROUND_CEILING) * step_usd


def _answer(row: asyncpg.Record) -> Answer:
    return Answer(
        decision=row["decision"],
        job_amount_usd=row["job_amount_usd"],
        month_amount_usd=row["month_amount_usd"],
        user_id=row["user_id"],
    )


async def record_pause(
    conn: asyncpg.Connection, job_id: UUID, *, step_usd: Decimal, now: datetime
) -> Pause:
    """Write the pause row of a paused token (A1.4). Call it inside the supervisor's fence.

    Args:
        conn: The fenced transaction's connection.
        job_id: The job.
        step_usd: The size of one budget step.
        now: The instant of the row.

    Returns:
        The new pause, one step after the job's last one.

    Raises:
        LookupError: If the job has no token, or its token is not ``paused``.
    """
    token = await conn.fetchrow(
        """
        SELECT status, pause_job_overflow_usd, pause_month_overflow_usd, pause_month
          FROM dev_job_tokens WHERE job_id = $1 FOR UPDATE
        """,
        job_id,
    )
    if token is None or token["status"] != "paused":
        raise LookupError(f"the token of job {job_id} is not paused")
    job_overflow: Decimal = token["pause_job_overflow_usd"] or Decimal(0)
    month_overflow: Decimal = token["pause_month_overflow_usd"] or Decimal(0)
    step = 1 + int(
        await conn.fetchval(
            "SELECT COALESCE(MAX(step), 0) FROM dev_job_pauses WHERE job_id = $1", job_id
        )
    )
    pause = Pause(
        job_id=job_id,
        step=step,
        binding_cap="job" if job_overflow > 0 else "month",
        needed_usd=max(job_overflow, month_overflow),
        job_amount_usd=step_amount(job_overflow, step_usd),
        month_amount_usd=step_amount(month_overflow, step_usd),
        month_start=token["pause_month"],
        started_at=now,
    )
    await conn.execute(
        """
        INSERT INTO dev_job_pauses (job_id, step, binding_cap, needed_usd, job_amount_usd,
                                    month_amount_usd, month_start, started_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """,
        pause.job_id,
        pause.step,
        pause.binding_cap,
        pause.needed_usd,
        pause.job_amount_usd,
        pause.month_amount_usd,
        pause.month_start,
        pause.started_at,
    )
    log.info(
        "dev_job_budget_pause_recorded",
        job_id=str(job_id),
        step=step,
        binding_cap=pause.binding_cap,
        needed_usd=float(pause.needed_usd),
        job_amount_usd=float(pause.job_amount_usd),
        month_amount_usd=float(pause.month_amount_usd),
        trace_id=None,
    )
    return pause


async def read_answer(
    pool: asyncpg.Pool | asyncpg.Connection, job_id: UUID, step: int
) -> Answer | None:
    """Return the answer to a step, or ``None`` while the question waits.

    Args:
        pool: A pool or a connection.
        job_id: The job.
        step: The step number.

    Returns:
        The answer row, or ``None``.
    """
    row = await pool.fetchrow(
        "SELECT decision, job_amount_usd, month_amount_usd, user_id FROM dev_job_extensions"
        " WHERE job_id = $1 AND step = $2",
        job_id,
        step,
    )
    return None if row is None else _answer(row)


async def write_system_stop(
    pool: asyncpg.Pool | asyncpg.Connection, job_id: UUID, step: int, *, now: datetime
) -> Answer:
    """Write the stop row of the system, unless an answer exists already (A1.8).

    Every path out of ``awaiting_budget`` that the owner did not choose calls it: no answer in 15
    minutes, a token stop and recovery. After it, a late Extend fails.

    Args:
        pool: A pool or a connection.
        job_id: The job.
        step: The step that waits.
        now: The instant of the row.

    Returns:
        The answer that stands for the step: the new stop row, or the owner's earlier answer.
    """
    await pool.execute(
        """
        INSERT INTO dev_job_extensions (job_id, step, decision, job_amount_usd, month_amount_usd,
                                        user_id, created_at)
        VALUES ($1, $2, 'stop', 0, 0, NULL, $3)
        ON CONFLICT (job_id, step) DO NOTHING
        """,
        job_id,
        step,
        now,
    )
    answer = await read_answer(pool, job_id, step)
    assert answer is not None
    return answer


async def is_unanswered(pool: asyncpg.Pool, job_id: UUID, step: int) -> bool:
    """Return whether the step still waits for an answer (the push reads it, A5).

    Args:
        pool: A pool.
        job_id: The job.
        step: The step number.

    Returns:
        ``True`` when no answer row exists.
    """
    return await read_answer(pool, job_id, step) is None


async def answer_step(
    pool: asyncpg.Pool,
    *,
    job_id: UUID,
    session_id: UUID,
    user_id: UUID,
    step: int,
    decision: str,
    month_default_cap_usd: Decimal,
    now: datetime,
    lock_timeout_ms: int = ANSWER_LOCK_TIMEOUT_MS,
) -> Extended | Stopped | AnswerRefused:
    """Record the owner's answer to the budget question (A1.6, A1.7). One transaction.

    Extend requires that the job is ``awaiting_budget`` at ``step`` and that the token is
    ``paused``. It inserts the ``extend`` row, raises the job cap and the month ceiling by the
    amounts of the pause row, moves the token's expiry forward by the paused time, adds that time
    to the job's ``paused_seconds`` and sets the token to ``active``. The supervisor sends the
    continue prompt after the commit. Stop inserts the ``stop`` row only. A second answer, an
    answer to another step, a late answer and an answer from another owner change nothing.

    Args:
        pool: The gateway's pool.
        job_id: The job that the owner answers for.
        session_id: The session of the owner's connection. It must be the job's session.
        user_id: The owner of the connection. It must be the job's owner.
        step: The step that the card showed.
        decision: ``extend`` or ``stop``.
        month_default_cap_usd: The month ceiling of ``broker.yaml``. It is the base of the first
            month step.
        now: The instant of the answer.
        lock_timeout_ms: How long to wait for the job row before the answer returns ``busy``.

    Returns:
        The result. A refusal writes nothing.
    """
    if decision not in ("extend", "stop"):
        return AnswerRefused("bad_decision")
    try:
        async with pool.acquire() as conn, conn.transaction():
            # The receiver of the WebSocket calls this. It must not wait for a fenced action.
            await conn.execute(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}")
            job = await conn.fetchrow(
                "SELECT state, session_id, user_id FROM dev_jobs WHERE id = $1 FOR UPDATE", job_id
            )
            if job is None or job["session_id"] != session_id or job["user_id"] != user_id:
                return AnswerRefused("not_found")
            if await read_answer(conn, job_id, step) is not None:
                return AnswerRefused("already_answered")
            if job["state"] != "awaiting_budget":
                return AnswerRefused("not_waiting")
            pause = await conn.fetchrow(
                "SELECT step, job_amount_usd, month_amount_usd, month_start FROM dev_job_pauses"
                " WHERE job_id = $1 ORDER BY step DESC LIMIT 1",
                job_id,
            )
            if pause is None or pause["step"] != step:
                return AnswerRefused("stale_step")
            if decision == "stop":
                await conn.execute(
                    "INSERT INTO dev_job_extensions (job_id, step, decision, job_amount_usd,"
                    " month_amount_usd, user_id, created_at) VALUES ($1, $2, 'stop', 0, 0, $3, $4)",
                    job_id,
                    step,
                    user_id,
                    now,
                )
                log.info(
                    "dev_job_budget_stop_answered", job_id=str(job_id), step=step, trace_id=None
                )
                return Stopped(step)
            token = await conn.fetchrow(
                "SELECT status, paused_at FROM dev_job_tokens WHERE job_id = $1 FOR UPDATE", job_id
            )
            if token is None or token["status"] != "paused":
                return AnswerRefused("not_paused")
            job_amount: Decimal = pause["job_amount_usd"]
            month_amount: Decimal = pause["month_amount_usd"]
            paused_at: datetime | None = token["paused_at"]
            paused_for = (
                min(MAX_PAUSED_SECONDS, max(0.0, (now - paused_at).total_seconds()))
                if paused_at
                else 0.0
            )
            await conn.execute(
                "INSERT INTO dev_job_extensions (job_id, step, decision, job_amount_usd,"
                " month_amount_usd, user_id, created_at) VALUES ($1, $2, 'extend', $3, $4, $5, $6)",
                job_id,
                step,
                job_amount,
                month_amount,
                user_id,
                now,
            )
            await conn.execute(
                """
                UPDATE dev_job_tokens
                   SET job_cap_usd = job_cap_usd + $2,
                       expires_at = expires_at + make_interval(secs => $3),
                       status = 'active', pause_reason = NULL, pause_job_overflow_usd = NULL,
                       pause_month_overflow_usd = NULL, pause_month = NULL, paused_at = NULL,
                       updated_at = $4
                 WHERE job_id = $1
                """,
                job_id,
                job_amount,
                paused_for,
                now,
            )
            if month_amount > 0:
                await conn.execute(
                    """
                    INSERT INTO dev_month_caps (month_start, cap_usd, updated_at)
                    VALUES ($1, $2::numeric + $3::numeric, $4)
                    ON CONFLICT (month_start)
                    DO UPDATE SET cap_usd = dev_month_caps.cap_usd + $3::numeric, updated_at = $4
                    """,
                    pause["month_start"],
                    month_default_cap_usd,
                    month_amount,
                    now,
                )
            await conn.execute(
                "UPDATE dev_jobs SET paused_seconds = paused_seconds + $2 WHERE id = $1",
                job_id,
                paused_for,
            )
            log.info(
                "dev_job_budget_extended",
                job_id=str(job_id),
                step=step,
                job_amount_usd=float(job_amount),
                month_amount_usd=float(month_amount),
                paused_seconds=paused_for,
                trace_id=None,
            )
            return Extended(step, job_amount, month_amount)
    except asyncpg.LockNotAvailableError:
        return AnswerRefused("busy")
    except asyncpg.UniqueViolationError:
        # The stop of the system won the race for the (job, step) key. The transaction rolled back.
        return AnswerRefused("already_answered")


async def close_open_question(
    pool: asyncpg.Pool | asyncpg.Connection, job_id: UUID, *, now: datetime
) -> None:
    """Write the system stop row for the job's newest pause, if no answer exists (A1.8).

    The end of a job calls it, so a job that ends at any state leaves no question without an
    answer row, and a late Extend fails.

    Args:
        pool: A pool or a connection.
        job_id: The job.
        now: The instant of the row.
    """
    step = await pool.fetchval("SELECT max(step) FROM dev_job_pauses WHERE job_id = $1", job_id)
    if step is not None:
        await write_system_stop(pool, job_id, int(step), now=now)
