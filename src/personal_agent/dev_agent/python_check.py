"""The publish check of a ``python`` job, gateway side (ADR-0159 Amendment 1 A3.4, A4.2; FRE-1827).

The check has four steps, each in its own container, and the exit status of each one decides it:

* ``fetch`` — the fetch container (``docker/dev-agent/fetch-env.py``) on the ``dev-fetch`` network.
  It receives only ``pyproject.toml`` and ``uv.lock`` of the result commit, so no repo code is
  present and none can run. It installs the locked wheels into a new environment volume.
* ``import``, ``entry_points``, ``repo_tests`` — networkless containers with the D7.3 limits. They
  mount the environment and the exported repo read-only. Nothing is installed
  (``docker/dev-agent/py-check.py``).

This module holds the pure parts: the two tars, the step of one run, and the result that the job
stores. The Docker calls are :class:`PythonCheckLauncher`, which
:class:`~personal_agent.dev_agent.launcher.DockerLauncher` implements. The result keeps the digests
of both images that ran (AC-4).
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from personal_agent.dev_agent.publish_check import CheckStep, _clip

if TYPE_CHECKING:
    # The launcher imports this module, so the type is imported for annotations only.
    from personal_agent.dev_agent.launcher import BytesResult

PythonStepName = Literal["fetch", "import", "entry_points", "repo_tests"]

#: The steps of the check, in order (A3.4).
PYTHON_STEPS: tuple[PythonStepName, ...] = ("fetch", "import", "entry_points", "repo_tests")
#: The time limit of each run. Each one stays under the fence's action limit
#: (``SupervisorPolicy.action_timeout_seconds``), so the fence never cuts a run that is in its
#: budget. The three networkless steps fit in the 5 minutes of D7.3. The limits in
#: ``py-check.py`` and ``fetch-env.py`` are a little below these.
RUN_SECONDS: Mapping[PythonStepName, float] = {
    "fetch": 200.0,
    "import": 40.0,
    "entry_points": 60.0,
    "repo_tests": 150.0,
}
#: Caps of the exported repo tree. A larger repo cannot be mounted for the check, and fails it.
MAX_REPO_FILES = 5000
MAX_REPO_BYTES = 20 * 1024 * 1024
#: The largest ``pyproject.toml`` or ``uv.lock`` that the check reads.
MAX_LOCK_BYTES = 8 * 1024 * 1024
#: The two files that the fetch container receives.
FETCH_FILES = ("pyproject.toml", "uv.lock")
#: The lines of a step's output that the result keeps.
KEPT_LINES = 12


@dataclass(frozen=True)
class PythonCheckSetup:
    """What the launcher prepared for the runs of one Python check.

    Attributes:
        image_id: The id of the check image. The three step runs start from it, not from the tag.
        fetch_image_id: The id of the fetch image. The fetch run starts from it.
    """

    image_id: str
    fetch_image_id: str


class PythonCheckLauncher(Protocol):
    """The Docker side of the Python check. Every resource carries the job and scope labels."""

    async def prepare_python_check(
        self, job_id: UUID, fetch_inputs: bytes, repo: bytes
    ) -> PythonCheckSetup:
        """Resolve both image ids and fill the input volumes."""
        ...

    async def run_python_fetch(
        self, job_id: UUID, setup: PythonCheckSetup, timeout: float
    ) -> BytesResult:
        """Run the fetch container to its end, then remove it. Return its output."""
        ...

    async def run_python_step(
        self, job_id: UUID, setup: PythonCheckSetup, step: PythonStepName, timeout: float
    ) -> BytesResult:
        """Run one check step in its own container, then remove it. Return its output."""
        ...

    async def remove_python_check(self, job_id: UUID) -> None:
        """Remove the Python check containers and volumes of the job."""
        ...


def _plain_tar(files: Mapping[str, bytes]) -> bytes:
    """Return a tar of regular files with mode 0644 and a fixed time, depending on bytes only."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path, data in sorted(files.items()):
            parts = path.split("/")
            if not path or path.startswith("/") or "\\" in path or "" in parts or ".." in parts:
                raise ValueError(f"{path!r} is not a path inside the repo")
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def fetch_inputs_tar(pyproject: bytes | None, lock: bytes | None) -> bytes:
    """Return the tar for the fetch container: ``pyproject.toml`` and ``uv.lock``, nothing else.

    A file that the result commit lacks is left out, and the fetch step then fails with uv's own
    message. No other file of the repo can enter: this function takes no other bytes (A3.4).

    Args:
        pyproject: The bytes of ``pyproject.toml`` at the result commit, or ``None``.
        lock: The bytes of ``uv.lock`` at the result commit, or ``None``.

    Returns:
        The tar bytes, for ``docker cp``.
    """
    files = {name: data for name, data in zip(FETCH_FILES, (pyproject, lock), strict=True) if data}
    return _plain_tar(files)


def repo_tar(files: Mapping[str, bytes]) -> bytes:
    """Return the tar of the exported repo, for the read-only ``/repo`` of the check containers.

    Args:
        files: Every file of the result commit, by its path in the repo.

    Returns:
        The tar bytes, for ``docker cp``.

    Raises:
        ValueError: If a path is absolute or has a ``..`` or empty part.
    """
    return _plain_tar(files)


def step_from_run(name: str, run: BytesResult) -> CheckStep:
    """Return the step that one run gives. The exit status decides it.

    This function never raises: a check that crashes must not read as a pass.

    Args:
        name: The step. The Rust check uses this function too (``toolchain_check.py``).
        run: The output of the run.

    Returns:
        The step. Its messages are the last lines of the output (or the reason of a limit).
    """
    if run.returncode == 124:
        return CheckStep(name, False, (f"the {name} step passed its time limit",))
    if run.returncode == 125:
        return CheckStep(name, False, (f"the {name} step printed more than its output limit",))
    text = run.stdout.decode("utf-8", "replace") + ("\n" + run.stderr if run.stderr.strip() else "")
    # PostgreSQL jsonb refuses a NUL byte (written as \u0000), and the job would end in error.
    text = text.replace("\x00", "")
    lines = [line for line in text.splitlines() if line.strip()][-KEPT_LINES:]
    return CheckStep(name, run.returncode == 0, _clip(lines))


@dataclass(frozen=True)
class PythonCheckResult:
    """The result that the job stores for a ``python`` job (A3.4, AC-4).

    Attributes:
        steps: The steps, in order.
        image_digest: The id of the check image that ran, or ``None`` if the check did not start.
        fetch_image_digest: The id of the fetch image that ran, or ``None``.
    """

    steps: tuple[CheckStep, ...]
    image_digest: str | None
    fetch_image_digest: str | None

    @property
    def passed(self) -> bool:
        """All four steps passed, and both image digests are known."""
        return (
            tuple(s.name for s in self.steps) == PYTHON_STEPS
            and all(s.passed for s in self.steps)
            and self.image_digest is not None
            and self.fetch_image_digest is not None
        )

    def to_json(self) -> dict[str, object]:
        """Return the JSON object for ``dev_jobs.check_result``."""
        return {
            "kind": "python",
            "passed": self.passed,
            "steps": [
                {"name": s.name, "passed": s.passed, "messages": list(s.messages)}
                for s in self.steps
            ],
            "image_digest": self.image_digest,
            "fetch_image_digest": self.fetch_image_digest,
        }


def python_check_result(
    setup: PythonCheckSetup | None,
    steps: Sequence[CheckStep],
    *,
    problem: str | None = None,
) -> PythonCheckResult:
    """Combine the runs into the stored result.

    Args:
        setup: The image ids, or ``None`` when the check could not start.
        steps: The steps that ran.
        problem: Why the check could not start (a cap on the repo). With it, every step fails with
            this reason, and ``steps`` is ignored.

    Returns:
        The result.
    """
    if problem is not None:
        steps = [CheckStep(name, False, _clip([problem])) for name in PYTHON_STEPS]
    return PythonCheckResult(
        steps=tuple(steps),
        image_digest=setup.image_id if setup is not None else None,
        fetch_image_digest=setup.fetch_image_id if setup is not None else None,
    )
