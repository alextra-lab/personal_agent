# ruff: noqa: D101, D102, D103, D107
"""The size watcher of a toolchain job's volumes (ADR-0159 Amendment 2, B2.4; AC-22; FRE-1964).

The watcher reads the volumes of a running job every 15 seconds and stops the job when a cap is
passed. These tests use a fake clock, a fake sampler and a fake Docker CLI. The test with a real
container is in ``test_fre1964_volume_watch_live.py``, and the one with the real supervisor and
the job store is in ``test_fre1964_volume_watch_integration.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

from personal_agent.dev_agent.container_spec import agent_container_name, load_profiles
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_agent.launcher import CommandResult
from personal_agent.dev_agent.volume_watch import (
    MAX_UNREADABLE_READS,
    VOLUME_TOO_LARGE,
    VOLUME_UNREADABLE,
    WATCH_INTERVAL_SECONDS,
    DockerResourceSampler,
    Sample,
    VolumeWatcher,
    parse_sample,
    volume_watcher_factory,
)

from .test_fre1963_toolchain_plumbing import _job as _make_job

_MIB = 1024 * 1024
_CAP = 64 * _MIB


class _Clock:
    """A sleeper that returns at once and counts the seconds that the watcher asked for."""

    def __init__(self) -> None:
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        await asyncio.sleep(0)


class _Sampler:
    """Returns the queued samples in order. An exception in the queue is raised."""

    def __init__(self, *samples: Sample | None | Exception) -> None:
        self._queue = list(samples)
        self.calls: list[tuple[UUID, tuple[str, ...]]] = []

    async def sample(self, job_id: UUID, paths: Sequence[str]) -> Sample | None:
        self.calls.append((job_id, tuple(paths)))
        if not self._queue:
            await asyncio.Event().wait()  # no more reads: wait until the test cancels the watcher
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _sample(build_mb: float, workspace_mb: float = 1, memory_mb: float = 100) -> Sample:
    return Sample(
        {"/build": int(build_mb * _MIB), "/workspace": int(workspace_mb * _MIB)},
        int(memory_mb * _MIB),
    )


def _watcher(sampler: _Sampler, clock: _Clock, job_id: UUID | None = None) -> VolumeWatcher:
    return VolumeWatcher(
        job_id=job_id or uuid4(),
        sampler=sampler,
        sleeper=clock,
        caps_bytes={"/build": _CAP},
    )


class _Stops:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    async def __call__(self, reason: str) -> None:
        self.reasons.append(reason)


async def _run_until_idle(watcher: VolumeWatcher, stops: _Stops) -> None:
    task = asyncio.create_task(watcher.run(stops))
    for _ in range(50):
        await asyncio.sleep(0)
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class TestTheCap:
    @pytest.mark.asyncio
    async def test_a_volume_over_its_cap_stops_the_job_with_the_reason_that_the_card_shows(
        self,
    ) -> None:
        stops = _Stops()
        await _run_until_idle(_watcher(_Sampler(_sample(128)), _Clock()), stops)
        assert stops.reasons == [VOLUME_TOO_LARGE] == ["volume_too_large"]

    @pytest.mark.asyncio
    async def test_the_stop_is_asked_once_and_the_watcher_ends(self) -> None:
        stops = _Stops()
        sampler = _Sampler(_sample(128), _sample(129), _sample(130))
        await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert len(stops.reasons) == 1
        assert len(sampler.calls) == 1

    @pytest.mark.asyncio
    async def test_a_volume_under_its_cap_is_left_alone(self) -> None:
        stops = _Stops()
        await _run_until_idle(_watcher(_Sampler(_sample(10), _sample(63.9)), _Clock()), stops)
        assert stops.reasons == []

    @pytest.mark.asyncio
    async def test_a_volume_exactly_at_its_cap_is_allowed_and_one_byte_more_is_not(self) -> None:
        watcher = _watcher(_Sampler(), _Clock())
        assert watcher.exceeded(Sample({"/build": _CAP}, None)) == []
        assert watcher.exceeded(Sample({"/build": _CAP + 1}, None)) == ["/build"]

    @pytest.mark.asyncio
    async def test_a_path_without_a_cap_never_stops_the_job(self) -> None:
        stops = _Stops()
        await _run_until_idle(_watcher(_Sampler(_sample(1, workspace_mb=9000)), _Clock()), stops)
        assert stops.reasons == []

    @pytest.mark.asyncio
    async def test_a_sample_with_no_size_for_the_capped_path_is_not_a_stop(self) -> None:
        stops = _Stops()
        await _run_until_idle(_watcher(_Sampler(Sample({}, 5)), _Clock()), stops)
        assert stops.reasons == []


class TestTheInterval:
    @pytest.mark.asyncio
    async def test_the_watcher_reads_every_15_seconds(self) -> None:
        assert WATCH_INTERVAL_SECONDS == 15.0
        clock = _Clock()
        await _run_until_idle(
            _watcher(_Sampler(_sample(1), _sample(2), _sample(3)), clock), _Stops()
        )
        assert clock.slept[:3] == [15.0, 15.0, 15.0]

    @pytest.mark.asyncio
    async def test_the_first_read_comes_after_one_interval_and_not_at_once(self) -> None:
        clock = _Clock()
        sampler = _Sampler()
        task = asyncio.create_task(_watcher(sampler, clock).run(_Stops()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert clock.slept == [15.0]
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_the_watcher_reads_the_build_volume_and_the_workspace(self) -> None:
        job_id = uuid4()
        sampler = _Sampler(_sample(1))
        await _run_until_idle(_watcher(sampler, _Clock(), job_id), _Stops())
        assert sampler.calls[0] == (job_id, ("/build", "/workspace"))


class TestAFailedReadIsNotTheEndOfTheWatch:
    @pytest.mark.asyncio
    async def test_a_container_that_does_not_run_yet_is_skipped(self) -> None:
        stops = _Stops()
        sampler = _Sampler(None, None, _sample(128))
        await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert stops.reasons == [VOLUME_TOO_LARGE]
        assert len(sampler.calls) == 3

    @pytest.mark.asyncio
    async def test_a_read_that_raises_is_logged_and_the_next_read_still_stops_the_job(self) -> None:
        stops = _Stops()
        sampler = _Sampler(OSError("docker is busy"), _sample(128))
        with capture_logs() as logs:
            await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert stops.reasons == [VOLUME_TOO_LARGE]
        failed = [e for e in logs if e["event"] == "dev_job_volume_read_failed"]
        assert [e["error_type"] for e in failed] == ["OSError"]
        assert "docker is busy" not in str(failed)


class TestAJobCannotEscapeItsCapByMakingTheReadFail:
    """A watcher that cannot read must not let the job go on for ever (found in the review of the diff)."""

    @pytest.mark.asyncio
    async def test_three_reads_in_a_row_without_a_size_for_the_capped_path_stop_the_job(
        self,
    ) -> None:
        assert MAX_UNREADABLE_READS == 3
        stops = _Stops()
        sampler = _Sampler(Sample({}, 5), Sample({}, 5), Sample({}, 5), _sample(1))
        await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert stops.reasons == [VOLUME_UNREADABLE] == ["volume_unreadable"]
        assert len(sampler.calls) == 3

    @pytest.mark.asyncio
    async def test_three_reads_that_raise_stop_the_job(self) -> None:
        stops = _Stops()
        sampler = _Sampler(OSError("a"), OSError("b"), OSError("c"))
        await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert stops.reasons == [VOLUME_UNREADABLE]

    @pytest.mark.asyncio
    async def test_a_good_read_between_resets_the_count(self) -> None:
        stops = _Stops()
        bad = Sample({}, 5)
        sampler = _Sampler(bad, bad, _sample(1), bad, bad, _sample(2))
        await _run_until_idle(_watcher(sampler, _Clock()), stops)
        assert stops.reasons == []

    @pytest.mark.asyncio
    async def test_a_container_that_does_not_run_is_not_an_unreadable_volume(self) -> None:
        stops = _Stops()
        await _run_until_idle(_watcher(_Sampler(None, None, None, None, None), _Clock()), stops)
        assert stops.reasons == []

    @pytest.mark.asyncio
    async def test_a_failed_read_does_not_count_as_a_read_in_the_peaks(self) -> None:
        sampler = _Sampler(OSError("a"), _sample(5))
        watcher = _watcher(sampler, _Clock())
        await _run_until_idle(watcher, _Stops())
        assert watcher.peaks.reads == 1

    def test_the_script_kills_a_du_that_runs_too_long(self) -> None:
        from personal_agent.dev_agent import volume_watch

        assert "timeout -s KILL" in volume_watch._READ_SCRIPT


class TestThePeakEvent:
    @pytest.mark.asyncio
    async def test_the_event_holds_the_highest_memory_and_sizes_that_were_read(self) -> None:
        job_id = uuid4()
        sampler = _Sampler(
            _sample(10, workspace_mb=5, memory_mb=300),
            _sample(40, workspace_mb=2, memory_mb=900),
            _sample(20, workspace_mb=7, memory_mb=400),
        )
        with capture_logs() as logs:
            await _run_until_idle(_watcher(sampler, _Clock(), job_id), _Stops())
        (event,) = [e for e in logs if e["event"] == "dev_job_resource_peak"]
        assert event["job_id"] == str(job_id)
        assert event["peak_memory_bytes"] == 900 * _MIB
        assert event["peak_sizes_bytes"] == {"/build": 40 * _MIB, "/workspace": 7 * _MIB}
        assert event["reads"] == 3

    @pytest.mark.asyncio
    async def test_the_event_is_logged_when_the_stop_ends_the_watch(self) -> None:
        with capture_logs() as logs:
            await _run_until_idle(_watcher(_Sampler(_sample(128)), _Clock()), _Stops())
        (event,) = [e for e in logs if e["event"] == "dev_job_resource_peak"]
        assert event["peak_sizes_bytes"]["/build"] == 128 * _MIB

    @pytest.mark.asyncio
    async def test_the_event_is_logged_when_the_job_ends_and_the_watcher_is_cancelled(self) -> None:
        with capture_logs() as logs:
            await _run_until_idle(_watcher(_Sampler(), _Clock()), _Stops())
        (event,) = [e for e in logs if e["event"] == "dev_job_resource_peak"]
        assert event["reads"] == 0 and event["peak_memory_bytes"] == 0


class TestTheParser:
    def test_du_lines_become_bytes_and_the_last_number_is_the_memory_peak(self) -> None:
        out = "131072\t/build\n4\t/workspace\n123456789\n"
        assert parse_sample(out) == Sample({"/build": 131072 * 1024, "/workspace": 4096}, 123456789)

    def test_a_missing_memory_peak_is_none(self) -> None:
        assert parse_sample("4\t/build\n").memory_peak_bytes is None

    def test_a_line_that_does_not_match_is_ignored(self) -> None:
        assert parse_sample("du: cannot read '/x': Permission denied\n7\t/build\n") == Sample(
            {"/build": 7168}, None
        )


class _Runner:
    def __init__(self, result: CommandResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    async def __call__(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.calls.append(list(args))
        return self.result


class TestTheDockerSampler:
    @pytest.mark.asyncio
    async def test_one_exec_in_the_agent_container_with_the_paths_as_arguments(self) -> None:
        job_id = uuid4()
        runner = _Runner(CommandResult(0, "10\t/build\n3\t/workspace\n555\n", ""))
        sample = await DockerResourceSampler(runner).sample(job_id, ("/build", "/workspace"))
        assert sample == Sample({"/build": 10240, "/workspace": 3072}, 555)
        (args,) = runner.calls
        assert args[:3] == ["docker", "exec", agent_container_name(job_id)]
        assert args[3:5] == ["sh", "-c"]
        # The paths are arguments of the script ($@), never part of its text.
        assert args[-3:] == ["sh", "/build", "/workspace"]
        assert "/build" not in args[5] and "/workspace" not in args[5]
        assert "du -sk -x" in args[5] and "memory.peak" in args[5]

    @pytest.mark.asyncio
    async def test_no_container_is_no_sample(self) -> None:
        job_id = uuid4()
        for stderr in (
            "Error response from daemon: No such container: x",
            "Error response from daemon: container x is not running",
        ):
            runner = _Runner(CommandResult(1, "", stderr))
            assert await DockerResourceSampler(runner).sample(job_id, ("/build",)) is None

    @pytest.mark.asyncio
    async def test_a_failure_of_another_kind_raises_so_that_the_watcher_logs_it(self) -> None:
        runner = _Runner(CommandResult(125, "", "docker: something else"))
        with pytest.raises(OSError):
            await DockerResourceSampler(runner).sample(uuid4(), ("/build",))

    @pytest.mark.asyncio
    async def test_a_du_that_failed_in_part_still_gives_the_sizes_it_read(self) -> None:
        runner = _Runner(CommandResult(1, "10\t/build\n", "du: cannot read"))
        sample = await DockerResourceSampler(runner).sample(uuid4(), ("/build",))
        assert sample == Sample({"/build": 10240}, None)


def _job(kind: str) -> DevJob:
    return _make_job(kind)


class TestTheFactory:
    def test_a_rust_job_gets_a_watcher_with_the_cap_of_its_profile(self) -> None:
        profiles = load_profiles()
        watcher = volume_watcher_factory(profiles, _Sampler())(_job("rust"), _Clock())
        assert watcher is not None
        over = Sample({"/build": 5 * 1024 * _MIB + 1}, None)
        under = Sample({"/build": 5 * 1024 * _MIB}, None)
        assert watcher.exceeded(over) == ["/build"]
        assert watcher.exceeded(under) == []

    @pytest.mark.parametrize("kind", ["page", "python", "go"])
    def test_a_kind_without_a_cap_gets_no_watcher(self, kind: str) -> None:
        assert volume_watcher_factory(load_profiles(), _Sampler())(_job(kind), _Clock()) is None
