"""The job card: the payload of the ``dev_job`` event and the sink that sends it (ADR-0159 D10.6; FRE-1688).

Every payload is the complete card state, built from the ``dev_jobs`` row. The newest payload wins,
so a replayed or repeated event cannot corrupt the card. Three paths produce a payload:

* the supervisor's state and end events, through :class:`PoolJobEventSink`;
* the adapter's step events, through the same sink, throttled;
* the attach snapshot, through :class:`JobCardStore`. The attach replay does not replay old events
  after a job ended, so the snapshot is what a page that loads after the end receives.

Delivery is best effort and never changes a job: a failed read or emit is logged and dropped.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog
import yaml  # type: ignore[import-untyped]
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.config import settings
from personal_agent.dev_agent.budget import BUDGET_WAIT_SECONDS
from personal_agent.dev_agent.jobs import END_STATES, JobState

log = structlog.get_logger(__name__)

JobEventKind = Literal["state", "step", "end"]


class EmitDevJob(Protocol):
    """Sends a payload to a session. ``emit_dev_job`` in the transport satisfies it."""

    def __call__(self, *, session_id: str, payload: dict[str, object]) -> Awaitable[bool]:
        """Send the payload.

        Args:
            session_id: The target session.
            payload: The card.

        Returns:
            Whether the event was persisted.
        """
        ...


#: The row of a job with its spend: the final spend once ended, else the committed spend so far.
JOB_CARD_SQL = """
    SELECT j.id, j.session_id, j.mode, j.kind, j.state, j.failure_reason, j.check_result, j.repo,
           j.result_artifact_id, j.main_moved, j.result_commit, j.save_problem, j.repo_deleted_at,
           (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                       'system', g.system, 'file_name', g.file_name, 'size_bytes', g.size_bytes,
                       'sha256', g.sha256, 'libc_floor', g.libc_floor) ORDER BY g.system), '[]'::jsonb)
              FROM dev_job_programs g WHERE g.job_id = j.id) AS programs,
           COALESCE(j.spend_usd, s.committed_usd) AS spend_usd,
           t.job_cap_usd AS token_cap_usd,
           p.step AS budget_step, p.binding_cap AS budget_binding_cap,
           p.needed_usd AS budget_needed_usd, p.job_amount_usd AS budget_job_usd,
           p.month_amount_usd AS budget_month_usd, p.started_at AS budget_started_at
      FROM dev_jobs j
      LEFT JOIN dev_job_spend s ON s.job_id = j.id
      LEFT JOIN dev_job_tokens t ON t.job_id = j.id
      LEFT JOIN LATERAL (
          SELECT step, binding_cap, needed_usd, job_amount_usd, month_amount_usd, started_at
            FROM dev_job_pauses WHERE job_id = j.id ORDER BY step DESC LIMIT 1
      ) p ON j.state = 'awaiting_budget'
"""

_ENDED = frozenset(state.value for state in END_STATES)

#: The least time between two step events of one job. Each event is stored in ``session_events``.
STEP_INTERVAL_SECONDS = 10.0

#: The longest time that one card event can take, from the read to the send.
NOTIFY_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class CardContext:
    """What the card needs that the job row does not hold.

    Attributes:
        cap_usd: The per-job spend cap in USD, or ``None`` when unknown.
        repo_base_url: The URL of the GitHub organization, without a trailing slash, or ``None``.
    """

    cap_usd: Decimal | None
    repo_base_url: str | None


_context: CardContext | None = None


def card_context() -> CardContext:
    """Return the card context from the broker config and the settings.

    A successful read is kept. A failed read is not, so a later card can still get the cap.

    Returns:
        The context. A missing broker config gives no cap, and the card then shows no cap.
    """
    global _context
    if _context is not None:
        return _context
    from personal_agent.dev_broker.config import load_broker_config

    org = settings.dev_agent_github_org
    base_url = f"https://github.com/{org}" if org else None
    try:
        cap = load_broker_config().job_cap_usd
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log.warning("dev_job_card_cap_unknown", error_type=type(exc).__name__, trace_id=None)
        return CardContext(cap_usd=None, repo_base_url=base_url)
    _context = CardContext(cap_usd=cap, repo_base_url=base_url)
    return _context


def _check_result(value: object) -> dict[str, object] | None:
    """Return what the card shows of the check result: ``passed`` and the steps.

    The asyncpg pool returns JSONB as text. The digests of D7.5 stay in the row.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    return {"passed": value.get("passed"), "steps": value.get("steps", [])}


def _check_value(value: object) -> dict[str, object] | None:
    """Return the stored check result as a dict. The pool gives JSONB as text."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _programs(row: Mapping[str, object], *, offered: bool) -> list[dict[str, object]]:
    """Return the downloads of a job, for the card (FRE-1975).

    The rows come from ``dev_job_programs``. They show only on a job that succeeded and whose repo
    the owner did not delete, so a failed or stopped job never offers a file, whatever its row says.
    A query that does not read the column (an old caller) gives no download. No object key is read.

    Args:
        row: A row of :data:`JOB_CARD_SQL`.
        offered: Whether the job state and the repo allow a download.

    Returns:
        One dict for each system, with the system, the file name, the size, the SHA-256 and the lowest
        glibc version (or ``None``).
    """
    value = row.get("programs")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not offered or not isinstance(value, list):
        return []
    keys = ("system", "file_name", "size_bytes", "sha256", "libc_floor")
    return [{key: item.get(key) for key in keys} for item in value if isinstance(item, dict)]


def _budget(row: Mapping[str, object]) -> dict[str, object] | None:
    """Return the open budget question of a waiting job, or ``None`` (A1.5).

    ``extend_usd`` is what Extend adds to the job cap, or to the month ceiling when only the month
    lacked room. ``answer_by`` is the instant at which the question ends with a stop.
    """
    step = row.get("budget_step")
    started = row.get("budget_started_at")
    if step is None or not isinstance(started, datetime):
        return None
    job_usd = row["budget_job_usd"]
    month_usd = row["budget_month_usd"]
    extend = job_usd if job_usd else month_usd
    return {
        "step": step,
        "binding_cap": row["budget_binding_cap"],
        "needed_usd": str(row["budget_needed_usd"]),
        "extend_usd": str(extend),
        "job_amount_usd": str(job_usd),
        "month_amount_usd": str(month_usd),
        "answer_by": (started + timedelta(seconds=BUDGET_WAIT_SECONDS)).isoformat(),
    }


def card_payload(
    row: Mapping[str, object],
    *,
    event: JobEventKind,
    step: str | None,
    context: CardContext,
) -> dict[str, object]:
    """Build the card payload from a job row.

    Args:
        row: A row of :data:`JOB_CARD_SQL`.
        event: Which event this payload belongs to.
        step: The latest step of the OpenCode event stream, or ``None``.
        context: The cap and the repo base URL.

    Returns:
        A JSON-serializable dict. Spend and cap are decimal strings, so no float rounds them.
    """
    spend = row["spend_usd"]
    artifact = row["result_artifact_id"]
    repo = row["repo"]
    state = str(row["state"])
    # FRE-1976: the owner deleted the repo. The card then names it and links to nothing. A row
    # from a query that does not read the column has no such key.
    deleted_at = row.get("repo_deleted_at")
    repo_url = (
        f"{context.repo_base_url}/{repo}"
        if repo and context.repo_base_url and deleted_at is None
        else None
    )
    # The branch exists when the gateway pushed a head. That holds at every end state (A2.3).
    branch_url = (
        f"{repo_url}/tree/job/{row['id']}"
        if repo_url and row["result_commit"] is not None
        else None
    )
    token_cap = row.get("token_cap_usd")
    cap = token_cap if token_cap is not None else context.cap_usd
    check = _check_value(row["check_result"])
    # FRE-1975: a program is offered when the job succeeded and the repo is not deleted.
    offered = state == JobState.SUCCEEDED and deleted_at is None
    note = check.get("program_note") if check is not None else None
    return {
        "event": event,
        "job_id": str(row["id"]),
        "mode": row["mode"],
        "kind": row["kind"],
        "state": state,
        "ended": state in _ENDED,
        "step": step,
        "spend_usd": None if spend is None else str(spend),
        # The cap is the token's: it grows with each approved step (A1.7).
        "cap_usd": None if cap is None else str(cap),
        "budget": _budget(row) if state == JobState.AWAITING_BUDGET else None,
        "failure_reason": row["failure_reason"],
        "check_result": _check_result(row["check_result"]),
        "repo": repo,
        "repo_deleted_at": deleted_at.isoformat() if isinstance(deleted_at, datetime) else None,
        "repo_url": repo_url,
        "branch_url": branch_url,
        "save_problem": row["save_problem"],
        "result_artifact_id": None if artifact is None else str(artifact),
        "main_moved": row["main_moved"],
        "programs": _programs(row, offered=offered),
        # Why a job that succeeded has no download: a code that the card turns into a sentence.
        "program_note": note if offered and isinstance(note, str) else None,
    }


class JobEventSink(Protocol):
    """Receives the job's events from the supervisor and the adapter."""

    async def notify(self, job_id: UUID, event: JobEventKind, step: str | None = None) -> None:
        """Publish the job's current card. Never raises.

        Args:
            job_id: The job.
            event: The kind of event.
            step: The latest step, for a ``step`` event.
        """
        ...


class NullJobEventSink:
    """The sink that does nothing."""

    async def notify(self, job_id: UUID, event: JobEventKind, step: str | None = None) -> None:
        """Do nothing.

        Args:
            job_id: The job.
            event: The kind of event.
            step: The latest step.
        """


class PoolJobEventSink:
    """Reads the job row and sends the card to the job's session."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        emit: EmitDevJob,
        *,
        context: CardContext | None = None,
        clock: Callable[[], float] = time.monotonic,
        step_interval_seconds: float = STEP_INTERVAL_SECONDS,
        timeout_seconds: float = NOTIFY_TIMEOUT_SECONDS,
    ) -> None:
        """Create the sink.

        Args:
            pool: The supervisor's pool.
            emit: Sends a payload to a session.
            context: The cap and the repo base URL. Defaults to :func:`card_context`.
            clock: A monotonic clock, for the step throttle.
            step_interval_seconds: The least time between two step events of one job.
            timeout_seconds: The longest time that one event can take. The caller waits for it,
                so a stuck read or send must not stall a job or the adapter's event stream.
        """
        self._pool = pool
        self._emit = emit
        self._context = context
        self._clock = clock
        self._interval = step_interval_seconds
        self._timeout = timeout_seconds
        self._latest: dict[UUID, str] = {}
        self._shown: dict[UUID, str] = {}
        self._last_step_at: dict[UUID, float] = {}
        self._ended: set[UUID] = set()

    async def notify(self, job_id: UUID, event: JobEventKind, step: str | None = None) -> None:
        """Send the job's current card. A failure is logged and dropped.

        Args:
            job_id: The job.
            event: The kind of event. A ``step`` event is throttled and skipped when unchanged.
            step: The latest step, for a ``step`` event.
        """
        if event == "step":
            if step is None or job_id in self._ended:
                return
            self._latest[job_id] = step
            last = self._last_step_at.get(job_id)
            if step == self._shown.get(job_id):
                return
            if last is not None and self._clock() - last < self._interval:
                return
        try:
            async with asyncio.timeout(self._timeout):
                row = await self._pool.fetchrow(JOB_CARD_SQL + " WHERE j.id = $1", job_id)
                if row is None:
                    return
                # The step belongs to the agent run: the later states carry none.
                payload = card_payload(
                    row,
                    event=event,
                    step=self._latest.get(job_id) if row["state"] == JobState.RUNNING else None,
                    context=self._context or card_context(),
                )
                persisted = await self._emit(session_id=str(row["session_id"]), payload=payload)
            if not persisted:
                log.warning(
                    "dev_job_card_not_persisted",
                    job_id=str(job_id),
                    card_event=event,
                    trace_id=None,
                )
            elif payload["step"] is not None:
                # Marked only after the send: a failed send must not hide the step for good.
                self._shown[job_id] = str(payload["step"])
                self._last_step_at[job_id] = self._clock()
        except Exception as exc:  # noqa: BLE001 — a lost card never changes a job
            log.warning(
                "dev_job_card_notify_failed",
                job_id=str(job_id),
                card_event=event,
                error_type=type(exc).__name__,
                trace_id=None,
            )
        finally:
            if event == "end":
                self._ended.add(job_id)
                self._latest.pop(job_id, None)
                self._shown.pop(job_id, None)
                self._last_step_at.pop(job_id, None)


class JobCardStore:
    """Reads the card of a session's newest job through the gateway's SQLAlchemy session."""

    def __init__(self, db: AsyncSession, context: CardContext | None = None) -> None:
        """Create the store.

        Args:
            db: An open session.
            context: The cap and the repo base URL. Defaults to :func:`card_context`.
        """
        self._db = db
        self._context = context

    async def latest(self, session_id: UUID) -> dict[str, object] | None:
        """Return the card of the session's newest job.

        The payload has no step: the step is not stored.

        Args:
            session_id: The session.

        Returns:
            The payload, or ``None`` when the session has no job.
        """
        result = await self._db.execute(
            text(
                JOB_CARD_SQL
                + " WHERE j.session_id = :session_id ORDER BY j.created_at DESC LIMIT 1"
            ),
            {"session_id": session_id},
        )
        row = result.mappings().first()
        if row is None:
            return None
        values: dict[str, object] = dict(row)
        state = JobState(str(values["state"]))
        return card_payload(
            values,
            event="end" if state in END_STATES else "state",
            step=None,
            context=self._context or card_context(),
        )
