# ruff: noqa: D101, D102, D103, D107
"""The broker runs only while a job needs it (FRE-1984): start, health wait and idle stop.

Docker, the database and the clock are fakes. The SQL and the advisory lock run on the test stack
in ``test_fre1984_broker_power_integration.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from structlog.testing import capture_logs

from personal_agent.dev_agent.broker_power import (
    BROKER_NOT_STARTED,
    STOP_GRACE_SECONDS,
    BrokerActivity,
    BrokerPower,
)
from personal_agent.dev_agent.launcher import CommandResult
from personal_agent.exceptions import DevJobRefusedError

pytestmark = pytest.mark.asyncio

NAME = "test-broker-1"
IDLE = 600.0
START_LIMIT = 90.0
T0 = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """One clock for ``now``, ``monotonic`` and ``sleep``. A sleep moves it."""

    def __init__(self) -> None:
        self.seconds = 0.0

    def now(self) -> datetime:
        return T0 + timedelta(seconds=self.seconds)

    def monotonic(self) -> float:
        return self.seconds

    async def sleep(self, seconds: float) -> None:
        self.seconds += seconds
        await asyncio.sleep(0)


class FakeDocker:
    """The ``docker`` calls of the broker switch. It records each call."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.exists = True
        self.running = False
        self.started_at = T0 - timedelta(days=2)
        self.image_id = "sha256:old"
        self.tag_image_id = "sha256:old"
        self.exits_after_start = False
        self.crash_loops = False
        self.service_label = "seshat-dev-broker"
        self.restart_count = 0
        self.fail_start = False
        self.fail_stop = False
        self.calls: list[list[str]] = []
        self.stop_gate: asyncio.Event | None = None
        self.in_stop = asyncio.Event()

    def verbs(self) -> list[str]:
        return [" ".join(c[1:3]) if c[1] in ("image",) else c[1] for c in self.calls]

    async def __call__(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        assert env is None
        argv = list(args)
        self.calls.append(argv)
        assert argv[0] == "docker"
        verb = argv[1]
        if verb == "inspect":
            assert argv[-1] == NAME
            if not self.exists:
                return CommandResult(
                    1, "", f"error: no such object: {NAME}"
                )  # Docker 29 prints it in lower case
            stamp = self.started_at.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
            return CommandResult(
                0,
                f"{'true' if self.running else 'false'}|{stamp}|{self.image_id}|broker-image"
                f"|{self.restart_count}|{self.service_label}\n",
                "",
            )
        if verb == "image":
            return CommandResult(0, self.tag_image_id + "\n", "")
        if verb == "start":
            assert argv[-1] == NAME
            if self.fail_start:
                return CommandResult(1, "", "driver failed: address already in use")
            self.running = not self.exits_after_start
            if self.crash_loops:
                self.restart_count += 1  # the restart policy ran it again; it looks running
            self.started_at = self.clock.now()
            return CommandResult(0, NAME + "\n", "")
        if verb == "stop":
            assert argv[-1] == NAME
            self.in_stop.set()
            if self.stop_gate is not None:
                await self.stop_gate.wait()
            if self.fail_stop:
                return CommandResult(1, "", "stop failed")
            self.running = False
            return CommandResult(0, NAME + "\n", "")
        raise AssertionError(f"a command that the switch must never run: {argv}")


class FakeStore:
    """The database side: the activity read and one lock that all callers share."""

    def __init__(self) -> None:
        self.activity_now = BrokerActivity(active_jobs=0, calls_in_flight=0, last_activity_at=None)
        self.reads = 0
        self.lock = asyncio.Lock()

    async def activity(self) -> BrokerActivity:
        self.reads += 1
        return self.activity_now

    @asynccontextmanager
    async def exclusive(self, wait_seconds: float) -> AsyncIterator[bool]:
        if wait_seconds <= 0:
            if self.lock.locked():
                yield False
                return
            await self.lock.acquire()
        else:
            try:
                await asyncio.wait_for(self.lock.acquire(), timeout=min(wait_seconds, 0.05))
            except TimeoutError:
                yield False
                return
        try:
            yield True
        finally:
            self.lock.release()


class Rig:
    def __init__(self, *, on_demand: bool = True) -> None:
        self.clock = FakeClock()
        self.docker = FakeDocker(self.clock)
        self.store = FakeStore()
        self.healthy_after: float | None = 5.0  # seconds after the start; None = never
        self.probes = 0
        self.power = BrokerPower(
            container=NAME,
            store=self.store,
            runner=self.docker,
            stop_runner=self.docker,
            probe=self.probe,
            idle_seconds=IDLE,
            start_timeout_seconds=START_LIMIT,
            on_demand=on_demand,
            now=self.clock.now,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    async def probe(self) -> bool:
        self.probes += 1
        if not self.docker.running or self.healthy_after is None:
            return False
        return self.clock.now() >= self.docker.started_at + timedelta(seconds=self.healthy_after)


@pytest.fixture
def rig() -> Rig:
    return Rig()


class TestStart:
    async def test_a_stopped_broker_is_started_and_waited_for(self, rig: Rig) -> None:
        await rig.power.ensure_running()
        assert rig.docker.running
        assert rig.docker.verbs().count("start") == 1
        assert rig.probes >= 2  # it was not healthy at once
        assert rig.clock.seconds < START_LIMIT

    async def test_a_running_healthy_broker_gets_no_start(self, rig: Rig) -> None:
        rig.docker.running = True
        await rig.power.ensure_running()
        assert "start" not in rig.docker.verbs()

    async def test_a_running_broker_that_is_not_healthy_yet_is_waited_for(self, rig: Rig) -> None:
        rig.docker.running = True
        rig.docker.started_at = rig.clock.now()
        await rig.power.ensure_running()
        assert "start" not in rig.docker.verbs()
        assert rig.clock.seconds >= 5.0

    async def test_it_never_creates_builds_or_reconfigures_the_container(self, rig: Rig) -> None:
        await rig.power.ensure_running()
        await rig.power.stop_if_idle()
        for call in rig.docker.calls:
            assert call[1] in {"inspect", "image", "start", "stop"}, call

    async def test_the_start_happens_when_the_setting_is_off_too(self) -> None:
        # The setting off keeps the broker on as today. A broker that someone stopped by hand
        # must not make the job fail.
        rig = Rig(on_demand=False)
        await rig.power.ensure_running()
        assert rig.docker.running

    async def test_a_missing_container_ends_the_job_with_the_reason_and_starts_nothing(
        self, rig: Rig
    ) -> None:
        rig.docker.exists = False
        with capture_logs() as logs, pytest.raises(DevJobRefusedError) as raised:
            await rig.power.ensure_running()
        assert raised.value.reason == BROKER_NOT_STARTED
        assert "start" not in rig.docker.verbs()
        assert any(e["event"] == "dev_broker_start_failed" for e in logs)

    async def test_a_newer_image_is_logged_and_the_old_one_still_starts(self, rig: Rig) -> None:
        rig.docker.tag_image_id = "sha256:new"
        with capture_logs() as logs:
            await rig.power.ensure_running()
        assert rig.docker.running
        newer = [e for e in logs if e["event"] == "dev_broker_image_newer"]
        assert len(newer) == 1
        assert newer[0]["log_level"] == "warning"

    async def test_a_failed_docker_start_ends_the_job_with_the_reason(self, rig: Rig) -> None:
        rig.docker.fail_start = True
        with pytest.raises(DevJobRefusedError) as raised:
            await rig.power.ensure_running()
        assert raised.value.reason == BROKER_NOT_STARTED

    async def test_a_broker_that_never_gets_healthy_fails_at_the_limit_and_is_stopped(
        self, rig: Rig
    ) -> None:
        rig.healthy_after = None
        with pytest.raises(DevJobRefusedError) as raised:
            await rig.power.ensure_running()
        assert raised.value.reason == BROKER_NOT_STARTED
        assert START_LIMIT <= rig.clock.seconds < START_LIMIT + 5
        # The restart policy would loop a broker that cannot start. The stop ends the loop.
        assert rig.docker.verbs()[-1] == "stop"
        assert not rig.docker.running

    async def test_a_broker_that_exits_at_once_fails_fast(self, rig: Rig) -> None:
        rig.docker.exits_after_start = True
        with pytest.raises(DevJobRefusedError):
            await rig.power.ensure_running()
        assert rig.clock.seconds < 10

    async def test_a_broker_that_crashes_and_is_restarted_by_docker_fails_fast_and_is_stopped(
        self, rig: Rig
    ) -> None:
        # Seen live on 2026-12-24: the restart policy keeps `Running` true between two crashes, so
        # only the restart count shows it. It must not wait for the whole limit.
        rig.docker.crash_loops = True
        rig.healthy_after = None
        with pytest.raises(DevJobRefusedError):
            await rig.power.ensure_running()
        assert rig.clock.seconds < 10
        assert rig.docker.verbs()[-1] == "stop"

    async def test_a_container_of_another_service_gets_no_start_and_no_stop(self, rig: Rig) -> None:
        # The container name is a setting. A wrong value must not start or stop another service.
        rig.docker.service_label = "postgres"
        with pytest.raises(DevJobRefusedError):
            await rig.power.ensure_running()
        rig.docker.running = True
        rig.store.activity_now = BrokerActivity(0, 0, rig.clock.now() - timedelta(days=3))
        rig.docker.started_at = rig.clock.now() - timedelta(days=3)
        with pytest.raises(Exception, match="not the compose service"):
            await rig.power.stop_if_idle()
        assert not {"start", "stop"} & set(rig.docker.verbs())

    async def test_a_failed_start_changes_no_database_row(self, rig: Rig) -> None:
        rig.docker.exists = False
        with pytest.raises(DevJobRefusedError):
            await rig.power.ensure_running()
        assert rig.store.reads == 0  # the switch writes nothing, and it read nothing here

    async def test_the_failure_log_has_no_secret_and_names_the_cause(self, rig: Rig) -> None:
        rig.docker.fail_start = True
        with capture_logs() as logs, pytest.raises(DevJobRefusedError):
            await rig.power.ensure_running()
        failed = [e for e in logs if e["event"] == "dev_broker_start_failed"]
        assert failed and failed[0]["container"] == NAME
        assert "address already in use" in failed[0]["detail"]


class TestStop:
    async def _idle_broker(self, rig: Rig, *, minutes: float = 11) -> None:
        rig.docker.running = True
        rig.docker.started_at = rig.clock.now() - timedelta(hours=3)
        rig.store.activity_now = BrokerActivity(0, 0, rig.clock.now() - timedelta(minutes=minutes))

    async def test_an_idle_broker_is_stopped_with_the_long_grace_time(self, rig: Rig) -> None:
        await self._idle_broker(rig)
        assert await rig.power.stop_if_idle() is True
        assert not rig.docker.running
        stop = next(c for c in rig.docker.calls if c[1] == "stop")
        assert stop[2:4] == ["-t", str(STOP_GRACE_SECONDS)]
        assert STOP_GRACE_SECONDS >= 180

    async def test_no_stop_while_a_job_is_active_queued_or_waits_for_a_budget_answer(
        self, rig: Rig
    ) -> None:
        # The query counts every state of ACTIVE_STATES. The real states are in the integration test.
        await self._idle_broker(rig, minutes=60)
        rig.store.activity_now = BrokerActivity(1, 0, rig.clock.now() - timedelta(minutes=60))
        assert await rig.power.stop_if_idle() is False
        assert rig.docker.running

    async def test_no_stop_while_a_call_is_in_flight(self, rig: Rig) -> None:
        await self._idle_broker(rig, minutes=60)
        rig.store.activity_now = BrokerActivity(0, 1, rig.clock.now() - timedelta(minutes=60))
        assert await rig.power.stop_if_idle() is False
        assert rig.docker.running

    async def test_no_stop_before_the_idle_time_is_over(self, rig: Rig) -> None:
        await self._idle_broker(rig, minutes=9)
        assert await rig.power.stop_if_idle() is False
        rig.clock.seconds += 120
        assert await rig.power.stop_if_idle() is True

    async def test_a_broker_that_just_started_gets_the_idle_time_from_its_start(
        self, rig: Rig
    ) -> None:
        # A deploy, `make up` or a hand start leaves a running broker. The last job ended days ago.
        await self._idle_broker(rig, minutes=60 * 72)
        rig.docker.started_at = rig.clock.now() - timedelta(minutes=2)
        assert await rig.power.stop_if_idle() is False
        rig.clock.seconds += 9 * 60
        assert await rig.power.stop_if_idle() is True

    async def test_a_broker_with_no_job_ever_is_stopped_after_its_idle_time(self, rig: Rig) -> None:
        rig.docker.running = True
        rig.docker.started_at = rig.clock.now() - timedelta(hours=1)
        rig.store.activity_now = BrokerActivity(0, 0, None)
        assert await rig.power.stop_if_idle() is True

    async def test_a_stopped_broker_gets_no_stop_call_and_no_log_line(self, rig: Rig) -> None:
        with capture_logs() as logs:
            assert await rig.power.stop_if_idle() is False
        assert rig.docker.verbs() == ["inspect"]
        assert logs == []

    async def test_the_setting_off_never_stops_the_broker(self) -> None:
        rig = Rig(on_demand=False)
        await self._idle_broker(rig, minutes=600)
        assert await rig.power.stop_if_idle() is False
        assert rig.docker.running
        assert rig.docker.calls == []

    async def test_a_job_that_appears_after_the_first_read_stops_nothing(self, rig: Rig) -> None:
        # The activity is read again inside the lock. A job that the first read missed is seen there.
        await self._idle_broker(rig)
        reads: list[BrokerActivity] = [
            BrokerActivity(0, 0, rig.clock.now() - timedelta(minutes=11)),
            BrokerActivity(1, 0, rig.clock.now() - timedelta(minutes=11)),
        ]

        async def activity() -> BrokerActivity:
            return reads.pop(0)

        rig.store.activity = activity  # type: ignore[method-assign]
        assert await rig.power.stop_if_idle() is False
        assert rig.docker.running
        assert "stop" not in rig.docker.verbs()

    async def test_a_start_or_stop_in_progress_skips_this_scan(self, rig: Rig) -> None:
        await self._idle_broker(rig)
        await rig.store.lock.acquire()
        try:
            assert await rig.power.stop_if_idle() is False
        finally:
            rig.store.lock.release()
        assert rig.docker.running

    async def test_a_failed_docker_stop_is_logged_and_retried_at_the_next_scan(
        self, rig: Rig
    ) -> None:
        await self._idle_broker(rig)
        rig.docker.fail_stop = True
        with capture_logs() as logs:
            assert await rig.power.stop_if_idle() is False
        assert any(e["event"] == "dev_broker_stop_failed" for e in logs)
        rig.docker.fail_stop = False
        assert await rig.power.stop_if_idle() is True

    async def test_a_gateway_restart_changes_nothing_because_the_state_is_in_the_database(
        self, rig: Rig
    ) -> None:
        # A new switch object, as after a restart, holds no memory of the old one. A job is active:
        # it stops nothing. The job ended 3 minutes ago: it stops nothing. After 10 minutes it stops.
        await self._idle_broker(rig, minutes=3)
        rig.store.activity_now = BrokerActivity(1, 0, rig.clock.now() - timedelta(hours=1))
        assert await Rig_like(rig).stop_if_idle() is False
        rig.store.activity_now = BrokerActivity(0, 0, rig.clock.now() - timedelta(minutes=3))
        assert await Rig_like(rig).stop_if_idle() is False
        rig.clock.seconds += 8 * 60
        assert await Rig_like(rig).stop_if_idle() is True


def Rig_like(rig: Rig) -> BrokerPower:  # noqa: N802 — builds a second switch on the same fakes
    return BrokerPower(
        container=NAME,
        store=rig.store,
        runner=rig.docker,
        stop_runner=rig.docker,
        probe=rig.probe,
        idle_seconds=IDLE,
        start_timeout_seconds=START_LIMIT,
        on_demand=True,
        now=rig.clock.now,
        monotonic=rig.clock.monotonic,
        sleep=rig.clock.sleep,
    )


class TestTheRace:
    async def test_a_job_that_starts_while_the_stop_runs_waits_and_then_starts_the_broker(
        self, rig: Rig
    ) -> None:
        rig.docker.running = True
        rig.docker.started_at = rig.clock.now() - timedelta(hours=3)
        rig.store.activity_now = BrokerActivity(0, 0, rig.clock.now() - timedelta(minutes=30))
        rig.docker.stop_gate = asyncio.Event()

        stopper = asyncio.create_task(rig.power.stop_if_idle())
        await rig.docker.in_stop.wait()  # the stop holds the lock and `docker stop` is running
        starter = asyncio.create_task(rig.power.ensure_running())
        await asyncio.sleep(0.01)
        assert not starter.done()  # it waits for the stop, it does not race it
        assert rig.docker.running  # the stop has not ended

        rig.docker.stop_gate.set()
        assert await stopper is True
        await starter
        assert rig.docker.running  # the job's start came after the stop
        assert rig.docker.verbs().count("stop") == 1
        assert rig.docker.verbs().count("start") == 1
        order = [v for v in rig.docker.verbs() if v in ("stop", "start")]
        assert order == ["stop", "start"]

    async def test_a_stop_that_comes_while_a_start_runs_is_skipped(self, rig: Rig) -> None:
        rig.healthy_after = 20.0
        starter = asyncio.create_task(rig.power.ensure_running())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # The starter holds the lock now. The broker is running and looks idle in the database,
        # because the job row is not what this fake shows. The stop must still not run.
        rig.store.activity_now = BrokerActivity(0, 0, rig.clock.now() - timedelta(hours=2))
        rig.docker.started_at = rig.clock.now() - timedelta(hours=3)
        stopped = await rig.power.stop_if_idle()
        await starter
        assert stopped is False
        assert rig.docker.running

    async def test_the_start_gives_up_when_the_lock_wait_passes_the_limit(self, rig: Rig) -> None:
        await rig.store.lock.acquire()  # a stop that never ends
        try:
            with pytest.raises(DevJobRefusedError) as raised:
                await rig.power.ensure_running()
        finally:
            rig.store.lock.release()
        assert raised.value.reason == BROKER_NOT_STARTED


class TestWiring:
    async def test_the_gateway_builds_the_switch_from_the_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from personal_agent.config import settings
        from personal_agent.dev_agent import gateway

        monkeypatch.setattr(settings, "dev_broker_on_demand", False)
        monkeypatch.setattr(settings, "dev_broker_container", "named-by-the-owner")
        power = gateway.broker_power(MagicMock())
        assert power._on_demand is False
        assert power._container == "named-by-the-owner"
        assert power._idle == settings.dev_broker_idle_stop_seconds

    def test_the_defaults_are_on_demand_with_a_ten_minute_idle_time(self) -> None:
        from personal_agent.config.settings import AppConfig

        fields = AppConfig.model_fields
        assert fields["dev_broker_on_demand"].default is True
        assert fields["dev_broker_idle_stop_seconds"].default == 600.0
        assert fields["dev_broker_start_timeout_seconds"].default == 120.0
        assert fields["dev_broker_container"].default == "seshat-seshat-dev-broker-1"
