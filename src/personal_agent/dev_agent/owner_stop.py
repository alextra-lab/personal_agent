"""The owner's Stop for a running dev-agent job (ADR-0159 Amendment 2, A6; FRE-1948).

The Stop button on the job card sends one request. :func:`request_owner_stop` only records it:
it sets the job's token to ``stopped`` with the reason ``owner_stop``. That is the stop signal that
the broker already uses (D5.8). The broker refuses the next model call at once, and the supervisor,
which owns the job, reads the stop at its next lease renewal. Its existing path then revokes the
token, stops the container, saves the work on the job branch and ends the job as
``stopped_by_owner``. No second mechanism, and no tool for the model: only the owner's tap reaches
this code.

Lock order. The request locks the token row, and never the job row. The job row is held for long
by the fenced actions of the supervisor (the save step), and the request must not wait for it. The
broker locks the token row too, so the two serialise on it. The supervisor reads the token under
the same lock when it revokes it, so a stop that commits first is read, and a stop that comes later
finds ``revoked`` and changes nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.dev_agent.jobs import END_STATES, JobState

log = structlog.get_logger(__name__)

#: How long a request waits for the token row before it replies ``busy``.
STOP_LOCK_TIMEOUT_MS = 2000

#: The reason that the request writes to ``dev_job_tokens.stop_reason``.
OWNER_STOP_REASON = "owner_stop"

StopResult = Literal[
    "accepted",
    "not_found",
    "already_ended",
    "not_started",
    "finishing",
    "already_stopped",
    "busy",
]


async def request_owner_stop(
    pool: asyncpg.Pool,
    *,
    job_id: UUID,
    session_id: UUID,
    user_id: UUID,
    now: datetime,
    lock_timeout_ms: int = STOP_LOCK_TIMEOUT_MS,
) -> StopResult:
    """Record the owner's request to stop a job. Only a running or waiting job can be stopped.

    Args:
        pool: The gateway's pool.
        job_id: The job that the card showed.
        session_id: The session of the owner's connection. It must be the job's session.
        user_id: The owner of the connection. It must be the job's owner.
        now: The instant of the request.
        lock_timeout_ms: How long to wait for the token row before the answer is ``busy``.

    Returns:
        ``accepted``: the token is stopped, and the supervisor ends the job. A refusal changes
        nothing: ``not_found`` (no such job, or not this owner's or session's, the same answer as
        the budget answer), ``already_ended`` (the job has an end state), ``not_started`` (no
        token yet: the job is queued or still prepares its repo; try again), ``finishing`` (the
        agent has stopped already and the job saves, checks or delivers), ``already_stopped`` (a
        stop is under way: the owner's or the broker's) or ``busy`` (the token row stayed locked;
        try again).
    """
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}")
            job = await conn.fetchrow(
                "SELECT state, session_id, user_id FROM dev_jobs WHERE id = $1", job_id
            )
            if job is None or job["session_id"] != session_id or job["user_id"] != user_id:
                return "not_found"
            token = await conn.fetchrow(
                "SELECT status FROM dev_job_tokens WHERE job_id = $1 FOR UPDATE", job_id
            )
            # Read the state after the lock: every end state starts with the revoke, which needs it.
            state = JobState(
                await conn.fetchval("SELECT state FROM dev_jobs WHERE id = $1", job_id)
            )
            if state in END_STATES:
                return "already_ended"
            if token is None:
                return "not_started"
            if token["status"] == "revoked":
                return "finishing"
            if token["status"] == "stopped":
                return "already_stopped"
            await conn.execute(
                """
                UPDATE dev_job_tokens
                   SET status = 'stopped', stop_reason = $2, updated_at = $3
                 WHERE job_id = $1 AND status IN ('active', 'paused')
                """,
                job_id,
                OWNER_STOP_REASON,
                now,
            )
            log.info("dev_job_owner_stop_requested", job_id=str(job_id), trace_id=None)
            return "accepted"
    except asyncpg.LockNotAvailableError:
        return "busy"
