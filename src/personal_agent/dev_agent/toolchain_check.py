"""The publish check of a ``rust`` job, gateway side (ADR-0159 Amendment 2, B3.2, B5; FRE-1965).

This is the toolchain version of :mod:`personal_agent.dev_agent.python_check`. A check has one
``fetch`` step and several networkless steps, each in its own container, and the exit status of each
one decides it:

* ``fetch`` runs ``docker/dev-agent/fetch-rust.py`` in the fetch container on the ``dev-fetch``
  network. It receives only ``Cargo.lock`` of the result commit, so no repo code is present and none
  can run. It writes the vendor folder into a new ``/env`` volume.
* ``build``, ``run``, ``test`` and ``clippy`` run ``docker/dev-agent/rust-check.py`` in networkless
  containers. They mount ``/env`` and ``/repo`` read-only and share one ``/build`` volume.

This module holds the pure parts: the steps and their limits, the one-file tar for the fetch container,
and the result that the job stores. The Docker calls are :class:`ToolchainCheckLauncher`, which
:class:`~personal_agent.dev_agent.launcher.DockerLauncher` implements. The tars come from
:mod:`personal_agent.dev_agent.python_check`. The Go check of stage 5 adds its own step names and
limits here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from personal_agent.dev_agent.publish_check import CheckStep, _clip
from personal_agent.dev_agent.python_check import repo_tar

if TYPE_CHECKING:
    # The launcher imports this module, so the type is imported for annotations only.
    from personal_agent.dev_agent.launcher import BytesResult

RustStepName = Literal["fetch", "build", "run", "test", "clippy"]

#: The steps of the Rust check, in order (B5.3).
RUST_STEPS: tuple[RustStepName, ...] = ("fetch", "build", "run", "test", "clippy")
#: The steps that run in a networkless container.
RUST_CHECK_STEPS: tuple[RustStepName, ...] = ("build", "run", "test", "clippy")
#: The time limit of each run in seconds (B3.2). The limits in ``fetch-rust.py`` and
#: ``rust-check.py`` are a little below these, so the script reports its own timeout before the
#: launcher cuts the container (exit status 124).
RUST_RUN_SECONDS: Mapping[RustStepName, float] = {
    "fetch": 200.0,
    "build": 840.0,
    "run": 60.0,
    "test": 280.0,
    "clippy": 560.0,
}
#: The steps that run longer than the fence's default action limit
#: (``SupervisorPolicy.action_timeout_seconds``, 300 s) ask for their run limit plus 60 s (B3.2).
#: The other steps stay inside the default.
RUST_FENCE_SECONDS: Mapping[RustStepName, float] = {
    "build": RUST_RUN_SECONDS["build"] + 60.0,
    "clippy": RUST_RUN_SECONDS["clippy"] + 60.0,
}
#: The file that the fetch container receives (B5.1).
RUST_FETCH_FILES = ("Cargo.lock",)


@dataclass(frozen=True)
class ToolchainCheckSetup:
    """What the launcher prepared for the runs of one toolchain check.

    Attributes:
        image_id: The id of the check image. The step runs start from it, not from the tag.
        fetch_image_id: The id of the fetch image. The fetch run starts from it.
    """

    image_id: str
    fetch_image_id: str


class ToolchainCheckLauncher(Protocol):
    """The Docker side of a toolchain check. Every resource carries the job and scope labels."""

    async def prepare_toolchain_check(
        self, job_id: UUID, kind: str, fetch_inputs: bytes, repo: bytes
    ) -> ToolchainCheckSetup:
        """Resolve both image ids and fill the input volumes."""
        ...

    async def run_toolchain_fetch(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, timeout: float
    ) -> BytesResult:
        """Run the fetch container to its end, then remove it. Return its output."""
        ...

    async def run_toolchain_step(
        self,
        job_id: UUID,
        kind: str,
        setup: ToolchainCheckSetup,
        step: str,
        timeout: float,
    ) -> BytesResult:
        """Run one check step in its own container, then remove it. Return its output."""
        ...

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        """Remove the containers and volumes of the toolchain check of the job."""
        ...


def lock_inputs_tar(lock: bytes | None) -> bytes:
    """Return the tar for the fetch container: ``Cargo.lock``, nothing else (B5.1).

    A lock that the result commit lacks is left out, and the fetch step then fails with its own
    message. No other file of the repo can enter: this function takes no other bytes.

    Args:
        lock: The bytes of ``Cargo.lock`` at the result commit, or ``None``.

    Returns:
        The tar bytes, for ``docker cp``.
    """
    return repo_tar({"Cargo.lock": lock} if lock else {})


@dataclass(frozen=True)
class ToolchainCheckResult:
    """The result that the job stores for a toolchain job (B5.3).

    Attributes:
        kind: The kind of the job, for example ``rust``.
        expected: The names of the steps that a complete check has, in order.
        steps: The steps, in order.
        image_digest: The id of the check image that ran, or ``None`` if the check did not start.
        fetch_image_digest: The id of the fetch image that ran, or ``None``.
    """

    kind: str
    expected: tuple[str, ...]
    steps: tuple[CheckStep, ...]
    image_digest: str | None
    fetch_image_digest: str | None

    @property
    def passed(self) -> bool:
        """All steps passed, and both image digests are known."""
        return (
            tuple(s.name for s in self.steps) == self.expected
            and all(s.passed for s in self.steps)
            and self.image_digest is not None
            and self.fetch_image_digest is not None
        )

    def to_json(self) -> dict[str, object]:
        """Return the JSON object for ``dev_jobs.check_result``."""
        return {
            "kind": self.kind,
            "passed": self.passed,
            "steps": [
                {"name": s.name, "passed": s.passed, "messages": list(s.messages)}
                for s in self.steps
            ],
            "image_digest": self.image_digest,
            "fetch_image_digest": self.fetch_image_digest,
        }


def rust_check_result(
    setup: ToolchainCheckSetup | None,
    steps: Sequence[CheckStep],
    *,
    problem: str | None = None,
) -> ToolchainCheckResult:
    """Combine the runs of a Rust check into the stored result.

    Args:
        setup: The image ids, or ``None`` when the check could not start.
        steps: The steps that ran.
        problem: Why the check could not start (a cap on the repo). With it, every step fails with
            this reason, and ``steps`` is ignored.

    Returns:
        The result.
    """
    if problem is not None:
        steps = [CheckStep(name, False, _clip([problem])) for name in RUST_STEPS]
    return ToolchainCheckResult(
        kind="rust",
        expected=RUST_STEPS,
        steps=tuple(steps),
        image_digest=setup.image_id if setup is not None else None,
        fetch_image_digest=setup.fetch_image_id if setup is not None else None,
    )
