"""The publish check of a ``rust`` or ``go`` job, gateway side (ADR-0159 Amendment 2, B3.2, B5, B6).

This is the toolchain version of :mod:`personal_agent.dev_agent.python_check`. A check has one
``fetch`` step and several networkless steps, each in its own container, and the exit status of each
one decides it:

* ``fetch`` runs ``docker/dev-agent/fetch-rust.py`` in the fetch container on the ``dev-fetch``
  network. It receives only ``Cargo.lock`` of the result commit, so no repo code is present and none
  can run. It writes the vendor folder into a new ``/env`` volume.
* ``build``, ``run``, ``test`` and ``clippy`` run ``docker/dev-agent/rust-check.py`` in networkless
  containers. They mount ``/env`` and ``/repo`` read-only and share one ``/build`` volume.

The Go check (FRE-1967) has the same shape. Its fetch step receives only ``go.mod`` and ``go.sum``
(``docker/dev-agent/fetch-go.py``), and its steps are ``build``, ``vet``, ``run`` and ``test``
(``docker/dev-agent/go-check.py``). A :class:`ToolchainSpec` holds what differs between the kinds.

This module holds the pure parts: the steps and their limits, the one-file tar for the fetch container,
and the result that the job stores. The Docker calls are :class:`ToolchainCheckLauncher`, which
:class:`~personal_agent.dev_agent.launcher.DockerLauncher` implements. The tars come from
:mod:`personal_agent.dev_agent.python_check`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from personal_agent.dev_agent.program_file import (
    SYSTEM_DARWIN_ARM64,
    SYSTEM_LINUX_X86_64,
    go_program_name,
    program_name,
)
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
RUST_RUN_SECONDS: Mapping[str, float] = {
    "fetch": 200.0,
    "build": 840.0,
    "run": 60.0,
    "test": 280.0,
    "clippy": 560.0,
}
#: The steps that run longer than the fence's default action limit
#: (``SupervisorPolicy.action_timeout_seconds``, 300 s) ask for their run limit plus 60 s (B3.2).
#: The other steps stay inside the default.
RUST_FENCE_SECONDS: Mapping[str, float] = {
    "build": RUST_RUN_SECONDS["build"] + 60.0,
    "clippy": RUST_RUN_SECONDS["clippy"] + 60.0,
}
#: The file that the fetch container receives (B5.1).
RUST_FETCH_FILES = ("Cargo.lock",)

GoStepName = Literal["fetch", "build", "vet", "run", "test"]

#: The steps of the Go check, in order (B6.3).
GO_STEPS: tuple[GoStepName, ...] = ("fetch", "build", "vet", "run", "test")
#: The steps that run in a networkless container.
GO_CHECK_STEPS: tuple[GoStepName, ...] = ("build", "vet", "run", "test")
#: The time limit of each run in seconds (B3.2). The limits in ``fetch-go.py`` and ``go-check.py`` are
#: a little below these. The vet limit of the ADR is 120 s, and the run limit 30 s.
GO_RUN_SECONDS: Mapping[str, float] = {
    "fetch": 200.0,
    "build": 280.0,
    "vet": 120.0,
    "run": 30.0,
    "test": 280.0,
}
#: No Go step runs longer than the fence's default action limit (300 s), so none asks for more.
GO_FENCE_SECONDS: Mapping[str, float] = {}
#: The files that the Go fetch container receives (B6.1).
GO_FETCH_FILES = ("go.mod", "go.sum")


@dataclass(frozen=True)
class ProgramTarget:
    """One program that a passed check offers for download (FRE-1975, FRE-1968).

    Attributes:
        system: The system that the program runs on, for example ``linux-x86_64``.
        folder: The folder of the check volume that holds the program of that system. The file in it
            has the name that the kind's ``name_of`` returns.
    """

    system: str
    folder: str


@dataclass(frozen=True)
class ToolchainSpec:
    """What differs between the toolchain kinds in the check (the rest is shared).

    Attributes:
        kind: The kind of the job.
        steps: The steps of a complete check, in order. The first is ``fetch``.
        check_steps: The steps that run in a networkless container.
        run_seconds: The time limit of each step.
        fence_seconds: The action limit that a step asks of the fence, when the default is too short.
        fetch_files: The top-level files of the result commit for the fetch container.
        needs_build: The steps that judge a program that builds. A failed ``build`` step skips them.
        programs: The programs that a passed check offers for download, one for each system, in
            order. Empty for a kind that offers none (FRE-1975, FRE-1968).
        manifest: The file of the result commit that names the program (``Cargo.toml``, ``go.mod``).
        name_of: Reads the program name from the bytes of ``manifest``. ``None`` when there is no
            program.
    """

    kind: str
    steps: tuple[str, ...]
    check_steps: tuple[str, ...]
    run_seconds: Mapping[str, float]
    fence_seconds: Mapping[str, float]
    fetch_files: tuple[str, ...]
    needs_build: tuple[str, ...]
    programs: tuple[ProgramTarget, ...] = ()
    manifest: str | None = None
    name_of: Callable[[bytes | None], str | None] | None = None


RUST_SPEC = ToolchainSpec(
    kind="rust",
    steps=RUST_STEPS,
    check_steps=RUST_CHECK_STEPS,
    run_seconds=RUST_RUN_SECONDS,
    fence_seconds=RUST_FENCE_SECONDS,
    fetch_files=RUST_FETCH_FILES,
    needs_build=("run", "test", "clippy"),
    # The check builds for Linux x86-64: the system of the check image. Cargo puts the debug build
    # in the target folder of the check profile (CARGO_TARGET_DIR=/build/target).
    programs=(ProgramTarget(SYSTEM_LINUX_X86_64, "/build/target/debug"),),
    manifest="Cargo.toml",
    name_of=program_name,
)
GO_SPEC = ToolchainSpec(
    kind="go",
    steps=GO_STEPS,
    check_steps=GO_CHECK_STEPS,
    run_seconds=GO_RUN_SECONDS,
    fence_seconds=GO_FENCE_SECONDS,
    fetch_files=GO_FETCH_FILES,
    needs_build=("vet", "run", "test"),
    # The build step writes the Linux programs to /build/bin and, with GOOS=darwin GOARCH=arm64, the
    # Mac programs to /build/bin-darwin-arm64 (go-check.py). Both come from the check, never from the
    # agent's container. Only the Linux one is ever run.
    programs=(
        ProgramTarget(SYSTEM_LINUX_X86_64, "/build/bin"),
        ProgramTarget(SYSTEM_DARWIN_ARM64, "/build/bin-darwin-arm64"),
    ),
    manifest="go.mod",
    name_of=go_program_name,
)
#: The spec of each toolchain kind that has a check.
TOOLCHAIN_SPECS: Mapping[str, ToolchainSpec] = {"rust": RUST_SPEC, "go": GO_SPEC}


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

    async def copy_toolchain_file(
        self,
        job_id: UUID,
        kind: str,
        setup: ToolchainCheckSetup,
        path: str,
        max_stdout: int,
    ) -> BytesResult:
        """Read one file of the check's ``/build`` volume, as the tar that ``docker cp`` prints."""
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


def toolchain_inputs_tar(spec: ToolchainSpec, blobs: Sequence[bytes | None]) -> bytes:
    """Return the tar for the fetch container of a kind: its named files, nothing else (B5.1, B6.1).

    A file that the result commit lacks is left out, and the fetch step then fails with its own
    message (or, for a Go program with no dependency, has no ``go.sum`` to read). No other file of the
    repo can enter: this function takes no other bytes.

    Args:
        spec: The kind.
        blobs: The bytes of each file of ``spec.fetch_files`` at the result commit, in that order, or
            ``None`` for a file that is not there.

    Returns:
        The tar bytes, for ``docker cp``.
    """
    return repo_tar(
        {name: blob for name, blob in zip(spec.fetch_files, blobs, strict=True) if blob}
    )


@dataclass(frozen=True)
class ToolchainCheckResult:
    """The result that the job stores for a toolchain job (B5.3).

    Attributes:
        kind: The kind of the job, for example ``rust``.
        expected: The names of the steps that a complete check has, in order.
        steps: The steps, in order.
        image_digest: The id of the check image that ran, or ``None`` if the check did not start.
        fetch_image_digest: The id of the fetch image that ran, or ``None``.
        program_note: Why a passed check offers no program, as a code of
            :class:`~personal_agent.dev_agent.program_file.ProgramRejected` or ``unavailable``.
            ``None`` when a program is offered, and for a kind that offers none (FRE-1975).
    """

    kind: str
    expected: tuple[str, ...]
    steps: tuple[CheckStep, ...]
    image_digest: str | None
    fetch_image_digest: str | None
    program_note: str | None = None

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
        body: dict[str, object] = {
            "kind": self.kind,
            "passed": self.passed,
            "steps": [
                {"name": s.name, "passed": s.passed, "messages": list(s.messages)}
                for s in self.steps
            ],
            "image_digest": self.image_digest,
            "fetch_image_digest": self.fetch_image_digest,
        }
        if self.program_note is not None:
            body["program_note"] = self.program_note
        return body


def toolchain_check_result(
    spec: ToolchainSpec,
    setup: ToolchainCheckSetup | None,
    steps: Sequence[CheckStep],
    *,
    problem: str | None = None,
    program_note: str | None = None,
) -> ToolchainCheckResult:
    """Combine the runs of a toolchain check into the stored result.

    Args:
        spec: The kind of the check.
        setup: The image ids, or ``None`` when the check could not start.
        steps: The steps that ran.
        problem: Why the check could not start (a cap on the repo). With it, every step fails with
            this reason, and ``steps`` is ignored.
        program_note: Why a passed check offers no program (FRE-1975).

    Returns:
        The result.
    """
    if problem is not None:
        steps = [CheckStep(name, False, _clip([problem])) for name in spec.steps]
    return ToolchainCheckResult(
        kind=spec.kind,
        expected=spec.steps,
        steps=tuple(steps),
        image_digest=setup.image_id if setup is not None else None,
        fetch_image_digest=setup.fetch_image_id if setup is not None else None,
        program_note=program_note,
    )


def rust_check_result(
    setup: ToolchainCheckSetup | None,
    steps: Sequence[CheckStep],
    *,
    problem: str | None = None,
) -> ToolchainCheckResult:
    """Combine the runs of a Rust check into the stored result (see :func:`toolchain_check_result`)."""
    return toolchain_check_result(RUST_SPEC, setup, steps, problem=problem)


def go_check_result(
    setup: ToolchainCheckSetup | None,
    steps: Sequence[CheckStep],
    *,
    problem: str | None = None,
) -> ToolchainCheckResult:
    """Combine the runs of a Go check into the stored result (see :func:`toolchain_check_result`)."""
    return toolchain_check_result(GO_SPEC, setup, steps, problem=problem)
