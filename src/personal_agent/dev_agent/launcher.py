"""The launcher of a job's agent container (ADR-0159 D3; FRE-1684).

One interface, :class:`AgentLauncher`, with one implementation, :class:`DockerLauncher`, which runs
the ``docker`` CLI through the gateway's Docker socket. A move to a separate VPS (D3.5) replaces
this implementation and the base URLs, not the job logic.

Each job gets a new container and a new workspace volume. Both carry the job id as the label
``seshat.dev_job`` and the supervisor scope as ``seshat.dev_job.scope``, so removal and the orphan
sweep find them by label (D9.5) and never touch another scope's containers. The
two job credentials (D6) reach ``docker create`` through the CLI's environment only (``-e NAME``
with no value), so they never show on a command line.

FRE-1685 adds the two ends of the repo work: ``start`` can copy the gateway's clone into the
workspace before the agent runs (D8.4), and ``bundle_workspace`` runs the handoff container, which
bundles the agent's branch with no network and a read-only workspace (D8.8.2).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

import structlog

from personal_agent.dev_agent.container_spec import (
    ContainerProfile,
    agent_container_name,
    build_create_args,
)
from personal_agent.dev_agent.publish_check import CheckMode, CheckSetup
from personal_agent.dev_agent.python_check import PythonCheckSetup, PythonStepName
from personal_agent.dev_agent.save_policy import (
    EXIT_NOTHING_TO_SAVE,
    EXIT_SAVE_TOO_LARGE,
    SAVE_FAILED,
    SAVE_TOO_LARGE,
)
from personal_agent.dev_agent.toolchain_check import (
    TOOLCHAIN_SPECS,
    ToolchainCheckSetup,
)
from personal_agent.dev_agent.toolkit import (
    ToolkitAsset,
    check_toolkit_contents,
    read_toolkit_volume,
    toolkit_digest,
)
from personal_agent.exceptions import DevAgentLaunchError

if TYPE_CHECKING:
    # jobs imports git_mirror, which imports this module: the import is for the annotations only.
    from personal_agent.dev_agent.jobs import JobKind

log = structlog.get_logger(__name__)

#: The label that carries the job id on every container and volume of a job.
JOB_LABEL = "seshat.dev_job"
#: The label that names the supervisor scope. Every listing filters on it, so a test supervisor and
#: the production supervisor, which share one Docker host, never see each other's containers.
SCOPE_LABEL = "seshat.dev_job.scope"
#: The command of the agent container. The image's default command is the network probe.
OPENCODE_COMMAND: tuple[str, ...] = ("opencode", "serve", "--hostname", "0.0.0.0", "--port", "4096")
#: Each Docker CLI call ends within this time.
DOCKER_TIMEOUT_SECONDS = 60.0
#: The largest bundle or workspace tar that the gateway accepts.
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
#: The file that the handoff container writes in its output volume.
BUNDLE_FILE = "job.bundle"
#: The file that the save run of the handoff container writes (ADR-0159 A2).
SAVE_BUNDLE_FILE = "save.bundle"


class BundleTooLargeError(DevAgentLaunchError):
    """A bundle passes the size cap: the file in the tar, or the copy of it."""


@dataclass(frozen=True)
class SaveResult:
    """What the save run of the handoff container gave (ADR-0159 A2.2).

    Attributes:
        bundle: The bundle of the save commit, or ``None``.
        problem: ``save_too_large`` or ``save_failed`` when the save did not work, else ``None``.
            ``bundle`` and ``problem`` are both ``None`` when no file differs from the last commit.
    """

    bundle: bytes | None
    problem: str | None


def workspace_volume_name(job_id: UUID) -> str:
    """Return the name of a job's workspace volume.

    Args:
        job_id: The job.

    Returns:
        A Docker volume name.
    """
    return f"seshat-dev-ws-{job_id}"


def build_volume_name(job_id: UUID) -> str:
    """Return the name of a Rust or Go job's build volume (ADR-0159 Amendment 2, B2.4).

    It holds ``CARGO_HOME`` and the target folder (Rust), or ``GOPATH`` and the build cache (Go), and
    the temporary files of the agent, outside the workspace, so the handoff never reads it. A named
    volume has no size cap of its own: the size watcher enforces ``volume_caps_mb`` of the
    ``rust_agent`` or ``go_agent`` profile.

    Args:
        job_id: The job.

    Returns:
        A Docker volume name.
    """
    return f"seshat-dev-build-{job_id}"


def handoff_container_name(job_id: UUID) -> str:
    """Return the name of a job's handoff container.

    Args:
        job_id: The job.

    Returns:
        A Docker name.
    """
    return f"seshat-dev-handoff-{job_id}"


def handoff_volume_name(job_id: UUID) -> str:
    """Return the name of the output volume of a job's handoff container.

    Args:
        job_id: The job.

    Returns:
        A Docker name.
    """
    return f"seshat-dev-out-{job_id}"


def check_container_name(job_id: UUID, mode: CheckMode) -> str:
    """Return the name of one run of a job's check container.

    Args:
        job_id: The job.
        mode: The run, ``page`` or ``tests``.

    Returns:
        A Docker name.
    """
    return f"seshat-dev-check-{mode}-{job_id}"


def check_volume_names(job_id: UUID) -> dict[str, str]:
    """Return the check's input volume for each mount target (D7.3).

    Args:
        job_id: The job.

    Returns:
        ``/input/dist`` and ``/input/tests`` to their volume names.
    """
    return {
        "/input/dist": f"seshat-dev-check-dist-{job_id}",
        "/input/tests": f"seshat-dev-check-tests-{job_id}",
    }


def _check_helper_name(job_id: UUID) -> str:
    return f"seshat-dev-check-in-{job_id}"


def python_volume_names(job_id: UUID) -> dict[str, str]:
    """Return the volume of each mount target of a Python check (ADR-0159 A3.4).

    ``/input`` holds ``pyproject.toml`` and ``uv.lock`` for the fetch container. ``/env`` is the
    environment that the fetch container builds and the check containers read. ``/repo`` is the
    exported repo for the check containers.

    Args:
        job_id: The job.

    Returns:
        The mount targets ``/input``, ``/env`` and ``/repo`` to their volume names.
    """
    return {
        "/input": f"seshat-dev-pyin-{job_id}",
        "/env": f"seshat-dev-pyenv-{job_id}",
        "/repo": f"seshat-dev-pyrepo-{job_id}",
    }


def python_fetch_container_name(job_id: UUID) -> str:
    """Return the name of a job's fetch container.

    Args:
        job_id: The job.

    Returns:
        A Docker name.
    """
    return f"seshat-dev-pyfetch-{job_id}"


def python_check_container_name(job_id: UUID, step: PythonStepName) -> str:
    """Return the name of one step container of a job's Python check.

    Args:
        job_id: The job.
        step: ``import``, ``entry_points`` or ``repo_tests``.

    Returns:
        A Docker name. Each step has its own container (ADR-0159 A3.4).
    """
    return f"seshat-dev-pycheck-{step}-{job_id}"


def _python_helper_name(job_id: UUID) -> str:
    return f"seshat-dev-pyin-helper-{job_id}"


#: The command of the fetch container (``docker/dev-agent/fetch-env.py``).
PYTHON_FETCH_COMMAND: tuple[str, ...] = ("python3", "/opt/fetch/fetch-env.py")
#: The steps that run in a networkless Python check container.
PYTHON_CHECK_STEPS: tuple[PythonStepName, ...] = ("import", "entry_points", "repo_tests")


def python_check_command(step: PythonStepName) -> tuple[str, ...]:
    """Return the command of one Python check step (``docker/dev-agent/py-check.py``).

    Args:
        step: ``import``, ``entry_points`` or ``repo_tests``.

    Returns:
        The container command.
    """
    return ("python3", "/opt/check/py-check.py", step)


def toolchain_volume_names(job_id: UUID) -> dict[str, str]:
    """Return the volume of each mount target of a toolchain check (ADR-0159 Amendment 2, B2.4, B5).

    ``/input`` holds ``Cargo.lock`` for the fetch container. ``/env`` is the vendor folder that the
    fetch container builds and the check containers read. ``/repo`` is the exported repo, read-only
    in the check containers. ``/build`` holds the target folder and the temporary files, and the
    steps of one check share it.

    Args:
        job_id: The job.

    Returns:
        The mount targets ``/input``, ``/env``, ``/repo`` and ``/build`` to their volume names.
    """
    return {
        "/input": f"seshat-dev-tcin-{job_id}",
        "/env": f"seshat-dev-tcenv-{job_id}",
        "/repo": f"seshat-dev-tcrepo-{job_id}",
        "/build": f"seshat-dev-tcbuild-{job_id}",
    }


def toolchain_fetch_container_name(job_id: UUID) -> str:
    """Return the name of a job's toolchain fetch container.

    Args:
        job_id: The job.

    Returns:
        A Docker name.
    """
    return f"seshat-dev-tcfetch-{job_id}"


def toolchain_check_container_name(job_id: UUID, step: str) -> str:
    """Return the name of one step container of a job's toolchain check.

    Args:
        job_id: The job.
        step: A step of the check, for example ``build``.

    Returns:
        A Docker name. Each step has its own container (ADR-0159 B5.3).
    """
    return f"seshat-dev-tccheck-{step}-{job_id}"


def _toolchain_helper_name(job_id: UUID) -> str:
    return f"seshat-dev-tcin-helper-{job_id}"


def _toolchain_copy_helper_name(job_id: UUID) -> str:
    return f"seshat-dev-tcout-helper-{job_id}"


#: The command of the Rust fetch container (``docker/dev-agent/fetch-rust.py``).
RUST_FETCH_COMMAND: tuple[str, ...] = ("python3", "/opt/fetch/fetch-rust.py")


def rust_check_command(step: str) -> tuple[str, ...]:
    """Return the command of one Rust check step (``docker/dev-agent/rust-check.py``).

    Args:
        step: ``build``, ``run``, ``test`` or ``clippy``.

    Returns:
        The container command.
    """
    return ("python3", "/opt/check/rust-check.py", step)


#: The command of the Go fetch container (``docker/dev-agent/fetch-go.py``).
GO_FETCH_COMMAND: tuple[str, ...] = ("python3", "/opt/fetch/fetch-go.py")


def go_check_command(step: str) -> tuple[str, ...]:
    """Return the command of one Go check step (``docker/dev-agent/go-check.py``).

    Args:
        step: ``build``, ``vet``, ``run`` or ``test``.

    Returns:
        The container command.
    """
    return ("python3", "/opt/check/go-check.py", step)


def toolchain_fetch_command(kind: str) -> tuple[str, ...]:
    """Return the command of the fetch container of a toolchain kind.

    Args:
        kind: ``rust`` or ``go``.

    Returns:
        The container command.

    Raises:
        DevAgentLaunchError: If the kind has no toolchain check.
    """
    if kind == "rust":
        return RUST_FETCH_COMMAND
    if kind == "go":
        return GO_FETCH_COMMAND
    raise DevAgentLaunchError(f"the kind {kind!r} has no toolchain check yet")


def toolchain_check_command(kind: str, step: str) -> tuple[str, ...]:
    """Return the command of one check step of a toolchain kind.

    Args:
        kind: ``rust`` or ``go``.
        step: A networkless step of the kind.

    Returns:
        The container command.

    Raises:
        DevAgentLaunchError: If the kind has no toolchain check, or the step is not one of its steps.
    """
    spec = TOOLCHAIN_SPECS.get(kind)
    if spec is None:
        raise DevAgentLaunchError(f"the kind {kind!r} has no toolchain check yet")
    if step not in spec.check_steps:
        raise DevAgentLaunchError(f"{step!r} is not a step of the {kind} check")
    return rust_check_command(step) if kind == "rust" else go_check_command(step)


#: The command of the check container. The mode is the last argument.
CHECK_COMMAND: tuple[str, ...] = ("node", "/opt/check/publish-check.mjs")
#: The most output that one check run may print.
MAX_CHECK_OUTPUT = 1024 * 1024


def parse_single_file_tar(data: bytes, name: str, max_bytes: int) -> bytes:
    """Return the one regular file of a ``docker cp`` tar.

    Args:
        data: The tar bytes.
        name: The only accepted member name.
        max_bytes: The size cap of the file.

    Returns:
        The file bytes.

    Raises:
        DevAgentLaunchError: If the tar holds anything but that one regular file, or it is too
            large.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            members = tar.getmembers()
            if len(members) != 1:
                raise DevAgentLaunchError(f"expected one file in the tar, found {len(members)}")
            member = members[0]
            if member.name == name and member.isfile() and member.size > max_bytes:
                raise BundleTooLargeError(f"the tar member is over {max_bytes} bytes")
            if member.name != name or not member.isfile():
                raise DevAgentLaunchError("the tar member is not the expected regular file")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise DevAgentLaunchError("the tar member cannot be read")
            return extracted.read(max_bytes + 1)
    except tarfile.TarError as exc:
        raise DevAgentLaunchError(f"not a tar: {type(exc).__name__}") from None


@dataclass(frozen=True)
class CommandResult:
    """The result of one CLI call.

    Attributes:
        returncode: The exit status.
        stdout: Standard output.
        stderr: Standard error.
    """

    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """Runs one command with an explicit argument list, never through a shell."""

    async def __call__(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        """Run ``args`` and return its result."""
        ...


async def run_command(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = DOCKER_TIMEOUT_SECONDS,
) -> CommandResult:
    """Run a command, bounded by ``timeout_seconds``.

    Args:
        args: The argument list.
        env: The whole environment of the process, or ``None`` to inherit the gateway's.
        timeout_seconds: The longest run. A ``docker stop`` with a long grace time needs more
            than the default (FRE-1984).

    Returns:
        The result. A timeout kills the process and returns exit status 124.
    """
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=dict(env) if env is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        await _kill(proc)
        return CommandResult(124, "", f"timed out after {timeout_seconds} s")
    except BaseException:
        # A cancelled caller must not leave the CLI running: it could act after the fence ended.
        await asyncio.shield(_kill(proc))
        raise
    return CommandResult(
        proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
    )


@dataclass(frozen=True)
class BytesResult:
    """The result of one command whose output is binary.

    Attributes:
        returncode: The exit status. 124 after a timeout, 125 when the output passed its cap.
        stdout: Standard output.
        stderr: Standard error, decoded.
    """

    returncode: int
    stdout: bytes
    stderr: str


class BytesRunner(Protocol):
    """Runs one command with binary input and output, never through a shell."""

    async def __call__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float = DOCKER_TIMEOUT_SECONDS,
        max_stdout: int = 64 * 1024 * 1024,
    ) -> BytesResult:
        """Run ``args`` and return its result."""
        ...


async def run_bytes(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
    timeout: float = DOCKER_TIMEOUT_SECONDS,
    max_stdout: int = 64 * 1024 * 1024,
) -> BytesResult:
    """Run a command with binary input and output, bounded in time and in output size.

    Args:
        args: The argument list.
        env: The whole environment of the process, or ``None`` to inherit the gateway's.
        stdin: Bytes for standard input, or ``None`` for no input.
        timeout: The time limit in seconds.
        max_stdout: The most bytes of standard output to accept.

    Returns:
        The result. A timeout kills the process and returns 124. Output past ``max_stdout`` kills
        the process and returns 125 with empty output.
    """
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=dict(env) if env is not None else None,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def feed() -> None:
        if stdin is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
        except BrokenPipeError, ConnectionResetError:
            pass
        finally:
            proc.stdin.close()

    async def read_out() -> bytes | None:
        out = await _read_capped(proc.stdout, max_stdout, keep_past_cap=False)
        if out is None:
            # Past the cap: kill now. The child would block on the full pipe, and stderr would
            # never close (code review finding 1).
            await _kill(proc)
        return out

    async def body() -> tuple[bytes | None, bytes]:
        _, out, err = await asyncio.gather(
            feed(),
            read_out(),
            _read_capped(proc.stderr, 65536, keep_past_cap=True),
        )
        if out is not None:
            await proc.wait()
        return out, err or b""

    try:
        out, err = await asyncio.wait_for(body(), timeout=timeout)
    except TimeoutError:
        await _kill(proc)
        return BytesResult(124, b"", f"timed out after {timeout} s")
    except BaseException:
        await asyncio.shield(_kill(proc))
        raise
    if out is None:
        await _kill(proc)
        return BytesResult(125, b"", f"output passed {max_stdout} bytes")
    return BytesResult(proc.returncode or 0, out, err.decode(errors="replace"))


async def _read_capped(
    stream: asyncio.StreamReader | None, cap: int, *, keep_past_cap: bool
) -> bytes | None:
    """Read a stream to its end, and keep at most ``cap`` bytes.

    Args:
        stream: The stream, or ``None`` when the process has no such pipe.
        cap: The most bytes to keep.
        keep_past_cap: Past the cap, keep reading and drop the rest (``True``), or stop and return
            ``None`` (``False``).

    Returns:
        The bytes, or ``None`` when the cap was passed and ``keep_past_cap`` is false.
    """
    if stream is None:
        return b""
    chunks: list[bytes] = []
    size = 0
    while chunk := await stream.read(65536):
        if size + len(chunk) > cap:
            if not keep_past_cap:
                return None
            chunk = chunk[: max(cap - size, 0)]
        size += len(chunk)
        chunks.append(chunk)
    return b"".join(chunks)


async def _kill(proc: asyncio.subprocess.Process) -> None:
    """Kill a child process, if it still runs, and reap it."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    await proc.wait()


class AgentLauncher(Protocol):
    """Starts, stops and removes a job's containers."""

    async def start(
        self,
        job_id: UUID,
        *,
        job_token: str,
        server_password: str,
        workspace: bytes | None = None,
        kind: JobKind = "page",
    ) -> None:
        """Start the job's agent container with a new workspace volume.

        ``workspace`` is a tar that is copied into the volume before the container starts. ``kind``
        picks the profile: a ``rust`` job runs in the ``rust_agent`` profile and a ``go`` job in the
        ``go_agent`` profile, each with a build volume.
        """
        ...

    async def stop(self, job_id: UUID) -> None:
        """Stop the job's agent container. Its workspace volume stays for the handoff."""
        ...

    async def remove(self, job_id: UUID) -> None:
        """Remove every container and volume of the job, then verify that none remains."""
        ...

    async def labelled_job_ids(self) -> set[UUID]:
        """Return the job ids on every container and volume that carries the job label."""
        ...

    async def bundle_workspace(self, job_id: UUID, branch: str) -> bytes:
        """Run the handoff container on the stopped job's workspace. Return the bundle bytes."""
        ...

    async def save_workspace(self, job_id: UUID, branch: str) -> SaveResult:
        """Run the save step of the handoff container. A failure is a result, not a raise."""
        ...

    async def workspace_exists(self, job_id: UUID) -> bool:
        """Return whether the job's workspace volume still exists."""
        ...


class DockerLauncher:
    """The local Docker implementation of :class:`AgentLauncher`."""

    def __init__(
        self,
        profile: ContainerProfile,
        *,
        network_name: str,
        toolkit_volume: str,
        toolkit_assets: Sequence[ToolkitAsset],
        scope: str,
        handoff_profile: ContainerProfile | None = None,
        check_profile: ContainerProfile | None = None,
        python_check_profile: ContainerProfile | None = None,
        fetch_profile: ContainerProfile | None = None,
        fetch_network_name: str | None = None,
        rust_check_profile: ContainerProfile | None = None,
        rust_fetch_profile: ContainerProfile | None = None,
        rust_agent_profile: ContainerProfile | None = None,
        go_agent_profile: ContainerProfile | None = None,
        go_check_profile: ContainerProfile | None = None,
        go_fetch_profile: ContainerProfile | None = None,
        runner: CommandRunner = run_command,
        bytes_runner: BytesRunner | None = None,
    ) -> None:
        """Create the launcher.

        Args:
            profile: The ``agent`` profile of ``container_profiles.yaml``.
            network_name: The real name of the ``dev-agent`` network (project-prefixed).
            toolkit_volume: The named volume that holds the pinned toolkit. It must exist.
            toolkit_assets: The pins that the volume's files must match before each job (FRE-1751).
            scope: The supervisor scope, put on every container and volume and used in every listing.
            handoff_profile: The ``handoff`` profile. Required for :meth:`bundle_workspace`.
            check_profile: The ``check`` profile. Required for the publish check (FRE-1686).
            python_check_profile: The ``python_check`` profile. Required for the check of a
                Python job (ADR-0159 A3.4, FRE-1827).
            fetch_profile: The ``fetch`` profile. Required for the check of a Python job.
            fetch_network_name: The real name of the ``dev-fetch`` network (project-prefixed).
                Required for the check of a Python job and of a Rust job.
            rust_check_profile: The ``rust_check`` profile. Required for the check of a Rust job
                (ADR-0159 Amendment 2, B5.3, FRE-1965).
            rust_fetch_profile: The ``rust_fetch`` profile. Required for the check of a Rust job.
            rust_agent_profile: The ``rust_agent`` profile. Required to start a Rust job
                (ADR-0159 Amendment 2, B3, FRE-1966).
            go_agent_profile: The ``go_agent`` profile. Required to start a Go job
                (ADR-0159 Amendment 2, B3; FRE-1968).
            go_check_profile: The ``go_check`` profile. Required for the check of a Go job
                (ADR-0159 Amendment 2, B6.3, FRE-1967).
            go_fetch_profile: The ``go_fetch`` profile. Required for the check of a Go job.
            runner: Runs the ``docker`` CLI. Tests pass a fake.
            bytes_runner: Runs the ``docker`` CLI with binary input or output. Defaults to
                :func:`run_bytes`.
        """
        self._profile = profile
        self._network = network_name
        self._toolkit = toolkit_volume
        self._toolkit_assets = tuple(toolkit_assets)
        self._scope = scope
        self._handoff = handoff_profile
        self._check = check_profile
        self._python_check = python_check_profile
        self._fetch = fetch_profile
        self._fetch_network = fetch_network_name
        self._rust_check = rust_check_profile
        self._rust_fetch = rust_fetch_profile
        self._rust_agent = rust_agent_profile
        self._go_agent = go_agent_profile
        self._go_check = go_check_profile
        self._go_fetch = go_fetch_profile
        self._run = runner
        self._run_bytes: BytesRunner = bytes_runner or run_bytes

    async def _docker(self, *args: str, env: Mapping[str, str] | None = None) -> CommandResult:
        return await self._run(["docker", *args], env=env)

    async def _require(self, what: str, *args: str, env: Mapping[str, str] | None = None) -> str:
        result = await self._docker(*args, env=env)
        if result.returncode != 0:
            raise DevAgentLaunchError(
                f"{what} failed ({result.returncode}): {result.stderr.strip()[:500]}"
            )
        return result.stdout

    async def _bytes(
        self, what: str, *args: str, stdin: bytes | None = None, timeout: float, max_stdout: int
    ) -> bytes:
        result = await self._run_bytes(
            ["docker", *args], stdin=stdin, timeout=timeout, max_stdout=max_stdout
        )
        if result.returncode != 0:
            raise DevAgentLaunchError(
                f"{what} failed ({result.returncode}): {result.stderr.strip()[-500:]}"
            )
        return result.stdout

    async def _verify_toolkit(self) -> str:
        """Check the toolkit volume against the pins, and return its digest."""
        # Never create the toolkit volume here: Docker would create an empty one, and a missing
        # toolkit would look like a present one.
        await self._require("toolkit volume check", "volume", "inspect", self._toolkit)
        # The volume is checked by its bytes before every job and every check: a half-copied or
        # edited volume must not reach an agent or a check (FRE-1751).
        check_toolkit_contents(
            self._toolkit_assets,
            await read_toolkit_volume(self._toolkit, self._profile.image, self._run),
        )
        return toolkit_digest(self._toolkit_assets)

    async def start(
        self,
        job_id: UUID,
        *,
        job_token: str,
        server_password: str,
        workspace: bytes | None = None,
        kind: JobKind = "page",
    ) -> None:
        """Start the job's agent container (D3.1–D3.3).

        Args:
            job_id: The job.
            job_token: The job token (D6). It reaches the container through the CLI environment.
            server_password: The new OpenCode server password (D6).
            workspace: A tar of the gateway's clone (D8.4). ``docker cp -a`` copies it into the
                new workspace volume, with the tar's owners, before the container starts.
            kind: The kind of the job. A ``rust`` job runs in the ``rust_agent`` profile and a ``go``
                job in the ``go_agent`` profile: each has its own image, a build volume at ``/build``
                and no toolkit. Any other kind runs in the ``agent`` profile.

        Raises:
            DevAgentLaunchError: If the toolkit volume is missing, a ``rust`` or ``go`` job has no
                profile for its kind, or a Docker call fails.
            DevAgentToolkitError: If a file of the toolkit volume is missing, changed or extra.
        """
        volume = workspace_volume_name(job_id)
        volumes = {"/workspace": volume}
        if kind in ("rust", "go"):
            chosen = self._rust_agent if kind == "rust" else self._go_agent
            if chosen is None:
                raise DevAgentLaunchError(f"the launcher has no {kind}_agent profile")
            profile = chosen
            volumes["/build"] = build_volume_name(job_id)
        else:
            # The toolkit is mounted in the agent profile only. A Rust or Go job does not mount it.
            await self._verify_toolkit()
            profile = self._profile
            volumes["/srv/artifact-lib"] = self._toolkit
        for created in (volume, volumes.get("/build")):
            if created is None:
                continue
            await self._require(
                "workspace volume create",
                "volume",
                "create",
                "--label",
                f"{JOB_LABEL}={job_id}",
                "--label",
                f"{SCOPE_LABEL}={self._scope}",
                created,
            )
        name = agent_container_name(job_id)
        args = build_create_args(
            profile,
            name=name,
            network_name=self._network,
            labels={JOB_LABEL: str(job_id), SCOPE_LABEL: self._scope, f"{JOB_LABEL}.kind": "agent"},
            volumes=volumes,
        )
        env = dict(os.environ)
        env["SESHAT_JOB_TOKEN"] = job_token
        env["OPENCODE_SERVER_PASSWORD"] = server_password
        await self._require("docker create", *args[1:], *OPENCODE_COMMAND, env=env)
        if workspace is not None:
            await self._bytes(
                "workspace copy",
                "cp", "-a", "-", f"{name}:/workspace",
                stdin=workspace, timeout=DOCKER_TIMEOUT_SECONDS, max_stdout=65536,
            )  # fmt: skip
        await self._require("docker start", "start", name)
        log.info("dev_agent_container_started", job_id=str(job_id), container=name, trace_id=None)

    async def stop(self, job_id: UUID) -> None:
        """Stop the agent container, if it exists.

        Args:
            job_id: The job.

        Raises:
            DevAgentLaunchError: If ``docker stop`` fails for a container that exists.
        """
        result = await self._docker("stop", "-t", "10", agent_container_name(job_id))
        if result.returncode != 0 and "No such container" not in result.stderr:
            raise DevAgentLaunchError(f"docker stop failed: {result.stderr.strip()[:500]}")

    def _filters(self, label: str) -> list[str]:
        """Return ``--filter`` options for ``label`` within this scope. Docker ANDs them."""
        return ["--filter", f"label={label}", "--filter", f"label={SCOPE_LABEL}={self._scope}"]

    async def _listed(self, kind: str, label_filter: str) -> list[str]:
        if kind == "container":
            out = await self._require("container list", "ps", "-aq", *self._filters(label_filter))
        else:
            out = await self._require(
                "volume list", "volume", "ls", "-q", *self._filters(label_filter)
            )
        return [line for line in out.split() if line]

    async def remove(self, job_id: UUID) -> None:
        """Remove every container and volume of the job, and verify that none remains (D3.4).

        Args:
            job_id: The job.

        Raises:
            DevAgentLaunchError: If a Docker call fails, or a container or volume remains.
        """
        label = f"{JOB_LABEL}={job_id}"
        containers = await self._listed("container", label)
        if containers:
            await self._require("container remove", "rm", "-f", *containers)
        volumes = await self._listed("volume", label)
        if volumes:
            await self._require("volume remove", "volume", "rm", "-f", *volumes)
        left = await self._listed("container", label) + await self._listed("volume", label)
        if left:
            raise DevAgentLaunchError(f"job {job_id} still has {left} after removal")
        log.info(
            "dev_agent_job_removed",
            job_id=str(job_id),
            containers=len(containers),
            volumes=len(volumes),
            trace_id=None,
        )

    async def labelled_job_ids(self) -> set[UUID]:
        """Return the job ids on every labelled container and volume of this scope.

        Returns:
            The ids. A label value that is not a UUID is skipped.
        """
        template = '{{.Label "' + JOB_LABEL + '"}}'
        filters = self._filters(JOB_LABEL)
        containers = await self._require(
            "container list", "ps", "-a", *filters, "--format", template
        )
        volumes = await self._require("volume list", "volume", "ls", *filters, "--format", template)
        found: set[UUID] = set()
        for value in (containers + "\n" + volumes).split():
            try:
                found.add(UUID(value))
            except ValueError:
                continue
        return found

    async def bundle_workspace(self, job_id: UUID, branch: str) -> bytes:
        """Run the handoff container on the job's workspace and return the bundle (D8.8.2).

        The container has the ``handoff`` profile: no network, the workspace read-only, and an
        output volume of its own. Its command is the branch. The gateway reads the bundle with
        ``docker cp`` and accepts one regular file of at most :data:`MAX_BUNDLE_BYTES`. The
        container and its output volume are removed after, and they carry the job labels, so the
        end-state cleanup also finds them.

        Args:
            job_id: The job. Its agent container must be stopped.
            branch: The job branch, ``job/<job id>``.

        Returns:
            The bundle bytes.

        Raises:
            DevAgentLaunchError: If the handoff profile is not set, the container fails or passes
                its time limit, or the output is not one bundle file.
        """
        _, bundle = await self._handoff_run(job_id, [branch], BUNDLE_FILE, accepted=(0,))
        if bundle is None:
            raise DevAgentLaunchError("the handoff run gave no bundle")
        log.info("dev_agent_handoff_bundled", job_id=str(job_id), bytes=len(bundle), trace_id=None)
        return bundle

    async def save_workspace(self, job_id: UUID, branch: str) -> SaveResult:
        """Run the save step of the handoff on the job's workspace (ADR-0159 A2.2).

        This is a second container run, after :meth:`bundle_workspace` returned. The agent's
        commits are in the gateway's hands before this run starts, so a failure here, or a run
        that passes the time limit, costs nothing that was committed.

        Args:
            job_id: The job. Its agent container must be stopped.
            branch: The job branch, ``job/<job id>``.

        Returns:
            The bundle of the save commit. ``problem`` is ``save_too_large`` or ``save_failed``
            when the run did not give one. A run with nothing to save gives neither.
        """
        try:
            code, bundle = await self._handoff_run(
                job_id,
                ["--save", branch],
                SAVE_BUNDLE_FILE,
                accepted=(0, EXIT_NOTHING_TO_SAVE, EXIT_SAVE_TOO_LARGE),
            )
        except BundleTooLargeError:
            return SaveResult(None, SAVE_TOO_LARGE)
        except DevAgentLaunchError as exc:
            log.warning(
                "dev_agent_save_failed",
                job_id=str(job_id),
                error=str(exc)[:300],
                trace_id=None,
            )
            return SaveResult(None, SAVE_FAILED)
        if code == EXIT_SAVE_TOO_LARGE:
            return SaveResult(None, SAVE_TOO_LARGE)
        if code == EXIT_NOTHING_TO_SAVE:
            return SaveResult(None, None)
        log.info(
            "dev_agent_save_bundled",
            job_id=str(job_id),
            bytes=len(bundle or b""),
            trace_id=None,
        )
        return SaveResult(bundle, None)

    async def _handoff_run(
        self, job_id: UUID, command: Sequence[str], file: str, *, accepted: Sequence[int]
    ) -> tuple[int, bytes | None]:
        """Run one handoff container, and read ``file`` from its output volume after an exit 0.

        Args:
            job_id: The job.
            command: The container's arguments.
            file: The file in ``/out`` to copy out after an exit status of 0.
            accepted: The exit statuses that are not a failure.

        Returns:
            The exit status, and the file bytes after an exit status of 0.

        Raises:
            DevAgentLaunchError: If the profile is not set, a Docker call fails, the run passes
                its time limit or exits with another status, or the copy is not one file.
            BundleTooLargeError: If the file passes :data:`MAX_BUNDLE_BYTES`.
        """
        if self._handoff is None:
            raise DevAgentLaunchError("the launcher has no handoff profile")
        name = handoff_container_name(job_id)
        out = handoff_volume_name(job_id)
        labels = self._job_labels(job_id, "handoff")
        await self._docker("rm", "-f", name)
        # A volume left by a gateway kill holds the files of an earlier run. Start from an empty one.
        await self._docker("volume", "rm", "-f", out)
        try:
            await self._require(
                "handoff volume create",
                "volume", "create",
                "--label", f"{JOB_LABEL}={job_id}", "--label", f"{SCOPE_LABEL}={self._scope}",
                out,
            )  # fmt: skip
            args = build_create_args(
                self._handoff,
                name=name,
                network_name="none",
                labels=labels,
                volumes={"/workspace": workspace_volume_name(job_id), "/out": out},
            )
            await self._require("handoff create", *args[1:], *command)
            run = await self._run_bytes(
                ["docker", "start", "-a", name],
                timeout=float(self._handoff.wall_clock_seconds),
                max_stdout=65536,
            )
            if run.returncode not in accepted:
                raise DevAgentLaunchError(
                    f"handoff run failed ({run.returncode}): {run.stderr.strip()[-500:]}"
                )
            if run.returncode != 0:
                return run.returncode, None
            copied = await self._run_bytes(
                ["docker", "cp", f"{name}:/out/{file}", "-"],
                timeout=DOCKER_TIMEOUT_SECONDS,
                max_stdout=MAX_BUNDLE_BYTES + 65536,
            )
            if copied.returncode == 125:
                raise BundleTooLargeError(f"the {file} copy passed the size cap")
            if copied.returncode != 0:
                raise DevAgentLaunchError(
                    f"bundle copy failed ({copied.returncode}): {copied.stderr.strip()[-500:]}"
                )
            data = parse_single_file_tar(copied.stdout, file, MAX_BUNDLE_BYTES)
        finally:
            await self._docker("rm", "-f", name)
            await self._docker("volume", "rm", "-f", out)
        return 0, data

    async def workspace_exists(self, job_id: UUID) -> bool:
        """Return whether the job's workspace volume exists (ADR-0159 D9.6, A2.6).

        Args:
            job_id: The job.

        Returns:
            ``True`` when Docker still holds the volume.

        Raises:
            DevAgentLaunchError: If Docker fails for another reason than a missing volume.
        """
        result = await self._docker("volume", "inspect", workspace_volume_name(job_id))
        if result.returncode == 0:
            return True
        if "No such volume" in result.stderr:
            return False
        raise DevAgentLaunchError(f"workspace volume inspect failed: {result.stderr.strip()[:300]}")

    def _check_profile(self) -> ContainerProfile:
        if self._check is None:
            raise DevAgentLaunchError("the launcher has no check profile")
        return self._check

    def _job_labels(self, job_id: UUID, kind: str) -> dict[str, str]:
        return {JOB_LABEL: str(job_id), SCOPE_LABEL: self._scope, f"{JOB_LABEL}.kind": kind}

    async def prepare_check(self, job_id: UUID, inputs: bytes) -> CheckSetup:
        """Check the toolkit, resolve the check image, and fill the input volumes (D7.3).

        The two input volumes carry the job labels. A helper container that never starts (no
        network) mounts them read-write and receives ``inputs`` with ``docker cp``. The check
        containers mount them read-only.

        Args:
            job_id: The job.
            inputs: The tar of :func:`~personal_agent.dev_agent.publish_check.check_inputs_tar`.

        Returns:
            The image id and the toolkit digest.

        Raises:
            DevAgentLaunchError: If the profile is not set or a Docker call fails.
            DevAgentToolkitError: If the toolkit volume differs from the pins.
        """
        profile = self._check_profile()
        digest = await self._verify_toolkit()
        image_id = (
            await self._require(
                "check image inspect", "image", "inspect", "--format", "{{.Id}}", profile.image
            )
        ).strip()
        for volume in check_volume_names(job_id).values():
            await self._require(
                "check volume create",
                "volume", "create",
                "--label", f"{JOB_LABEL}={job_id}", "--label", f"{SCOPE_LABEL}={self._scope}",
                volume,
            )  # fmt: skip
        helper = _check_helper_name(job_id)
        mounts: list[str] = []
        for target, volume in check_volume_names(job_id).items():
            mounts += ["-v", f"{volume}:{target}"]
        labels: list[str] = []
        for key, value in self._job_labels(job_id, "check-input").items():
            labels += ["--label", f"{key}={value}"]
        # A helper left by an earlier attempt would block the name.
        await self._docker("rm", "-f", helper)
        try:
            await self._require(
                "check input container create",
                "create", "--name", helper, "--network", "none", *labels, *mounts, image_id,
            )  # fmt: skip
            await self._bytes(
                "check input copy",
                "cp", "-", f"{helper}:/input",
                stdin=inputs, timeout=DOCKER_TIMEOUT_SECONDS, max_stdout=65536,
            )  # fmt: skip
        finally:
            await asyncio.shield(self._docker("rm", "-f", helper))
        return CheckSetup(image_id=image_id, toolkit_digest=digest)

    async def run_check(
        self, job_id: UUID, setup: CheckSetup, mode: CheckMode, timeout: float
    ) -> BytesResult:
        """Run one check container to its end, then remove it (D7.3, D7.4).

        The container has the ``check`` profile and starts from the image id of ``setup``. Its
        removal is shielded, so a cancelled caller still removes it.

        Args:
            job_id: The job. :meth:`prepare_check` ran for it.
            setup: What :meth:`prepare_check` returned.
            mode: The run, ``page`` or ``tests``.
            timeout: The time limit of the run. A timeout returns exit status 124.

        Returns:
            The output of the run. A nonzero exit is returned, not raised.

        Raises:
            DevAgentLaunchError: If the profile is not set, the container cannot be created, or
                Docker cannot start it.
        """
        profile = self._check_profile().model_copy(update={"image": setup.image_id})
        name = check_container_name(job_id, mode)
        await self._docker("rm", "-f", name)
        try:
            args = build_create_args(
                profile,
                name=name,
                network_name="none",
                labels=self._job_labels(job_id, "check"),
                volumes={**check_volume_names(job_id), "/srv/artifact-lib": self._toolkit},
            )
            await self._require("check create", *args[1:], *CHECK_COMMAND, mode)
            result = await self._run_bytes(
                ["docker", "start", "-a", name], timeout=timeout, max_stdout=MAX_CHECK_OUTPUT
            )
        finally:
            await asyncio.shield(self._docker("rm", "-f", name))
        if result.returncode == 125 and not result.stderr.startswith("output passed"):
            # Docker's own start error, not an exit of the check: the page was not judged.
            raise DevAgentLaunchError(f"check start failed: {result.stderr.strip()[-300:]}")
        log.info(
            "dev_agent_check_run",
            job_id=str(job_id),
            mode=mode,
            returncode=result.returncode,
            trace_id=None,
        )
        return result

    async def remove_check(self, job_id: UUID) -> None:
        """Remove the check containers and the input volumes of the job.

        Args:
            job_id: The job.

        Raises:
            DevAgentLaunchError: If a volume cannot be removed.
        """
        names = [check_container_name(job_id, m) for m in ("page", "tests")]
        await self._docker("rm", "-f", *names, _check_helper_name(job_id))
        for volume in check_volume_names(job_id).values():
            result = await self._docker("volume", "rm", "-f", volume)
            if result.returncode != 0:
                raise DevAgentLaunchError(
                    f"check volume remove failed: {result.stderr.strip()[:300]}"
                )

    # ---- The check of a Python job (ADR-0159 A3.4, A4.2; FRE-1827) --------------------------------

    def _python_profiles(self) -> tuple[ContainerProfile, ContainerProfile, str]:
        if self._python_check is None or self._fetch is None or self._fetch_network is None:
            raise DevAgentLaunchError("the launcher has no python check or fetch profile")
        return self._python_check, self._fetch, self._fetch_network

    async def prepare_python_check(
        self, job_id: UUID, fetch_inputs: bytes, repo: bytes
    ) -> PythonCheckSetup:
        """Resolve both image ids, and fill the input volumes of a Python check (A3.4).

        The volumes carry the job labels. A helper container that never starts (no network)
        mounts the two input volumes and receives the two tars with ``docker cp``. The fetch
        container later mounts ``/input`` read-only and builds ``/env``. The check containers
        mount ``/env`` and ``/repo`` read-only. No toolkit is involved.

        Args:
            job_id: The job.
            fetch_inputs: The tar of ``pyproject.toml`` and ``uv.lock``, for ``/input``.
            repo: The tar of the exported repo, for ``/repo``.

        Returns:
            The ids of the check image and the fetch image.

        Raises:
            DevAgentLaunchError: If a profile is not set or a Docker call fails.
        """
        check, fetch, _ = self._python_profiles()
        ids: list[str] = []
        for image in (check.image, fetch.image):
            ids.append(
                (
                    await self._require(
                        "python check image inspect",
                        "image",
                        "inspect",
                        "--format",
                        "{{.Id}}",
                        image,
                    )
                ).strip()
            )
        # A resumed check starts clean: a volume of an earlier attempt could hold stale files.
        await self._remove_python_resources(job_id)
        volumes = python_volume_names(job_id)
        for volume in volumes.values():
            await self._require(
                "python check volume create",
                "volume", "create",
                "--label", f"{JOB_LABEL}={job_id}", "--label", f"{SCOPE_LABEL}={self._scope}",
                volume,
            )  # fmt: skip
        helper = _python_helper_name(job_id)
        labels: list[str] = []
        for key, value in self._job_labels(job_id, "check-input").items():
            labels += ["--label", f"{key}={value}"]
        mounts = ["-v", f"{volumes['/input']}:/input", "-v", f"{volumes['/repo']}:/repo"]
        await self._docker("rm", "-f", helper)
        try:
            await self._require(
                "python check input container create",
                "create", "--name", helper, "--network", "none", *labels, *mounts, ids[0],
            )  # fmt: skip
            for target, data in (("/input", fetch_inputs), ("/repo", repo)):
                await self._bytes(
                    "python check input copy",
                    "cp", "-", f"{helper}:{target}",
                    stdin=data, timeout=DOCKER_TIMEOUT_SECONDS, max_stdout=65536,
                )  # fmt: skip
        finally:
            await asyncio.shield(self._docker("rm", "-f", helper))
        return PythonCheckSetup(image_id=ids[0], fetch_image_id=ids[1])

    async def _start_to_end(self, name: str, what: str, timeout: float) -> BytesResult:
        """Start a created container, wait for its end, and remove it (the removal is shielded)."""
        try:
            result = await self._run_bytes(
                ["docker", "start", "-a", name], timeout=timeout, max_stdout=MAX_CHECK_OUTPUT
            )
        finally:
            await asyncio.shield(self._docker("rm", "-f", name))
        if result.returncode == 125 and not result.stderr.startswith("output passed"):
            # Docker's own start error, not an exit of the step: the repo was not judged.
            raise DevAgentLaunchError(f"{what} start failed: {result.stderr.strip()[-300:]}")
        return result

    async def run_python_fetch(
        self, job_id: UUID, setup: PythonCheckSetup, timeout: float
    ) -> BytesResult:
        """Run the fetch container to its end, then remove it (A3.4, A4.2).

        The container has the ``fetch`` profile and starts from the fetch image id of ``setup``.
        It is on the ``dev-fetch`` network and mounts ``/input`` read-only and ``/env``.

        Args:
            job_id: The job. :meth:`prepare_python_check` ran for it.
            setup: What :meth:`prepare_python_check` returned.
            timeout: The time limit of the run. A timeout returns exit status 124.

        Returns:
            The output of the run. A nonzero exit is returned, not raised.

        Raises:
            DevAgentLaunchError: If the profiles are not set, the container cannot be created, or
                Docker cannot start it.
        """
        _, fetch, network = self._python_profiles()
        profile = fetch.model_copy(update={"image": setup.fetch_image_id})
        name = python_fetch_container_name(job_id)
        await self._docker("rm", "-f", name)
        try:
            args = build_create_args(
                profile,
                name=name,
                network_name=network,
                labels=self._job_labels(job_id, "python-fetch"),
                volumes=python_volume_names(job_id),
            )
            await self._require("python fetch create", *args[1:], *PYTHON_FETCH_COMMAND)
        except BaseException:
            await asyncio.shield(self._docker("rm", "-f", name))
            raise
        result = await self._start_to_end(name, "python fetch", timeout)
        log.info(
            "dev_agent_python_fetch_run",
            job_id=str(job_id),
            returncode=result.returncode,
            trace_id=None,
        )
        return result

    async def run_python_step(
        self, job_id: UUID, setup: PythonCheckSetup, step: PythonStepName, timeout: float
    ) -> BytesResult:
        """Run one step of the Python check in its own container, then remove it (A3.4).

        The container has the ``python_check`` profile: no network, ``/env`` and ``/repo``
        read-only, and the check image id of ``setup``. The exit status decides the step.

        Args:
            job_id: The job. The fetch ran for it.
            setup: What :meth:`prepare_python_check` returned.
            step: ``import``, ``entry_points`` or ``repo_tests``.
            timeout: The time limit of the run. A timeout returns exit status 124.

        Returns:
            The output of the run. A nonzero exit is returned, not raised.

        Raises:
            DevAgentLaunchError: If the profile is not set, the container cannot be created, or
                Docker cannot start it.
        """
        check, _, _ = self._python_profiles()
        profile = check.model_copy(update={"image": setup.image_id})
        name = python_check_container_name(job_id, step)
        await self._docker("rm", "-f", name)
        try:
            args = build_create_args(
                profile,
                name=name,
                network_name="none",
                labels=self._job_labels(job_id, "python-check"),
                volumes=python_volume_names(job_id),
            )
            await self._require("python check create", *args[1:], *python_check_command(step))
        except BaseException:
            await asyncio.shield(self._docker("rm", "-f", name))
            raise
        result = await self._start_to_end(name, "python check", timeout)
        log.info(
            "dev_agent_python_check_run",
            job_id=str(job_id),
            step=step,
            returncode=result.returncode,
            trace_id=None,
        )
        return result

    async def remove_python_check(self, job_id: UUID) -> None:
        """Remove the Python check containers and volumes of the job.

        Args:
            job_id: The job.

        Raises:
            DevAgentLaunchError: If a volume cannot be removed.
        """
        await self._remove_python_resources(job_id)

    async def _remove_python_resources(self, job_id: UUID) -> None:
        names = [
            python_fetch_container_name(job_id),
            *(python_check_container_name(job_id, step) for step in PYTHON_CHECK_STEPS),
            _python_helper_name(job_id),
        ]
        await self._docker("rm", "-f", *names)
        for volume in python_volume_names(job_id).values():
            result = await self._docker("volume", "rm", "-f", volume)
            if result.returncode != 0:
                raise DevAgentLaunchError(
                    f"python check volume remove failed: {result.stderr.strip()[:300]}"
                )

    # ---- The check of a toolchain job (ADR-0159 Amendment 2, B5; FRE-1965) ------------------------

    def _toolchain_profiles(self, kind: str) -> tuple[ContainerProfile, ContainerProfile, str]:
        """Return the check profile, the fetch profile and the fetch network of a kind."""
        if kind == "rust":
            check, fetch = self._rust_check, self._rust_fetch
        elif kind == "go":
            check, fetch = self._go_check, self._go_fetch
        else:
            raise DevAgentLaunchError(f"the kind {kind!r} has no toolchain check yet")
        if check is None or fetch is None or self._fetch_network is None:
            raise DevAgentLaunchError(
                f"the launcher has no {kind} check, {kind} fetch or fetch network"
            )
        return check, fetch, self._fetch_network

    async def prepare_toolchain_check(
        self, job_id: UUID, kind: str, fetch_inputs: bytes, repo: bytes
    ) -> ToolchainCheckSetup:
        """Resolve both image ids, and fill the input volumes of a toolchain check (B5).

        The volumes carry the job labels. A helper container that never starts (no network) mounts
        the two input volumes and receives the two tars with ``docker cp``. The fetch container later
        mounts ``/input`` read-only and builds ``/env``. The check containers mount ``/env`` and
        ``/repo`` read-only and share ``/build``. No toolkit is involved.

        Args:
            job_id: The job.
            kind: The kind of the job, for example ``rust``.
            fetch_inputs: The tar of ``Cargo.lock``, for ``/input``.
            repo: The tar of the exported repo, for ``/repo``.

        Returns:
            The ids of the check image and the fetch image.

        Raises:
            DevAgentLaunchError: If a profile is not set or a Docker call fails.
        """
        check, fetch, _ = self._toolchain_profiles(kind)
        ids: list[str] = []
        for image in (check.image, fetch.image):
            ids.append(
                (
                    await self._require(
                        "toolchain check image inspect",
                        "image", "inspect", "--format", "{{.Id}}", image,
                    )
                ).strip()
            )  # fmt: skip
        # A resumed check starts clean: a volume of an earlier attempt could hold stale files.
        await self._remove_toolchain_resources(job_id)
        volumes = toolchain_volume_names(job_id)
        for volume in volumes.values():
            await self._require(
                "toolchain check volume create",
                "volume", "create",
                "--label", f"{JOB_LABEL}={job_id}", "--label", f"{SCOPE_LABEL}={self._scope}",
                volume,
            )  # fmt: skip
        helper = _toolchain_helper_name(job_id)
        labels: list[str] = []
        for key, value in self._job_labels(job_id, "toolchain-check-input").items():
            labels += ["--label", f"{key}={value}"]
        mounts = ["-v", f"{volumes['/input']}:/input", "-v", f"{volumes['/repo']}:/repo"]
        await self._docker("rm", "-f", helper)
        try:
            await self._require(
                "toolchain check input container create",
                "create", "--name", helper, "--network", "none", *labels, *mounts, ids[0],
            )  # fmt: skip
            for target, data in (("/input", fetch_inputs), ("/repo", repo)):
                await self._bytes(
                    "toolchain check input copy",
                    "cp", "-", f"{helper}:{target}",
                    stdin=data, timeout=DOCKER_TIMEOUT_SECONDS, max_stdout=65536,
                )  # fmt: skip
        finally:
            await asyncio.shield(self._docker("rm", "-f", helper))
        return ToolchainCheckSetup(image_id=ids[0], fetch_image_id=ids[1])

    async def run_toolchain_fetch(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, timeout: float
    ) -> BytesResult:
        """Run the fetch container of a toolchain check to its end, then remove it (B5.2).

        The container has the fetch profile of the kind and starts from the fetch image id of
        ``setup``. It is on the ``dev-fetch`` network and mounts ``/input`` read-only and ``/env``.

        Args:
            job_id: The job. :meth:`prepare_toolchain_check` ran for it.
            kind: The kind of the job.
            setup: What :meth:`prepare_toolchain_check` returned.
            timeout: The time limit of the run. A timeout returns exit status 124.

        Returns:
            The output of the run. A nonzero exit is returned, not raised.

        Raises:
            DevAgentLaunchError: If the profiles are not set, the container cannot be created, or
                Docker cannot start it.
        """
        _, fetch, network = self._toolchain_profiles(kind)
        profile = fetch.model_copy(update={"image": setup.fetch_image_id})
        name = toolchain_fetch_container_name(job_id)
        await self._docker("rm", "-f", name)
        try:
            args = build_create_args(
                profile,
                name=name,
                network_name=network,
                labels=self._job_labels(job_id, "toolchain-fetch"),
                volumes=toolchain_volume_names(job_id),
            )
            await self._require("toolchain fetch create", *args[1:], *toolchain_fetch_command(kind))
        except BaseException:
            await asyncio.shield(self._docker("rm", "-f", name))
            raise
        result = await self._start_to_end(name, "toolchain fetch", timeout)
        log.info(
            "dev_agent_toolchain_fetch_run",
            job_id=str(job_id),
            kind=kind,
            returncode=result.returncode,
            trace_id=None,
        )
        return result

    async def run_toolchain_step(
        self, job_id: UUID, kind: str, setup: ToolchainCheckSetup, step: str, timeout: float
    ) -> BytesResult:
        """Run one step of a toolchain check in its own container, then remove it (B5.3).

        The container has the check profile of the kind: no network, ``/env`` and ``/repo``
        read-only, ``/build`` writable, and the check image id of ``setup``. The exit status
        decides the step.

        Args:
            job_id: The job. The fetch ran for it.
            kind: The kind of the job.
            setup: What :meth:`prepare_toolchain_check` returned.
            step: A networkless step of the kind (Rust: ``build``, ``run``, ``test`` or ``clippy``;
                Go: ``build``, ``vet``, ``run`` or ``test``).
            timeout: The time limit of the run. A timeout returns exit status 124.

        Returns:
            The output of the run. A nonzero exit is returned, not raised.

        Raises:
            DevAgentLaunchError: If the profile is not set, the step is not one of the kind, the
                container cannot be created, or Docker cannot start it.
        """
        check, _, _ = self._toolchain_profiles(kind)
        command = toolchain_check_command(kind, step)  # refuses a step that the kind does not have
        profile = check.model_copy(update={"image": setup.image_id})
        name = toolchain_check_container_name(job_id, step)
        await self._docker("rm", "-f", name)
        try:
            args = build_create_args(
                profile,
                name=name,
                network_name="none",
                labels=self._job_labels(job_id, "toolchain-check"),
                volumes=toolchain_volume_names(job_id),
            )
            await self._require("toolchain check create", *args[1:], *command)
        except BaseException:
            await asyncio.shield(self._docker("rm", "-f", name))
            raise
        result = await self._start_to_end(name, "toolchain check", timeout)
        log.info(
            "dev_agent_toolchain_check_run",
            job_id=str(job_id),
            kind=kind,
            step=step,
            returncode=result.returncode,
            trace_id=None,
        )
        return result

    async def copy_toolchain_file(
        self,
        job_id: UUID,
        kind: str,
        setup: ToolchainCheckSetup,
        path: str,
        max_stdout: int,
    ) -> BytesResult:
        """Read one path of the ``/build`` volume of the check, as the tar that ``docker cp`` prints.

        The path is read by Docker, not by a program of the repo. A helper container is created from
        the check image id of ``setup``, with no network and the ``/build`` volume read-only. It is
        never started, so no code of the repo and no code of the image runs. The caller must treat
        the tar as untrusted (:func:`personal_agent.dev_agent.program_file.read_single_file`).

        Args:
            job_id: The job. The check ran for it, and its volumes are still there.
            kind: The kind of the job.
            setup: What :meth:`prepare_toolchain_check` returned.
            path: The absolute path of one file in the container, below ``/build``.
            max_stdout: The most bytes of tar to accept. More gives exit status 125.

        Returns:
            The result of ``docker cp``. A missing file gives exit status 1 and a message that says
            so. The caller decides what that means.

        Raises:
            DevAgentLaunchError: If the kind has no check, the path is not below ``/build``, or
                the helper cannot be created.
        """
        self._toolchain_profiles(kind)  # refuses a kind with no check
        if not path.startswith("/build/") or ".." in path.split("/"):
            raise DevAgentLaunchError("a toolchain file is read from below /build only")
        volumes = toolchain_volume_names(job_id)
        helper = _toolchain_copy_helper_name(job_id)
        labels: list[str] = []
        for key, value in self._job_labels(job_id, "toolchain-check-output").items():
            labels += ["--label", f"{key}={value}"]
        await self._docker("rm", "-f", helper)
        try:
            await self._require(
                "toolchain check output container create",
                "create", "--name", helper, "--network", "none", *labels,
                "-v", f"{volumes['/build']}:/build:ro", setup.image_id,
            )  # fmt: skip
            result = await self._run_bytes(
                ["docker", "cp", f"{helper}:{path}", "-"],
                timeout=DOCKER_TIMEOUT_SECONDS,
                max_stdout=max_stdout,
            )
        finally:
            await asyncio.shield(self._docker("rm", "-f", helper))
        log.info(
            "dev_agent_toolchain_file_copied",
            job_id=str(job_id),
            kind=kind,
            returncode=result.returncode,
            size=len(result.stdout),
            trace_id=None,
        )
        return result

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        """Remove the containers and volumes of the toolchain check of the job.

        Args:
            job_id: The job.
            kind: The kind of the job.

        Raises:
            DevAgentLaunchError: If a volume cannot be removed.
        """
        del kind  # one set of names for every toolchain kind
        await self._remove_toolchain_resources(job_id)

    async def _remove_toolchain_resources(self, job_id: UUID) -> None:
        names = [
            toolchain_fetch_container_name(job_id),
            *(
                toolchain_check_container_name(job_id, step)
                for step in sorted(
                    {s for spec in TOOLCHAIN_SPECS.values() for s in spec.check_steps}
                )
            ),
            _toolchain_helper_name(job_id),
            _toolchain_copy_helper_name(job_id),
        ]
        await self._docker("rm", "-f", *names)
        for volume in toolchain_volume_names(job_id).values():
            result = await self._docker("volume", "rm", "-f", volume)
            if result.returncode != 0:
                raise DevAgentLaunchError(
                    f"toolchain check volume remove failed: {result.stderr.strip()[:300]}"
                )
