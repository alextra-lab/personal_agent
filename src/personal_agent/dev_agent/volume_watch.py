"""The size watcher of a toolchain job's volumes (ADR-0159 Amendment 2, B2.4, B3.2; AC-22).

A named Docker volume has no size cap, and the disk has no quota (ext4). A Rust or Go build writes
hundreds of megabytes to ``/build``, and a runaway build writes more. So the supervisor reads the
size of the volumes of a running job every 15 seconds. When a volume passes its cap
(``volume_caps_mb`` of the profile), the watcher tells the lease keeper to stop the job with the
reason ``volume_too_large``. The supervisor then stops the container, saves the workspace, and ends
the job as ``failed`` with that reason, as it does for any stop. A fast writer can pass the cap by
some GB before the next read, so the caps are far below the free space. A job could also try to
escape the cap by making the read fail (millions of files make ``du`` slow). So the read has a time
limit, and three failed reads in a row stop the job with the reason ``volume_unreadable``.

The same read takes one sample of the cgroup's peak memory. At the end of the job, the watcher logs
the event ``dev_job_resource_peak`` with the highest values that it saw. The peaks are samples, one
every interval, so a short peak between two reads of ``/build`` is missed. The memory value is the
kernel's own peak (``memory.peak``), which holds everything since the start, so it is not missed.

The watcher runs only for the kinds that have a profile with caps (see
:func:`volume_watcher_factory`). The page and Python jobs have none, and nothing changes for them.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

import structlog

from personal_agent.dev_agent.container_spec import ContainerProfiles, agent_container_name
from personal_agent.dev_agent.jobs import DevJob
from personal_agent.dev_agent.launcher import CommandRunner, run_command

log = structlog.get_logger(__name__)

#: The stop reason that the job records and the card shows (ADR-0159 B2.4, AC-22).
VOLUME_TOO_LARGE = "volume_too_large"

#: The stop reason when the capped volume could not be read three times in a row (a job that makes
#: ``du`` very slow, or Docker that fails): a watcher that cannot read must not let the job go on.
VOLUME_UNREADABLE = "volume_unreadable"

#: Reads in a row that may fail before the job is stopped.
MAX_UNREADABLE_READS = 3

#: Seconds between two reads (ADR-0159 B2.4).
WATCH_INTERVAL_SECONDS = 15.0

#: The paths that the watcher reads in the agent container. ``/build`` has a cap. ``/workspace`` has
#: none (the ADR gives no number), so it is measured and recorded in the peak event only.
WATCHED_PATHS: tuple[str, ...] = ("/build", "/workspace")

_MIB = 1024 * 1024
_DU_LINE = re.compile(r"^(\d+)\t(\S+)$")
_NUMBER_LINE = re.compile(r"^\d+$")

#: Runs in the container: ``du`` of each path ($@), then the kernel's peak memory of the cgroup. The
#: paths are arguments, never part of the script text.
_READ_SCRIPT = (
    'timeout -s KILL 40 du -sk -x "$@" 2>/dev/null; cat /sys/fs/cgroup/memory.peak 2>/dev/null'
)


@dataclass(frozen=True)
class Sample:
    """One read of a running container.

    Attributes:
        sizes: The size in bytes of each watched path that ``du`` reported.
        memory_peak_bytes: The cgroup's peak memory in bytes, or ``None`` when it was not readable.
    """

    sizes: Mapping[str, int]
    memory_peak_bytes: int | None


class ResourceSampler(Protocol):
    """Reads the volumes and the memory peak of one job's container."""

    async def sample(self, job_id: UUID, paths: Sequence[str]) -> Sample | None:
        """Read the container.

        Args:
            job_id: The job.
            paths: The paths whose size to read.

        Returns:
            The sample, or ``None`` when the container does not run (yet).
        """
        ...


class Sleeper(Protocol):
    """The part of the supervisor's clock that the watcher needs."""

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds``."""
        ...


def parse_sample(stdout: str) -> Sample:
    """Parse the output of the read script.

    Args:
        stdout: ``du`` lines (``<KiB><TAB><path>``), then at most one line with the peak memory.

    Returns:
        The sample. A line that does not match is ignored.
    """
    sizes: dict[str, int] = {}
    memory: int | None = None
    for line in stdout.splitlines():
        found = _DU_LINE.match(line.strip("\r"))
        if found is not None:
            sizes[found.group(2)] = int(found.group(1)) * 1024
        elif _NUMBER_LINE.match(line.strip()):
            memory = int(line.strip())
    return Sample(sizes, memory)


class DockerResourceSampler:
    """Reads a job's agent container with one ``docker exec`` (the gateway has the Docker CLI)."""

    def __init__(self, runner: CommandRunner = run_command) -> None:
        """Create the sampler.

        Args:
            runner: Runs the ``docker`` CLI. Tests pass a fake.
        """
        self._run = runner

    async def sample(self, job_id: UUID, paths: Sequence[str]) -> Sample | None:
        """Run ``du`` and read ``memory.peak`` in the job's agent container.

        Args:
            job_id: The job.
            paths: The paths whose size to read.

        Returns:
            The sample. ``None`` when the container does not exist or does not run.
        """
        result = await self._run(
            [
                "docker", "exec", agent_container_name(job_id),
                "sh", "-c", _READ_SCRIPT, "sh", *paths,
            ]
        )  # fmt: skip
        if result.returncode != 0 and not result.stdout.strip():
            if "No such container" in result.stderr or "is not running" in result.stderr:
                return None
            raise OSError(f"the read failed ({result.returncode}): {result.stderr.strip()[:200]}")
        return parse_sample(result.stdout)


@dataclass
class Peaks:
    """The highest values that the watcher saw.

    Attributes:
        memory_bytes: The highest ``memory.peak`` that a read returned.
        sizes: The largest size of each path.
        reads: The number of reads that returned a sample.
    """

    memory_bytes: int = 0
    sizes: dict[str, int] = field(default_factory=dict)
    reads: int = 0


StopCallback = Callable[[str], Awaitable[None]]


class VolumeWatcher:
    """Reads one job's volumes on an interval and stops the job when a cap is passed."""

    def __init__(
        self,
        *,
        job_id: UUID,
        sampler: ResourceSampler,
        sleeper: Sleeper,
        caps_bytes: Mapping[str, int],
        paths: Sequence[str] = WATCHED_PATHS,
        interval_seconds: float = WATCH_INTERVAL_SECONDS,
    ) -> None:
        """Create the watcher.

        Args:
            job_id: The job.
            sampler: Reads the container.
            sleeper: Waits between two reads. The supervisor's clock, so a test can move it.
            caps_bytes: The cap in bytes of each path. A path that is not listed has no cap.
            paths: The paths to read.
            interval_seconds: Seconds between two reads.
        """
        self._job_id = job_id
        self._sampler = sampler
        self._sleeper = sleeper
        self._caps = dict(caps_bytes)
        self._paths = tuple(paths)
        self._interval = interval_seconds
        self.peaks = Peaks()

    def exceeded(self, sample: Sample) -> list[str]:
        """Return the paths of ``sample`` that are over their cap.

        Args:
            sample: One read.

        Returns:
            A path is over its cap when its size is greater than the cap. A size equal to the cap
            is allowed.
        """
        return sorted(path for path, cap in self._caps.items() if sample.sizes.get(path, 0) > cap)

    def _record(self, sample: Sample) -> None:
        self.peaks.reads += 1
        if sample.memory_peak_bytes is not None:
            self.peaks.memory_bytes = max(self.peaks.memory_bytes, sample.memory_peak_bytes)
        for path, size in sample.sizes.items():
            self.peaks.sizes[path] = max(self.peaks.sizes.get(path, 0), size)

    async def run(self, on_exceeded: StopCallback) -> None:
        """Read until a cap is passed or the task is cancelled.

        When a read shows a path over its cap, call ``on_exceeded(VOLUME_TOO_LARGE)`` once and
        return. A failed read is logged and tried again at the next interval, and the third one in a row
        calls ``on_exceeded(VOLUME_UNREADABLE)``. When the task ends,
        for either reason, the event ``dev_job_resource_peak`` is logged.

        Args:
            on_exceeded: Called with the stop reason. The supervisor passes the lease keeper's stop.
        """
        trace = {"job_id": str(self._job_id), "trace_id": None}
        unreadable = 0
        try:
            while True:
                await self._sleeper.sleep(self._interval)
                try:
                    sample = await self._sampler.sample(self._job_id, self._paths)
                except Exception as exc:  # noqa: BLE001 — a failed read is counted, not fatal at once
                    log.warning(
                        "dev_job_volume_read_failed", error_type=type(exc).__name__, **trace
                    )
                    sample = Sample({}, None)
                    failed = True
                else:
                    failed = False
                if sample is None:
                    continue  # the container does not run yet, or no longer
                if not failed:
                    self._record(sample)
                over = self.exceeded(sample)
                if over:
                    log.warning(
                        "dev_job_volume_too_large",
                        paths=over,
                        sizes={p: sample.sizes.get(p, 0) for p in over},
                        path_caps={
                            p: self._caps[p] for p in over
                        },  # `caps` is a number in the log index (FRE-1991)
                        **trace,
                    )
                    await on_exceeded(VOLUME_TOO_LARGE)
                    return
                # A capped path with no size is a failed read (``du`` was killed or did not run). Three
                # in a row stop the job: a job must not escape its cap by making the read fail.
                unreadable = unreadable + 1 if any(p not in sample.sizes for p in self._caps) else 0
                if unreadable >= MAX_UNREADABLE_READS:
                    log.warning("dev_job_volume_unreadable", reads=unreadable, **trace)
                    await on_exceeded(VOLUME_UNREADABLE)
                    return
        finally:
            log.info(
                "dev_job_resource_peak",
                peak_memory_bytes=self.peaks.memory_bytes,
                peak_sizes_bytes=dict(self.peaks.sizes),
                reads=self.peaks.reads,
                interval_seconds=self._interval,
                **trace,
            )


WatcherFactory = Callable[[DevJob, Sleeper], VolumeWatcher | None]


def volume_watcher_factory(
    profiles: ContainerProfiles, sampler: ResourceSampler | None = None
) -> WatcherFactory:
    """Return the function that builds a watcher for a job, or ``None`` for a kind without caps.

    Args:
        profiles: The container profiles. The ``rust_agent`` and ``go_agent`` profiles give the caps
            of a Rust and a Go job.
        sampler: Reads the container. Defaults to :class:`DockerResourceSampler`.

    Returns:
        A function of the job and the supervisor's clock. It returns ``None`` for the page and Python
        kinds, whose profile holds no cap, and for a kind that has no profile yet.
    """
    reader = sampler or DockerResourceSampler()

    def build(job: DevJob, sleeper: Sleeper) -> VolumeWatcher | None:
        if job.kind == "rust":
            profile = profiles.rust_agent
        elif job.kind == "go":
            profile = profiles.go_agent
        else:
            return None
        caps = {t: mb * _MIB for t, mb in profile.volume_caps_mb.items()}
        return VolumeWatcher(job_id=job.id, sampler=reader, sleeper=sleeper, caps_bytes=caps)

    return build
