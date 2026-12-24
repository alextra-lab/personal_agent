"""The dev-agent job supervisor: a task in the gateway process (ADR-0159 D9.4–D9.7; FRE-1684).

The supervisor runs at most one job at a time. It takes a job with a lease (:mod:`.jobs`), keeps
the lease with a :class:`LeaseKeeper`, and does every external action through a :class:`Fence`.

A job's path:

1. ``running`` → the pipeline's ``prepare`` (the repo and the workspace clone, FRE-1685) →
   fenced ``issue_token`` → fenced ``start_container`` (sets ``started_at``). The token is issued
   after ``prepare``, so the time of ``prepare`` does not use up the token's grace;
2. the adapter runs the task until it ends, the 60-minute limit passes, or the broker stops the
   token (``cap_reached`` / ``cost_unknown``, D5.8). When the broker pauses the token at a cap, the
   run ends (a 403 ends an OpenCode run), and the job waits in ``awaiting_budget`` for the owner
   (A1.4). Extend sends a second prompt in the same session. Stop, 15 minutes with no answer, and a
   token stop end the job ``cap_reached`` (or the token's own state), with the work saved;
3. fenced ``revoke_token`` and ``stop_agent`` (D8.8.1), then the pipeline's handoff. This holds at
   every end state after the agent ran, a token stop (``cap_reached``, ``cost_unknown``) included.
   The handoff saves the agent's work to ``job/<job id>`` (ADR-0159 Amendment 1, A2);
4. a result → ``checking`` → check → ``delivering`` → delivery → the pipeline's ``advance_main``
   (D8.9) → ``succeeded``. Only this path moves ``main``;
5. every end state is one fenced ``cleanup``: revoke the token, remove the job's containers and
   volume and verify, then the end state. The job leaves the one-job slot only after that.

**Recovery** (D9.6) runs on every scan, not only at start. A job whose lease expired is taken under
a new lease. A ``delivering`` job resumes its delivery. Any other job saves its work first, when its
workspace volume still exists (A2.6), then is cleaned up and ends ``failed``/``supervisor_restart``.
**The orphan sweep** removes containers and volumes of jobs at an end state, which undoes a late
keyed action (D9.5).

**Stop rule.** The keeper renews every 30 s. When no renewal succeeds for 60 s, it cancels the
work. While a fenced action runs, the action holds the job row, so no one can take the lease, and
the keeper waits for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Protocol, TypeVar
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.delegation.protocols import (
    DelegationContext,
    DelegationExecutorProtocol,
    DelegationOutcome,
    DelegationPackage,
)
from personal_agent.dev_agent.broker_power import BrokerSwitch
from personal_agent.dev_agent.budget import (
    BUDGET_WAIT_SECONDS,
    Pause,
    close_open_question,
    read_answer,
    record_pause,
    write_system_stop,
)
from personal_agent.dev_agent.job_card import JobEventKind, JobEventSink, NullJobEventSink
from personal_agent.dev_agent.jobs import DevJob, JobState, JobStore, Lease
from personal_agent.dev_agent.launcher import AgentLauncher
from personal_agent.dev_agent.telemetry import PhaseClock, ShellLog, ShellTotals
from personal_agent.dev_agent.volume_watch import WatcherFactory
from personal_agent.dev_broker.tokens import issue_job_token, revoke_job_token
from personal_agent.exceptions import DevJobRefusedError, LeaseLostError
from personal_agent.telemetry.trace import TraceContext

log = structlog.get_logger(__name__)

T = TypeVar("T")

#: The token stop reasons of D5.8 and the end states they lead to.
_STOP_STATES: dict[str, JobState] = {
    "cap_reached": JobState.CAP_REACHED,
    "cost_unknown": JobState.COST_UNKNOWN,
    "owner_stop": JobState.STOPPED_BY_OWNER,  # the Stop button of the job card (FRE-1948)
}

#: Refusals that come after the push: the work is on its job branch, but it is no page (A2.3).
_PAGE_REASONS = frozenset({"page_missing", "page_too_large"})


@dataclass(frozen=True)
class SupervisorPolicy:
    """The supervisor's times, in seconds. The defaults are the ADR's numbers (D9.5, D9.7).

    Attributes:
        lease_seconds: Lease length.
        renew_seconds: Time between renewals.
        stop_after_seconds: All work stops after this long with no successful renewal.
        scan_seconds: Time between recovery scans.
        time_limit_seconds: The job limit from the agent container start.
        token_grace_seconds: The job token outlives the limit by this much, as a backstop.
        action_timeout_seconds: The longest time one fenced action can hold the job row.
        notify_timeout_seconds: The longest time one card event can take. The job waits for it, so
            a stuck sink must not stall the job (D10.6).
        start_cap_usd: The cap of a new job's token, in USD (A1.1).
        budget_step_usd: The size of one budget step, in USD (A1.5).
        budget_wait_seconds: How long a budget question waits for the owner (A1.5).
        budget_poll_seconds: Time between reads of the answer while the job waits.
        pause_grace_seconds: After the keeper sees a paused token, the run has this long to end by
            itself before the supervisor interrupts it (A1.4).
        interrupt_wait_seconds: After an interrupt, the run has this long to end.
        db_read_attempts: How many times a failed read of the answer is tried while the job waits.
        db_retry_seconds: The pause between two attempts.
    """

    lease_seconds: float = 120.0
    renew_seconds: float = 30.0
    stop_after_seconds: float = 60.0
    scan_seconds: float = 30.0
    time_limit_seconds: float = 3600.0
    token_grace_seconds: float = 300.0
    action_timeout_seconds: float = 300.0
    notify_timeout_seconds: float = 10.0
    start_cap_usd: Decimal = Decimal("5")
    budget_step_usd: Decimal = Decimal("5")
    budget_wait_seconds: float = BUDGET_WAIT_SECONDS
    budget_poll_seconds: float = 2.0
    pause_grace_seconds: float = 5.0
    interrupt_wait_seconds: float = 10.0
    db_read_attempts: int = 3
    db_retry_seconds: float = 0.5


class MonotonicClock(Protocol):
    """The supervisor's local time: for its own waits and the stop rule, never for the lease."""

    def monotonic(self) -> float:
        """Return seconds on a clock that never goes back."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds``."""
        ...


class SystemMonotonicClock:
    """The real monotonic clock."""

    def monotonic(self) -> float:
        """Return :func:`time.monotonic`."""
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds`` of real time."""
        await asyncio.sleep(seconds)


class LeaseKeeper:
    """Renews one lease, reads the token stop signal, and enforces the stop rule (D9.5, D5.8)."""

    def __init__(
        self, store: JobStore, lease: Lease, policy: SupervisorPolicy, clock: MonotonicClock
    ) -> None:
        """Create the keeper.

        Args:
            store: The job store.
            lease: The lease to keep.
            policy: The times.
            clock: The local clock.
        """
        self._store = store
        self._lease = lease
        self._policy = policy
        self._clock = clock
        self._last_ok = clock.monotonic()
        self._in_action = 0
        self.lost = False
        self.stop_reason: str | None = None
        self.stopped = asyncio.Event()
        self.paused = asyncio.Event()
        self.renewals = 0

    def renewed(self) -> None:
        """Note a successful renewal (a fence also renews)."""
        self._last_ok = self._clock.monotonic()

    async def stop_for(self, reason: str) -> None:
        """Stop the job for a reason that the supervisor itself found (for example a full volume).

        The job takes the same path as a token stop: the agent run ends, the supervisor stops the
        container, saves the workspace, and ends the job with ``reason``. A reason that is already
        set stays (the first stop wins).

        Args:
            reason: The failure reason that the job records.
        """
        if self.stopped.is_set():
            return
        self.stop_reason = reason
        self.stopped.set()
        log.info("dev_job_stopped_by_supervisor", stop_reason=reason, job_id=str(self._lease.job_id),
                 trace_id=None)  # fmt: skip

    @contextlib.contextmanager
    def action(self) -> Iterator[None]:
        """Mark a fenced action in progress. The keeper does not renew meanwhile."""
        self._in_action += 1
        try:
            yield
        finally:
            self._in_action -= 1
            self.renewed()

    async def run(self, work: asyncio.Task[None]) -> None:
        """Keep the lease until ``work`` ends. Cancel ``work`` when the lease is lost or stale.

        Args:
            work: The job's work task.
        """
        trace = {
            "job_id": str(self._lease.job_id),
            "lease_epoch": self._lease.epoch,
            "trace_id": None,
        }
        # One attempt is short, and a failed attempt is retried soon, so one hung renewal does not
        # use up the whole stop window.
        attempt = self._policy.renew_seconds / 3
        wait = self._policy.renew_seconds
        while not work.done():
            await self._clock.sleep(wait)
            wait = self._policy.renew_seconds
            if work.done():
                return
            if self._in_action:
                # The fenced action holds the row. The lease cannot change hands meanwhile.
                continue
            try:
                async with asyncio.timeout(attempt):
                    signal = await self._store.renew(self._lease, self._policy.lease_seconds)
            except Exception as exc:  # noqa: BLE001 — a failed renewal is retried until the stop rule
                log.warning("dev_job_renew_failed", error_type=type(exc).__name__, **trace)
                wait = attempt
            else:
                if signal is None:
                    self.lost = True
                    log.warning("dev_job_lease_lost", **trace)
                    work.cancel()
                    return
                self.renewals += 1
                self.renewed()
                if signal.status == "stopped" and signal.stop_reason and not self.stopped.is_set():
                    self.stop_reason = signal.stop_reason
                    self.stopped.set()
                    log.info("dev_job_token_stopped", stop_reason=signal.stop_reason, **trace)
                if signal.status == "paused":
                    # The supervisor reads the token again before it acts (A1.4).
                    self.paused.set()
            # A renewal that waited on the row of a fenced action is not a stale lease.
            stale = self._clock.monotonic() - self._last_ok >= self._policy.stop_after_seconds
            if stale and not self._in_action:
                self.lost = True
                log.error(
                    "dev_job_renewal_stale_work_stopped",
                    stop_after_seconds=self._policy.stop_after_seconds,
                    **trace,
                )
                work.cancel()
                return


class Fence:
    """The only way for the supervisor and the pipeline to do an external action (D9.5)."""

    def __init__(
        self,
        store: JobStore,
        lease: Lease,
        policy: SupervisorPolicy,
        keeper: LeaseKeeper | None,
        phases: PhaseClock | None = None,
    ) -> None:
        """Create the fence of one lease.

        Args:
            store: The job store.
            lease: The lease that every action requires.
            policy: The times.
            keeper: The lease keeper, told about each fenced renewal.
            phases: The job run's phase clock. A pipeline step marks its own phase on it
                (FRE-1831). A fence with no clock gets one that has not begun, and it ignores marks.
        """
        self._store = store
        self.lease = lease
        self._policy = policy
        self._keeper = keeper
        self.phases = phases if phases is not None else PhaseClock()

    async def run(
        self,
        action: str,
        operation: Callable[[asyncpg.Connection], Awaitable[T]],
        *,
        mark_started: bool = False,
        timeout: float | None = None,
    ) -> T:
        """Run one action under the lease. See :meth:`JobStore.fenced`.

        Args:
            action: The action name for the log.
            operation: The action. It receives the fenced transaction's connection.
            mark_started: Set ``started_at`` (the container start).
            timeout: The limit of this one action in seconds, or ``None`` for the policy's
                ``action_timeout_seconds``. A step that must run longer than the default asks for
                it here, for example a Rust build (ADR-0159 Amendment 2, B3.2). The row stays
                locked for that time. The keeper does not renew meanwhile, and recovery skips the
                locked row, so the lease cannot change hands.

        Returns:
            What ``operation`` returned.

        Raises:
            ValueError: If ``timeout`` is not positive.
            LeaseLostError: If the lease is not held. The action did not run.
        """
        if timeout is not None and timeout <= 0:
            raise ValueError(f"the limit of a fenced action must be positive, not {timeout}")
        timeout = self._policy.action_timeout_seconds if timeout is None else timeout

        async def bounded(conn: asyncpg.Connection) -> T:
            async with asyncio.timeout(timeout):
                return await operation(conn)

        marker = self._keeper.action() if self._keeper is not None else contextlib.nullcontext()
        with marker:
            return await self._store.fenced(
                self.lease,
                action,
                bounded,
                lease_seconds=self._policy.lease_seconds,
                mark_started=mark_started,
            )


@dataclass(frozen=True)
class PreparedJob:
    """What ``prepare`` gives the agent container.

    Attributes:
        job: The job, with ``repo`` and ``base_commit`` set when the pipeline has a repo.
        workspace: A tar of the clone for the workspace volume, or ``None`` for an empty one.
    """

    job: DevJob
    workspace: bytes | None


class JobResultPipeline(Protocol):
    """The repo steps around the agent (FRE-1685), and the check and delivery (FRE-1686).

    Every external action of a step goes through ``fence.run``. A step that raises
    :class:`DevJobRefusedError` ends the job with that reason.
    """

    async def prepare(self, job: DevJob, fence: Fence) -> PreparedJob:
        """Make the repo and the workspace clone, before the agent container starts (D8.4)."""
        ...

    async def handoff(self, job: DevJob, fence: Fence) -> str | None:
        """Take the agent's commits out of the workspace. Return the result commit, or ``None``."""
        ...

    async def check(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Run the publish check. Return whether it passed."""
        ...

    async def deliver(self, job: DevJob, fence: Fence) -> None:
        """Publish the result. Idempotent (D9.8): a retry after a crash publishes once."""
        ...

    async def advance_main(self, job: DevJob, fence: Fence) -> None:
        """After the publish, fast-forward the repo's ``main`` to the result, if it can (D8.9)."""
        ...


class NoResultPipeline:
    """A pipeline with no repo: an empty workspace and no handoff, so no job has a result."""

    async def prepare(self, job: DevJob, fence: Fence) -> PreparedJob:
        """Return the job unchanged, with an empty workspace."""
        del fence
        return PreparedJob(job=job, workspace=None)

    async def handoff(self, job: DevJob, fence: Fence) -> str | None:
        """Return ``None``: the handoff is not built yet."""
        del job, fence
        return None

    async def check(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Never reached without a handoff."""
        raise NotImplementedError("NoResultPipeline has no result to check")

    async def deliver(self, job: DevJob, fence: Fence) -> None:
        """Never reached without a check."""
        raise NotImplementedError("NoResultPipeline has no result to deliver")

    async def advance_main(self, job: DevJob, fence: Fence) -> None:
        """Never reached without a delivery."""
        del job, fence


class _EndFailedError(Exception):
    """An end state could not be written. It carries the intended end, so a retry keeps it."""

    def __init__(self, state: JobState, reason: str | None, *, revoked: bool) -> None:
        super().__init__(f"could not end the job as {state.value}")
        self.state = state
        self.reason = reason
        self.revoked = revoked


class BudgetAdapter(DelegationExecutorProtocol, Protocol):
    """The adapter of a job that can pause for a budget answer (A1.4).

    It is the delegation executor plus a second prompt in the same session and an interrupt.
    """

    async def resume(self, text: str, timeout: float, trace_ctx: TraceContext) -> DelegationOutcome:
        """Send ``text`` as a new prompt in the job's session and run until it ends."""
        ...

    async def interrupt(self, trace_ctx: TraceContext) -> None:
        """Interrupt the run in the job's session."""
        ...


class BudgetNotifier(Protocol):
    """Told when a budget question starts. The gateway sends the delayed owner push (A5)."""

    def question_asked(
        self, job: DevJob, pause: Pause, is_unanswered: Callable[[], Awaitable[bool]]
    ) -> None:
        """Start the delayed push for ``pause``. It must not block and must not raise.

        Args:
            job: The job.
            pause: The question.
            is_unanswered: Reads whether the question still has no answer row.
        """
        ...


#: Opens the job's adapter for the run and closes it after. Arguments: the job, the server password.
AdapterFactory = Callable[[DevJob, str], AbstractAsyncContextManager[BudgetAdapter]]

#: The prompt that continues a job after the owner raised its budget (A1.6).
CONTINUE_PROMPT = (
    "The owner approved more budget for this job. Continue the task from where you stopped."
)


@dataclass(frozen=True)
class _AgentRun:
    """What the agent phase gives back.

    Attributes:
        outcome: The last run's outcome, or ``None`` when the run was cut.
        budget_stop: The owner or the clock ended a budget question with a stop (A1.8).
    """

    outcome: DelegationOutcome | None
    budget_stop: bool = False


def supervisor_owner_id() -> str:
    """Return an owner id unique to this process start."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


class JobSupervisor:
    """Takes jobs, runs them one at a time, and recovers jobs whose lease expired."""

    def __init__(
        self,
        *,
        store: JobStore,
        launcher: AgentLauncher,
        adapter_factory: AdapterFactory,
        pipeline: JobResultPipeline | None = None,
        policy: SupervisorPolicy | None = None,
        clock: MonotonicClock | None = None,
        owner: str | None = None,
        events: JobEventSink | None = None,
        budget_notifier: BudgetNotifier | None = None,
        shell_log: ShellLog | None = None,
        volume_watch: WatcherFactory | None = None,
        broker: BrokerSwitch | None = None,
    ) -> None:
        """Create the supervisor.

        Args:
            store: The job store.
            launcher: Starts and removes the job's containers.
            adapter_factory: Opens the job's adapter.
            pipeline: The steps after the agent. Defaults to :class:`NoResultPipeline`.
            policy: The times. Defaults to the ADR's numbers.
            clock: The local clock. Defaults to the system's monotonic clock.
            owner: The lease owner id. Defaults to :func:`supervisor_owner_id`.
            events: Receives a card event after each state change and after the end state
                commits (D10.6). Defaults to a sink that does nothing.
            budget_notifier: Told when a budget question starts, for the delayed owner push (A5).
            shell_log: Holds the totals of the agent's shell actions. The supervisor writes them to
                the job row when the job ends (FRE-1831). Without it, the counts stay ``NULL``.
            volume_watch: Builds the size watcher of a job, or ``None`` for a kind without one
                (ADR-0159 Amendment 2, B2.4). Without it, no job has a watcher.
            broker: Starts the broker for a job and stops it when idle (FRE-1984). Without it, the
                broker is not managed here: it runs on its own, as before.
        """
        self._store = store
        self._launcher = launcher
        self._adapter_factory = adapter_factory
        self._pipeline = pipeline or NoResultPipeline()
        self.policy = policy or SupervisorPolicy()
        self._clock = clock or SystemMonotonicClock()
        self.owner = owner or supervisor_owner_id()
        self._events = events or NullJobEventSink()
        self._budget_notifier = budget_notifier
        self._shell_log = shell_log
        self._volume_watch = volume_watch
        self._broker = broker
        self._notifying: set[asyncio.Task[None]] = set()
        self._current: asyncio.Task[None] | None = None
        self._current_job: DevJob | None = None
        self._current_fence: Fence | None = None
        self.keeper: LeaseKeeper | None = None

    @property
    def busy(self) -> bool:
        """Whether this supervisor runs a job now."""
        return self._current is not None and not self._current.done()

    async def run_forever(self) -> None:
        """Scan on every interval until cancelled. Cancellation stops the job without cleanup."""
        log.info("dev_job_supervisor_started", owner=self.owner, trace_id=None)
        try:
            while True:
                try:
                    await self.scan_once()
                except Exception as exc:  # noqa: BLE001 — a failed scan retries at the next interval
                    log.error(
                        "dev_job_scan_failed",
                        owner=self.owner,
                        error_type=type(exc).__name__,
                        error=str(exc),
                        trace_id=None,
                    )
                await self._clock.sleep(self.policy.scan_seconds)
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Stop the current job's work, then revoke its token as a best effort.

        The revoke stops the agent's model calls at once (the job would not resume anyway, D9.6).
        Recovery removes the containers and writes the end state after the lease expires.
        """
        if self._current is None or self._current.done():
            return
        job, fence = self._current_job, self._current_fence
        self._current.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._current
        if job is None or fence is None:
            return

        async def revoke(conn: asyncpg.Connection) -> None:
            await revoke_job_token(conn, job.id)

        try:
            async with asyncio.timeout(10):
                await fence.run("revoke_token", revoke)
        except Exception as exc:  # noqa: BLE001 — best effort; recovery revokes it later
            log.warning(
                "dev_job_stop_revoke_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    async def scan_once(self) -> None:
        """Recover expired jobs, sweep orphans, and take a new job if this supervisor is idle."""
        await self.recover()
        await self.sweep_orphans()
        if self.busy:
            return
        taken = await self._store.claim_new(self.owner, self.policy.lease_seconds)
        if taken is not None:
            job, lease = taken
            self._start(job, lease, self._work)
        elif self._broker is not None:
            await self._broker.stop_if_idle()

    async def recover(self) -> None:
        """Take every job whose lease expired, and resume or clean it up (D9.6)."""
        while (
            taken := await self._store.take_expired(self.owner, self.policy.lease_seconds)
        ) is not None:
            job, lease = taken
            log.warning(
                "dev_job_recovered",
                job_id=str(job.id),
                state=job.state.value,
                lease_epoch=lease.epoch,
                trace_id=job.trace_id.hex,
            )
            if self._current_job is not None and self._current_job.id == job.id:
                # This process's own run lost the lease. Stop it before acting on the job.
                await self.stop()
            if job.state is JobState.DELIVERING:
                self._start(job, lease, self._resume_delivery)
                continue
            fence = Fence(self._store, lease, self.policy, None)
            if job.state is JobState.AWAITING_BUDGET:
                # A1.8: the question ends with a stop row, so a late Extend fails.
                with contextlib.suppress(Exception):
                    await close_open_question(
                        self._store.pool, job.id, now=datetime.now(timezone.utc)
                    )
            await self._save_before_cleanup(job, fence)
            try:
                await self._end(job, fence, JobState.FAILED, "supervisor_restart")
            except Exception as exc:  # noqa: BLE001 — the job stays active; its lease expires; retried
                log.error(
                    "dev_job_recovery_cleanup_failed",
                    job_id=str(job.id),
                    error_type=type(exc).__name__,
                    error=str(exc),
                    trace_id=job.trace_id.hex,
                )

    async def _save_before_cleanup(self, job: DevJob, fence: Fence) -> None:
        """Save the work of a recovered job before its cleanup removes the workspace (A2.6).

        The order of D8.8.1 holds: revoke the token, stop the container, then the handoff. It runs
        only when the job has a repo and a base, and its workspace volume still exists. Whatever
        goes wrong here is logged: the cleanup and the end state must still follow.
        """
        if job.repo is None or job.base_commit is None:
            return

        async def revoke(conn: asyncpg.Connection) -> None:
            await revoke_job_token(conn, job.id)

        async def stop_agent(conn: asyncpg.Connection) -> None:
            del conn
            await self._launcher.stop(job.id)

        try:
            if not await self._launcher.workspace_exists(job.id):
                return
            await fence.run("revoke_token", revoke)
            await fence.run("stop_agent", stop_agent)
            await self._pipeline.handoff(job, fence)
        except Exception as exc:  # noqa: BLE001 — the cleanup and the end state follow
            log.warning(
                "dev_job_recovery_save_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                reason=getattr(exc, "reason", None),
                trace_id=job.trace_id.hex,
            )

    async def sweep_orphans(self) -> None:
        """Remove containers and volumes of jobs that are at an end state or have no row (D9.5)."""
        labelled = await self._launcher.labelled_job_ids()
        for job_id in await self._store.ended_or_missing(labelled):
            try:
                await self._launcher.remove(job_id)
                log.warning("dev_job_orphan_removed", job_id=str(job_id), trace_id=None)
            except Exception as exc:  # noqa: BLE001 — retried on the next sweep
                log.error(
                    "dev_job_orphan_remove_failed",
                    job_id=str(job_id),
                    error_type=type(exc).__name__,
                    trace_id=None,
                )

    def _start(
        self,
        job: DevJob,
        lease: Lease,
        body: Callable[[DevJob, Fence, LeaseKeeper], Awaitable[None]],
    ) -> None:
        keeper = LeaseKeeper(self._store, lease, self.policy, self._clock)
        fence = Fence(self._store, lease, self.policy, keeper, PhaseClock())
        self.keeper = keeper
        self._current_job = job
        self._current_fence = fence

        async def guarded() -> None:
            try:
                await body(job, fence, keeper)
            except LeaseLostError:
                log.warning(
                    "dev_job_work_stopped_lease_lost", job_id=str(job.id), trace_id=job.trace_id.hex
                )
            except DevJobRefusedError as refused:
                # Any pipeline step's refusal keeps its reason (the JobResultPipeline contract).
                log.warning(
                    "dev_job_refused",
                    job_id=str(job.id),
                    reason=refused.reason,
                    trace_id=job.trace_id.hex,
                )
                with contextlib.suppress(Exception):
                    await self._end(job, fence, JobState.FAILED, refused.reason)
            except _EndFailedError as failed:
                # Retry the same end once. A second failure leaves the job to recovery.
                log.error(
                    "dev_job_end_failed",
                    job_id=str(job.id),
                    state=failed.state.value,
                    error_type=type(failed.__cause__).__name__,
                    trace_id=job.trace_id.hex,
                )
                with contextlib.suppress(Exception):
                    await self._end(job, fence, failed.state, failed.reason, revoked=failed.revoked)
            except Exception as exc:  # noqa: BLE001 — end the job; a failed end is recovered later
                log.error(
                    "dev_job_work_failed",
                    job_id=str(job.id),
                    error_type=type(exc).__name__,
                    error=str(exc),
                    trace_id=job.trace_id.hex,
                )
                with contextlib.suppress(Exception):
                    await self._end(
                        job, fence, JobState.FAILED, f"supervisor_error: {type(exc).__name__}"
                    )

        async def with_keeper() -> None:
            work = asyncio.create_task(guarded())
            keeping = asyncio.create_task(keeper.run(work))
            watcher = self._volume_watch(job, self._clock) if self._volume_watch else None
            watching = asyncio.create_task(watcher.run(keeper.stop_for)) if watcher else None
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await work
            finally:
                keeping.cancel()
                if watching is not None:
                    watching.cancel()
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keeping
                if watching is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await watching
                with contextlib.suppress(asyncio.CancelledError):
                    await work

        self._current = asyncio.create_task(with_keeper())

    async def _work(self, job: DevJob, fence: Fence, keeper: LeaseKeeper) -> None:
        policy = self.policy
        password = secrets.token_urlsafe(32)

        async def issue(conn: asyncpg.Connection) -> str:
            expires = await conn.fetchval(
                "SELECT clock_timestamp() + make_interval(secs => $1)",
                policy.time_limit_seconds + policy.token_grace_seconds,
            )
            return await issue_job_token(
                conn,
                job_id=job.id,
                model_key=job.model_id,
                trace_id=job.trace_id,
                session_id=job.session_id,
                expires_at=expires,
                job_cap_usd=policy.start_cap_usd,
            )

        phases = fence.phases
        phases.begin(await self._queued_seconds(job))
        await self._store.transition(fence.lease, JobState.RUNNING)
        await self._notify(job, "state")
        try:
            # FRE-1984: the broker starts before the repo work, so a failed start creates no repo.
            # No token exists yet, so a failed start changes no spend row.
            if self._broker is not None:
                await self._broker.ensure_running()
            prepared = await self._pipeline.prepare(job, fence)
        except DevJobRefusedError as refused:
            log.warning(
                "dev_job_refused",
                job_id=str(job.id),
                reason=refused.reason,
                trace_id=job.trace_id.hex,
            )
            await self._end(job, fence, JobState.FAILED, refused.reason)
            return
        job = prepared.job
        token = await fence.run("issue_token", issue)

        async def start(conn: asyncpg.Connection) -> None:
            del conn
            await self._launcher.start(
                job.id,
                job_token=token,
                server_password=password,
                workspace=prepared.workspace,
                kind=job.kind,
            )

        await fence.run("start_container", start, mark_started=True)
        log.info("dev_job_running", job_id=str(job.id), trace_id=job.trace_id.hex)

        phases.enter("agent_run")
        left = await self._store.seconds_left(job.id, policy.time_limit_seconds)
        agent = await self._run_agent(job, fence, password, max(left, 0.0), keeper)
        outcome = agent.outcome
        phases.enter("stop")
        # Measured before the revoke and the container stop, which take seconds of their own.
        timed_out = await self._store.seconds_left(job.id, policy.time_limit_seconds) <= 0

        async def read_and_revoke(conn: asyncpg.Connection) -> str | None:
            # A stop that came after the last renewal is read here, before the revoke overwrites it.
            # FOR UPDATE: the owner's Stop locks this row too. A stop that commits first is read
            # here, and one that comes later finds `revoked` and changes nothing (FRE-1948).
            row = await conn.fetchrow(
                "SELECT status, stop_reason FROM dev_job_tokens WHERE job_id = $1 FOR UPDATE",
                job.id,
            )
            await revoke_job_token(conn, job.id)
            if row is not None and row["status"] == "stopped":
                return str(row["stop_reason"]) if row["stop_reason"] else None
            return None

        stop_reason = await fence.run("revoke_token", read_and_revoke) or keeper.stop_reason
        if stop_reason is None and agent.budget_stop:
            stop_reason = "cap_reached"  # the owner's Stop, or no answer in 15 minutes (A1.8)

        async def stop_agent(conn: asyncpg.Connection) -> None:
            del conn
            await self._launcher.stop(job.id)

        await fence.run("stop_agent", stop_agent)
        phases.enter("save")
        if stop_reason is not None:
            # A stop keeps the agent's work too (A2.1). The end state stays the stop's state,
            # whatever the handoff does, and no check runs: only a passing job moves main.
            await self._save_after_stop(job, fence)
            state = _STOP_STATES.get(stop_reason, JobState.FAILED)
            await self._end(job, fence, state, stop_reason, revoked=True)
            return
        try:
            result = await self._pipeline.handoff(job, fence)
        except DevJobRefusedError as refused:
            log.warning(
                "dev_job_result_refused",
                job_id=str(job.id),
                reason=refused.reason,
                trace_id=job.trace_id.hex,
            )
            reason = refused.reason
            if reason in _PAGE_REASONS and not timed_out and not (outcome and outcome.success):
                # The work is saved, and the agent did not finish: say that, not the page rule.
                missing = outcome.what_was_missing if outcome is not None else "no_outcome"
                reason = f"agent: {missing}"
            state = JobState.TIMED_OUT if timed_out else JobState.FAILED
            await self._end(job, fence, state, reason, revoked=True)
            return
        if result is None:
            if timed_out:
                await self._end(job, fence, JobState.TIMED_OUT, "time_limit", revoked=True)
            elif outcome is not None and outcome.success:
                await self._end(job, fence, JobState.FAILED, "no_result", revoked=True)
            else:
                missing = outcome.what_was_missing if outcome is not None else "no_outcome"
                await self._end(job, fence, JobState.FAILED, f"agent: {missing}", revoked=True)
            return
        job = replace(job, result_commit=result)
        phases.enter("check")
        await self._store.transition(fence.lease, JobState.CHECKING)
        await self._notify(job, "state")
        if not await self._pipeline.check(job, result, fence):
            await self._end(job, fence, JobState.FAILED_CHECK, "check_failed", revoked=True)
            return
        phases.enter("delivery")
        await self._store.transition(fence.lease, JobState.DELIVERING)
        await self._notify(job, "state")
        await self._deliver(job, fence)

    async def _save_after_stop(self, job: DevJob, fence: Fence) -> None:
        """Run the handoff after a token stop. A refusal or a failure never changes the end state."""
        try:
            await self._pipeline.handoff(job, fence)
        except LeaseLostError:
            raise
        except Exception as exc:  # noqa: BLE001 — the job still ends in the state of its stop
            log.warning(
                "dev_job_stop_save_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                reason=getattr(exc, "reason", None),
                trace_id=job.trace_id.hex,
            )

    async def _resume_delivery(self, job: DevJob, fence: Fence, keeper: LeaseKeeper) -> None:
        del keeper
        await self._notify(job, "state")
        await self._deliver(job, fence)

    async def _deliver(self, job: DevJob, fence: Fence) -> None:
        """Deliver, with one retry: delivery is idempotent (D9.8), so a retry publishes once."""
        for attempt in (1, 2):
            try:
                await self._pipeline.deliver(job, fence)
                break
            except LeaseLostError:
                raise
            except DevJobRefusedError as refused:
                log.warning(
                    "dev_job_delivery_refused",
                    job_id=str(job.id),
                    reason=refused.reason,
                    trace_id=job.trace_id.hex,
                )
                await self._end(job, fence, JobState.FAILED, refused.reason, revoked=True)
                return
            except Exception as exc:  # noqa: BLE001 — retried once; then the job ends failed
                log.error(
                    "dev_job_delivery_failed",
                    job_id=str(job.id),
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    trace_id=job.trace_id.hex,
                )
                if attempt == 2:
                    await self._end(
                        job,
                        fence,
                        JobState.FAILED,
                        f"delivery_failed: {type(exc).__name__}",
                        revoked=True,
                    )
                    return
        await self._advance_main(job, fence)
        await self._end(job, fence, JobState.SUCCEEDED, None, revoked=True)

    async def _advance_main(self, job: DevJob, fence: Fence) -> None:
        """Try ``advance_main`` twice. The page is published, so a failure never fails the job.

        After two failures ``main_moved`` stays ``NULL``: the outcome is unknown (D8.9).
        """
        for attempt in (1, 2):
            try:
                await self._pipeline.advance_main(job, fence)
                return
            except LeaseLostError:
                raise
            except Exception as exc:  # noqa: BLE001 — the page is published; main is secondary
                log.warning(
                    "dev_job_advance_main_failed",
                    job_id=str(job.id),
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    trace_id=job.trace_id.hex,
                )
        log.error("dev_job_main_moved_unknown", job_id=str(job.id), trace_id=job.trace_id.hex)

    async def _run_agent(
        self, job: DevJob, fence: Fence, password: str, timeout: float, keeper: LeaseKeeper
    ) -> _AgentRun:
        """Run the agent, and handle each budget pause in the same adapter and session (A1.4-A1.6).

        One adapter context holds the whole phase, so a second prompt after an Extend reaches the
        session that holds the history.

        Args:
            job: The job.
            fence: The fence of the lease.
            password: The OpenCode server password.
            timeout: The time left of the job limit for the first run.
            keeper: The lease keeper.

        Returns:
            The last outcome, and whether a budget question ended with a stop.
        """
        package = DelegationPackage(
            task_id=str(job.id),
            target_agent="opencode",
            task_description=job.task_text,
            context=DelegationContext(service_path="/workspace"),
            created_at=datetime.now(timezone.utc),
        )
        trace_ctx = TraceContext(trace_id=job.trace_id.hex)
        async with self._adapter_factory(job, password) as adapter:
            outcome = await self._drive(
                adapter.delegate(package, timeout, trace_ctx), adapter, job, keeper, trace_ctx
            )
            while True:
                pause = await self._enter_pause(job, fence)
                if pause is None:
                    return _AgentRun(outcome)
                fence.phases.enter("budget_pause")
                answer = await self._wait_for_answer(job, pause, keeper)
                if answer != "extend":
                    return _AgentRun(outcome, budget_stop=answer == "stop")
                fence.phases.enter("agent_run")
                await self._store.transition(fence.lease, JobState.RUNNING)
                await self._notify(job, "state")
                keeper.paused.clear()
                left = await self._store.seconds_left(job.id, self.policy.time_limit_seconds)
                if left <= 0:
                    return _AgentRun(outcome)
                outcome = await self._drive(
                    adapter.resume(CONTINUE_PROMPT, left, trace_ctx),
                    adapter,
                    job,
                    keeper,
                    trace_ctx,
                )

    async def _drive(
        self,
        started: Awaitable[DelegationOutcome],
        adapter: BudgetAdapter,
        job: DevJob,
        keeper: LeaseKeeper,
        trace_ctx: TraceContext,
    ) -> DelegationOutcome | None:
        """Run one prompt until its run ends, the token stops, or a pause cuts it (A1.4).

        When the keeper sees a paused token, the run gets a short time to end by itself (a 403
        ends an OpenCode run). If it does not, the supervisor interrupts it.
        """
        run = asyncio.ensure_future(started)
        stopped = asyncio.create_task(keeper.stopped.wait())
        paused = asyncio.create_task(keeper.paused.wait())
        try:
            while True:
                await asyncio.wait({run, stopped, paused}, return_when=asyncio.FIRST_COMPLETED)
                if run.done() or stopped.done():
                    break
                state = await self._store.token_state(job.id)
                if state is None or state.status != "paused":
                    # The signal was old: an Extend came first. Look again at the next renewal.
                    keeper.paused.clear()
                    paused = asyncio.create_task(keeper.paused.wait())
                    continue
                await self._wait_for_run(run, self.policy.pause_grace_seconds)
                if not run.done():
                    log.info(
                        "dev_job_interrupt_for_pause", job_id=str(job.id), trace_id=job.trace_id.hex
                    )
                    await adapter.interrupt(trace_ctx)
                    await self._wait_for_run(run, self.policy.interrupt_wait_seconds)
                break
        finally:
            for task in (run, stopped, paused):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        return run.result() if run.done() and not run.cancelled() else None

    async def _wait_for_run(self, run: asyncio.Future[DelegationOutcome], seconds: float) -> None:
        """Wait until ``run`` is done or ``seconds`` of the local clock pass."""
        timer = asyncio.create_task(self._clock.sleep(seconds))
        try:
            waiting: set[asyncio.Future[DelegationOutcome] | asyncio.Task[None]] = {run, timer}
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer

    async def _enter_pause(self, job: DevJob, fence: Fence) -> Pause | None:
        """If the token is paused, write the pause row and move the job to ``awaiting_budget``.

        The token is read again from the database here: the keeper's signal may be old (A1.4).

        Returns:
            The question, or ``None`` when the token is not paused.
        """
        state = await self._store.token_state(job.id)
        if state is None or state.status != "paused":
            return None
        step_usd = self.policy.budget_step_usd

        async def enter(conn: asyncpg.Connection) -> Pause:
            pause = await record_pause(
                conn, job.id, step_usd=step_usd, now=datetime.now(timezone.utc)
            )
            await conn.execute(
                "UPDATE dev_jobs SET state = 'awaiting_budget' WHERE id = $1", job.id
            )
            return pause

        try:
            pause = await fence.run("pause_budget", enter)
        except LookupError:
            return None  # a stop came between the read and the lock; the end path reads it
        await self._notify(job, "state")
        if self._budget_notifier is not None:
            pool = self._store.pool

            async def is_unanswered() -> bool:
                return await read_answer(pool, job.id, pause.step) is None

            with contextlib.suppress(Exception):
                self._budget_notifier.question_asked(job, pause, is_unanswered)
        return pause

    async def _wait_for_answer(self, job: DevJob, pause: Pause, keeper: LeaseKeeper) -> str:
        """Wait for the owner's answer, a token stop or the end of the window (A1.5, A1.8).

        A failed database read is retried. If it keeps failing, the job takes the stop path with
        its save step: the owner cannot answer a job that cannot read its answer.

        Returns:
            ``extend``, ``stop`` (the owner's Stop, no answer in time, or a read that failed), or
            ``token_stopped`` (the broker stopped the token, and the end path reads its reason).
        """
        try:
            return await self._poll_for_answer(job, pause, keeper)
        except LeaseLostError:
            raise
        except Exception as exc:  # noqa: BLE001 — the job stops with its work saved, never lost
            log.error(
                "dev_job_budget_wait_failed_stopping",
                job_id=str(job.id),
                step=pause.step,
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )
            with contextlib.suppress(Exception):
                await write_system_stop(
                    self._store.pool, job.id, pause.step, now=datetime.now(timezone.utc)
                )
            return "stop"

    async def _retried(self, read: Callable[[], Awaitable[T]]) -> T:
        """Run a database read, with a few attempts and a short pause between them."""
        attempts = self.policy.db_read_attempts
        for attempt in range(1, attempts + 1):
            try:
                return await read()
            except LeaseLostError:
                raise
            except Exception as exc:  # noqa: BLE001 — retried; the last failure is raised
                if attempt == attempts:
                    raise
                log.warning(
                    "dev_job_budget_read_retry",
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    trace_id=None,
                )
                await asyncio.sleep(self.policy.db_retry_seconds)
        raise AssertionError("unreachable")

    async def _poll_for_answer(self, job: DevJob, pause: Pause, keeper: LeaseKeeper) -> str:
        pool = self._store.pool
        deadline = self._clock.monotonic() + self.policy.budget_wait_seconds
        while True:
            answer = await self._retried(lambda: read_answer(pool, job.id, pause.step))
            if answer is not None:
                return answer.decision
            state = await self._retried(lambda: self._store.token_state(job.id))
            if keeper.stopped.is_set() or (
                state is not None and state.status in ("stopped", "revoked")
            ):
                await self._retried(
                    lambda: write_system_stop(
                        pool, job.id, pause.step, now=datetime.now(timezone.utc)
                    )
                )
                return "token_stopped"
            if self._clock.monotonic() >= deadline:
                final = await self._retried(
                    lambda: write_system_stop(
                        pool, job.id, pause.step, now=datetime.now(timezone.utc)
                    )
                )
                # An Extend that won the race stands.
                return final.decision
            await self._clock.sleep(self.policy.budget_poll_seconds)

    async def _end(
        self,
        job: DevJob,
        fence: Fence,
        state: JobState,
        reason: str | None,
        *,
        revoked: bool = False,
    ) -> None:
        """Revoke the token, then remove and write the end state. The slot frees only after both.

        The revoke is its own fence, so it commits even when the removal then fails.

        Args:
            job: The job.
            fence: The fence of the current lease.
            state: The end state.
            reason: The failure reason, or ``None``.
            revoked: The token was revoked under this lease already, so skip the revoke.

        Raises:
            LeaseLostError: If the lease is not held.
            _EndFailedError: If the revoke or the cleanup failed. It carries the intended end.
        """

        async def revoke(conn: asyncpg.Connection) -> None:
            await revoke_job_token(conn, job.id)

        async def cleanup(conn: asyncpg.Connection) -> None:
            await self._launcher.remove(job.id)
            # A job that ends with a question open leaves a stop row, not a hole (A1.8).
            await close_open_question(conn, job.id, now=datetime.now(timezone.utc))
            await self._store_telemetry(conn, job, fence)
            await JobStore.finish(conn, fence.lease, state, reason)

        fence.phases.enter("cleanup")
        try:
            if not revoked:
                await fence.run("revoke_token", revoke)
            await fence.run("cleanup", cleanup)
        except LeaseLostError:
            raise
        except Exception as exc:
            raise _EndFailedError(state, reason, revoked=revoked) from exc
        log.info(
            "dev_job_ended",
            job_id=str(job.id),
            state=state.value,
            failure_reason=reason,
            trace_id=job.trace_id.hex,
        )
        self._emit_phase_event(job, fence, state)
        await self._notify(job, "end")

    async def _queued_seconds(self, job: DevJob) -> float:
        """Return how long the job waited before this start, or 0.0 when the read fails (FRE-1831).

        Telemetry never fails a job: this read comes before the first state change of the run.
        The warning holds the class of the error, not its text.
        """
        try:
            return await self._store.seconds_since_created(job.id)
        except Exception as exc:  # noqa: BLE001 — telemetry only; the run goes on
            log.warning(
                "dev_job_queued_time_unavailable",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )
            return 0.0

    def _shell_counts(self, job: DevJob) -> ShellTotals | None:
        """Return the agent's shell totals: actions, test runs, failed and unknown test runs.

        ``None`` when this supervisor keeps no shell log. A job whose agent ran no shell action
        has zeros.
        """
        if self._shell_log is None:
            return None
        return self._shell_log.totals(job.id) or ShellTotals(0, 0, 0)

    async def _store_telemetry(self, conn: asyncpg.Connection, job: DevJob, fence: Fence) -> None:
        """Write the phase times and the test totals in the cleanup fence (FRE-1831).

        Telemetry never fails an end state: the write has its own savepoint, and a failure is
        logged and dropped. A run that did not begin in this process (a recovered job) writes
        nothing.
        """
        phases = fence.phases.finish()
        if phases is None:
            return
        totals = self._shell_counts(job)
        try:
            async with conn.transaction():
                await JobStore.record_telemetry(
                    conn,
                    job.id,
                    phases,
                    None if totals is None else totals.test_runs,
                    None if totals is None else totals.test_failures,
                    None if totals is None else totals.test_unknown,
                )
        except Exception as exc:  # noqa: BLE001 — telemetry only; the end state commits
            log.warning(
                "dev_job_telemetry_not_stored",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    def _emit_phase_event(self, job: DevJob, fence: Fence, state: JobState) -> None:
        """Emit the job's phase times and agent totals as one event, then drop the shell totals."""
        phases = fence.phases.finish()
        if phases is not None:
            totals = self._shell_counts(job)
            log.info(
                "dev_job_phase_times",
                job_id=str(job.id),
                trace_id=job.trace_id.hex,
                end_state=state.value,
                phase_times=phases,
                wall_seconds=round(phases["queued"] + fence.phases.wall_seconds(), 3),
                agent_shell_actions=None if totals is None else totals.actions,
                agent_test_runs=None if totals is None else totals.test_runs,
                agent_test_failures=None if totals is None else totals.test_failures,
                agent_test_unknown=None if totals is None else totals.test_unknown,
            )
        if self._shell_log is not None:
            self._shell_log.forget(job.id)

    async def _notify(self, job: DevJob, event: JobEventKind) -> None:
        """Send the job's card. The job never depends on it: a failure is logged and dropped.

        The send runs as its own task behind a shield. After the end state commits, the lease
        keeper finds the job ended and cancels the work task, and that cancel must not drop the
        end card.
        """

        async def send() -> None:
            try:
                async with asyncio.timeout(self.policy.notify_timeout_seconds):
                    await self._events.notify(job.id, event)
            except Exception as exc:  # noqa: BLE001 — the card is best effort
                log.warning(
                    "dev_job_event_failed",
                    job_id=str(job.id),
                    card_event=event,
                    error_type=type(exc).__name__,
                    trace_id=job.trace_id.hex,
                )

        task = asyncio.create_task(send())
        self._notifying.add(task)
        task.add_done_callback(self._notifying.discard)
        await asyncio.shield(task)
