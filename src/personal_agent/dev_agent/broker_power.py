"""The job broker runs only while a coding job needs it (ADR-0159, status update of 2026-12-24; FRE-1984).

The broker holds about 440 MB. The owner runs a few jobs a month. So the gateway starts the broker
before a job's first model call, and stops it after an idle time. The gateway has the Docker socket
already. It runs ``docker start`` and ``docker stop`` on the broker container **by name**. It never
creates, builds or reconfigures it: ``docker-compose.cloud.yml`` stays the only definition.

**Start** (:meth:`BrokerPower.ensure_running`): the supervisor calls it after the job is ``running``
and before the repo work. It starts the container if it is down, then polls the control listener's
``/healthz`` until it answers or the limit passes. A failure ends the job with the reason
:data:`BROKER_NOT_STARTED`. No token exists yet, so no spend row changes. A failed start stops the
container, so the restart policy does not loop a broker that cannot start.

**Stop** (:meth:`BrokerPower.stop_if_idle`): the supervisor calls it on every scan while it runs no
job. The broker stops only when the **database** says: no job in an active state (``queued``,
``running``, ``awaiting_budget``, ``checking``, ``delivering``), no call in state ``reserved``, and the
idle time over. The idle time counts from the newest of the last job end, the last call and the
container's own start. So a broker that a deploy, ``make up`` or a hand start brought up is stopped
after the idle time too, and a gateway restart loses nothing.

**The race.** A job can start while a stop runs. One Postgres advisory lock covers both. The stop
takes it without waiting, reads the database again inside the lock, and holds it during
``docker stop``. The start waits for it. A job that starts during a stop waits for the stop to end,
then starts the broker again. The lock is a transaction lock on its own connection, so a crashed
gateway releases it. It also covers an old and a new gateway that run side by side during a deploy.

**What it does not do.** It does not read ``.env``. It does not touch the images. A container whose
image is older than its tag starts with the old image: the start logs ``dev_broker_image_newer``. A
missing container is a failed start: compose creates it (``make up SERVICE=seshat-dev-broker``).
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlparse

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.dev_agent.jobs import ACTIVE_STATES
from personal_agent.dev_agent.launcher import CommandResult, CommandRunner, run_command
from personal_agent.exceptions import DevJobRefusedError
from personal_agent.security import DomainGuard, GuardMode, create_guarded_http_client

log = structlog.get_logger(__name__)

#: The failure reason of a job whose broker did not start. The job card shows a text for it.
BROKER_NOT_STARTED = "broker_not_started"
#: ``docker stop`` waits this long for calls in flight. It matches ``stop_grace_period: 3m``
#: of the compose service. A stop that passes the idle check has no call in flight.
STOP_GRACE_SECONDS = 180
#: The grace of the stop that ends a failed start. Nothing runs in a broker that never got healthy.
_FAILED_START_GRACE_SECONDS = 10
#: The CLI call of a long stop ends within this time.
_STOP_CALL_SECONDS = STOP_GRACE_SECONDS + 30.0
_POLL_SECONDS = 1.0
#: Postgres advisory lock key of the broker switch (the ticket number and a counter).
_LOCK_KEY = 1984_000_001

_INSPECT_FORMAT = (
    "{{.State.Running}}|{{.State.StartedAt}}|{{.Image}}|{{.Config.Image}}|{{.RestartCount}}"
    '|{{index .Config.Labels "com.docker.compose.service"}}'
)
#: The compose service of the broker. The switch starts and stops a container that carries this
#: label and no other, whatever name the setting holds: the name is an owner-editable setting, and
#: the gateway must never stop itself or the database because of a wrong value.
BROKER_SERVICE = "seshat-dev-broker"


@dataclass(frozen=True)
class ContainerState:
    """What ``docker inspect`` says about the broker container.

    Attributes:
        running: Whether the container runs.
        started_at: When the container last started, or ``None`` if it never did.
        image_id: The id of the image that the container was created from.
        image_ref: The image name in the container's config.
        restart_count: How often Docker restarted the container by its restart policy.
    """

    running: bool
    started_at: datetime | None
    image_id: str
    image_ref: str
    restart_count: int


@dataclass(frozen=True)
class BrokerActivity:
    """What the database says about the need for the broker.

    Attributes:
        active_jobs: Jobs in an active state, a job that waits for a budget answer included.
        calls_in_flight: Broker calls in state ``reserved``.
        last_activity_at: The newest job end or call time, or ``None`` if there was none.
    """

    active_jobs: int
    calls_in_flight: int
    last_activity_at: datetime | None


class BrokerPowerStore(Protocol):
    """The database side of the switch."""

    async def activity(self) -> BrokerActivity:
        """Read the need for the broker."""
        ...

    def exclusive(self, wait_seconds: float) -> AbstractAsyncContextManager[bool]:
        """Hold the switch lock. Yields whether the lock is held.

        Args:
            wait_seconds: How long to wait for the lock. ``0`` or less tries once.
        """
        ...


class PgBrokerPowerStore:
    """The switch's reads and its lock, on the gateway's own pool."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        """Create the store.

        Args:
            pool: The gateway's database pool.
        """
        self._pool = pool

    async def activity(self) -> BrokerActivity:
        """Read the active jobs, the calls in flight and the newest activity.

        Returns:
            The activity. ``GREATEST`` ignores a ``NULL`` column.
        """
        row = await self._pool.fetchrow(
            """
            SELECT (SELECT count(*) FROM dev_jobs WHERE state = ANY($1::text[])) AS active_jobs,
                   (SELECT count(*) FROM dev_job_calls WHERE status = 'reserved') AS in_flight,
                   GREATEST(
                       (SELECT max(ended_at) FROM dev_jobs),
                       (SELECT max(created_at) FROM dev_job_calls),
                       (SELECT max(settled_at) FROM dev_job_calls)
                   ) AS last_activity_at
            """,
            sorted(state.value for state in ACTIVE_STATES),
        )
        assert row is not None
        return BrokerActivity(
            active_jobs=int(row["active_jobs"]),
            calls_in_flight=int(row["in_flight"]),
            last_activity_at=row["last_activity_at"],
        )

    @asynccontextmanager
    async def exclusive(self, wait_seconds: float) -> AsyncIterator[bool]:
        """Hold the advisory lock in a transaction that is never committed.

        Args:
            wait_seconds: How long to wait. ``0`` or less tries once.

        Yields:
            Whether the lock is held.
        """
        async with self._pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                if wait_seconds <= 0:
                    held = bool(
                        await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", _LOCK_KEY)
                    )
                else:
                    try:
                        await conn.execute(
                            "SELECT pg_advisory_xact_lock($1)", _LOCK_KEY, timeout=wait_seconds
                        )
                        held = True
                    except TimeoutError:
                        held = False
                yield held
            finally:
                await tx.rollback()


def healthz_probe(control_url: str) -> Callable[[], Awaitable[bool]]:
    """Return a probe of the broker's control listener (ADR-0132 D2).

    The client's egress guard allows the broker's control host only. The route needs no secret.

    Args:
        control_url: The control API origin, for example ``http://dev-broker:8701``.

    Returns:
        A function that returns ``True`` when ``/healthz`` answers ``ok``, and ``False`` on any
        error.
    """
    host = urlparse(control_url).hostname or ""

    async def probe() -> bool:
        guard = DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset({host}))
        try:
            async with create_guarded_http_client(
                guard=guard, timeout=3.0, trust_env=False, follow_redirects=False
            ) as client:
                answer = await client.get(f"{control_url.rstrip('/')}/healthz")
            return answer.status_code == 200 and answer.json().get("status") == "ok"
        except Exception:  # noqa: BLE001 — a broker that is not up yet is not an error here
            return False

    return probe


class _StartFailedError(Exception):
    """The broker did not come up. The text is for the gateway log and holds no secret."""


def _parse_started_at(text: str) -> datetime | None:
    """Parse Docker's RFC 3339 time with nanoseconds. A container that never ran gives ``None``."""
    if text.startswith("0001-"):
        return None
    head, _, tail = text.rstrip("Z").partition(".")
    fraction = tail[:6].ljust(6, "0") if tail else "000000"
    return datetime.fromisoformat(f"{head}.{fraction}").replace(tzinfo=timezone.utc)


class BrokerSwitch(Protocol):
    """What the supervisor needs of the broker switch."""

    async def ensure_running(self) -> None:
        """Start the broker and wait for it. Raise :class:`DevJobRefusedError` on failure."""
        ...

    async def stop_if_idle(self) -> bool:
        """Stop the broker when nothing needs it. Return whether it stopped."""
        ...


class BrokerPower:
    """Starts the broker container for a job, and stops it when nothing needs it."""

    def __init__(
        self,
        *,
        container: str,
        store: BrokerPowerStore,
        probe: Callable[[], Awaitable[bool]],
        idle_seconds: float,
        start_timeout_seconds: float,
        on_demand: bool = True,
        runner: CommandRunner = run_command,
        stop_runner: CommandRunner | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Create the switch.

        Args:
            container: The name of the broker container that compose created.
            store: The database reads and the lock.
            probe: Returns whether the broker answers its health route.
            idle_seconds: How long the broker stays up after its last use.
            start_timeout_seconds: The limit for a start, its lock wait and its health wait.
            on_demand: ``False`` keeps the broker on as before: it is never stopped here. A start
                still happens, so a broker that someone stopped does not fail a job.
            runner: Runs the short ``docker`` calls. Tests pass a fake.
            stop_runner: Runs ``docker stop``, which needs a longer limit than the default.
            now: The wall clock.
            monotonic: The clock for the start limit.
            sleep: The pause between two health polls.
        """
        self._container = container
        self._store = store
        self._probe = probe
        self._idle = idle_seconds
        self._start_limit = start_timeout_seconds
        self._on_demand = on_demand
        self._run = runner
        self._run_stop: CommandRunner = stop_runner or functools.partial(
            run_command, timeout_seconds=_STOP_CALL_SECONDS
        )
        self._now = now
        self._monotonic = monotonic
        self._sleep = sleep

    async def ensure_running(self) -> None:
        """Start the broker if it is down and wait until it is healthy.

        Raises:
            DevJobRefusedError: With :data:`BROKER_NOT_STARTED`, when the container is missing, the
                start fails, the broker does not answer within the limit, or the database fails.
        """
        started = self._monotonic()
        try:
            async with self._store.exclusive(self._start_limit) as held:
                if not held:
                    raise _StartFailedError("the lock of the broker switch stayed taken")
                await self._bring_up(started + self._start_limit)
        except _StartFailedError as failed:
            log.error(
                "dev_broker_start_failed",
                container=self._container,
                detail=str(failed)[:300],
                trace_id=None,
            )
            raise DevJobRefusedError(BROKER_NOT_STARTED) from None
        except Exception as exc:  # noqa: BLE001 — any other failure ends the job the same way
            log.error(
                "dev_broker_start_failed",
                container=self._container,
                detail=f"{type(exc).__name__}",
                trace_id=None,
            )
            raise DevJobRefusedError(BROKER_NOT_STARTED) from None

    async def _bring_up(self, deadline: float) -> None:
        state = await self._inspect()
        if state is None:
            raise _StartFailedError(
                f"the container {self._container} does not exist: create it with compose"
            )
        began = self._monotonic()
        try:
            if not state.running:
                await self._warn_if_image_is_newer(state)
                result = await self._run(["docker", "start", self._container])
                if result.returncode != 0:
                    raise _StartFailedError(f"docker start failed: {result.stderr.strip()[:200]}")
            while not await self._probe():
                if self._monotonic() >= deadline:
                    raise _StartFailedError("the broker did not answer its health route in time")
                again = await self._inspect()
                if again is None or not again.running:
                    raise _StartFailedError("the broker container stopped while it started")
                if again.restart_count > state.restart_count:
                    # The restart policy keeps a crashing broker "running" for a moment, again and again.
                    raise _StartFailedError("the broker crashed and Docker restarted it")
                await self._sleep(_POLL_SECONDS)
        except _StartFailedError:
            await self._stop(_FAILED_START_GRACE_SECONDS, self._run)
            raise
        log.info(
            "dev_broker_ready",
            container=self._container,
            was_running=state.running,
            seconds=round(self._monotonic() - began, 1),
            trace_id=None,
        )

    async def stop_if_idle(self) -> bool:
        """Stop the broker when the database shows that nothing needs it.

        Returns:
            ``True`` when this call stopped the broker.
        """
        if not self._on_demand:
            return False
        state = await self._inspect()
        if state is None or not state.running:
            return False
        if not await self._is_idle(state):
            return False
        async with self._store.exclusive(0) as held:
            if not held:
                return False  # a start or a stop runs: look again at the next scan
            state = await self._inspect()
            if state is None or not state.running or not await self._is_idle(state):
                return False
            if not await self._stop(STOP_GRACE_SECONDS, self._run_stop):
                return False
        log.info("dev_broker_stopped_idle", container=self._container, trace_id=None)
        return True

    async def _is_idle(self, state: ContainerState) -> bool:
        activity = await self._store.activity()
        if activity.active_jobs or activity.calls_in_flight:
            return False
        newest = [t for t in (activity.last_activity_at, state.started_at) if t is not None]
        if not newest:
            return True
        return (self._now() - max(newest)).total_seconds() >= self._idle

    async def _inspect(self) -> ContainerState | None:
        result = await self._run(
            ["docker", "inspect", "--format", _INSPECT_FORMAT, self._container]
        )
        if result.returncode != 0:
            if "no such" in result.stderr.lower():
                return None
            raise _StartFailedError(f"docker inspect failed: {result.stderr.strip()[:200]}")
        running, started, image_id, image_ref, restarts, service = result.stdout.strip().split(
            "|", 5
        )
        if service != BROKER_SERVICE:
            raise _StartFailedError(
                f"the container {self._container} is not the compose service {BROKER_SERVICE}"
            )
        return ContainerState(
            running == "true", _parse_started_at(started), image_id, image_ref, int(restarts)
        )

    async def _warn_if_image_is_newer(self, state: ContainerState) -> None:
        result: CommandResult = await self._run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", state.image_ref]
        )
        tag_id = result.stdout.strip()
        if result.returncode == 0 and tag_id and tag_id != state.image_id:
            log.warning(
                "dev_broker_image_newer",
                container=self._container,
                detail="the image tag is newer than the container's image. The container "
                "starts with its old image. Recreate it: make up SERVICE=seshat-dev-broker",
                trace_id=None,
            )

    async def _stop(self, grace_seconds: int, runner: CommandRunner) -> bool:
        result = await runner(["docker", "stop", "-t", str(grace_seconds), self._container])
        if result.returncode != 0 and "no such" not in result.stderr.lower():
            log.error(
                "dev_broker_stop_failed",
                container=self._container,
                returncode=result.returncode,
                detail=result.stderr.strip()[:200],
                trace_id=None,
            )
            return False
        return True
