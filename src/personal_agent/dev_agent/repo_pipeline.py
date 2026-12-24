"""The repo steps of a dev-agent job: prepare, handoff and advance_main (ADR-0159 D8; FRE-1685).

* :meth:`GitHubRepoPipeline.prepare` finds the base commit and the repo, and returns a tar of a
  clone of the base on ``job/<job id>`` for the workspace (D8.4–D8.7):

  - build: a new private repo whose ``main`` is the template commit;
  - fix of a page that the agent built: that page's repo, at the source job's result commit;
  - fix of another page: an owner-scoped lookup of the artifact, then a new private repo whose
    ``main`` is the template commit plus the page as ``dist/index.html``.

  The lookup runs before any GitHub call, so a refused source creates no repo.

* :meth:`GitHubRepoPipeline.handoff` takes the bundles that the handoff container wrote (the
  agent's last commit, then a save commit with its uncommitted files), checks them in a clean
  mirror, and pushes ``job/<job id>`` with the gateway's token at every end state (D8.8.3, D8.8.4,
  Amendment 1 A2).

* :meth:`GitHubRepoPipeline.advance_main` fast-forwards ``main`` to the result after the publish,
  only when the result descends from it (D8.9).

* :meth:`GitHubRepoPipeline.check` runs the publish check on the result commit and stores its
  result on the job (D7.3–D7.6, FRE-1686). A ``python`` job (ADR-0159 A3, FRE-1827) has its own
  check: a fetch container that gets only ``pyproject.toml`` and ``uv.lock``, then three networkless
  steps, each in its own container.

* :meth:`GitHubRepoPipeline.deliver` publishes ``dist/index.html`` of the result commit through
  ``artifact_write_executor``, with the result artifact id that it preallocated on the job, so a
  retry after a crash publishes once (D9.8–D9.10, FRE-1686). A ``python`` job publishes no
  artifact (A3.5): its delivery does nothing, and ``advance_main`` then moves ``main``.

Every GitHub write, every container run, every write of a job fact and the publish go through
``fence.run``. The check and delivery read the page from a clean mirror, never from the workspace.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.dev_agent.git_mirror import MAX_PAGE_BYTES, GitMirror
from personal_agent.dev_agent.github_app import GitRemote, RepoHost, repo_description
from personal_agent.dev_agent.jobs import (
    LIVE_KINDS,
    SOURCE_BUILT_SQL,
    SOURCE_PAGE_SQL,
    DevJob,
    JobKind,
    JobStore,
    is_toolchain_kind,
)
from personal_agent.dev_agent.launcher import AgentLauncher, BytesResult, SaveResult
from personal_agent.dev_agent.program_file import (
    MAX_PROGRAM_BYTES,
    TAR_OVERHEAD_BYTES,
    ProgramFile,
    ProgramRejected,
    build_program,
    program_r2_key,
)
from personal_agent.dev_agent.publish_check import (
    MAX_TEST_BYTES,
    MAX_TEST_FILES,
    RUN_SECONDS,
    CheckLauncher,
    CheckMode,
    CheckResult,
    CheckSetup,
    CheckStep,
    check_inputs_tar,
    check_result,
    page_problem_of,
    parse_check_output,
)
from personal_agent.dev_agent.python_check import (
    MAX_LOCK_BYTES,
    MAX_REPO_BYTES,
    MAX_REPO_FILES,
    PYTHON_STEPS,
    PythonCheckLauncher,
    PythonCheckResult,
    PythonCheckSetup,
    PythonStepName,
    fetch_inputs_tar,
    python_check_result,
    repo_tar,
    step_from_run,
)
from personal_agent.dev_agent.python_check import (
    RUN_SECONDS as PYTHON_RUN_SECONDS,
)
from personal_agent.dev_agent.save_policy import SAVE_FAILED
from personal_agent.dev_agent.supervisor import Fence, PreparedJob
from personal_agent.dev_agent.toolchain_check import (
    GO_SPEC,
    RUST_SPEC,
    ProgramTarget,
    ToolchainCheckLauncher,
    ToolchainCheckResult,
    ToolchainCheckSetup,
    ToolchainSpec,
    toolchain_check_result,
    toolchain_inputs_tar,
)
from personal_agent.exceptions import (
    DevAgentLaunchError,
    DevAgentRepoError,
    DevAgentToolkitError,
    DevJobRefusedError,
    LeaseLostError,
)
from personal_agent.storage.artifact_store import ArtifactStoreError

log = structlog.get_logger(__name__)

#: The page template, resolved from the package and not from the working directory.
DEFAULT_TEMPLATE_DIR: Path = (
    Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "page_template"
)
#: The Python template (ADR-0159 A3.2, A3.4), resolved the same way.
DEFAULT_PYTHON_TEMPLATE_DIR: Path = (
    Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "python_template"
)
#: The Rust template (ADR-0159 Amendment 2, B8, FRE-1966), resolved the same way.
DEFAULT_RUST_TEMPLATE_DIR: Path = (
    Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "rust_template"
)
#: The Go template (ADR-0159 Amendment 2, B8, FRE-1968), resolved the same way.
DEFAULT_GO_TEMPLATE_DIR: Path = (
    Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "go_template"
)
MAIN = "refs/heads/main"

#: The content type of a published page (the artifact path's HTML type).
PAGE_CONTENT_TYPE = "text/html; charset=utf-8"
_TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

MirrorFactory = Callable[[], AbstractAsyncContextManager[GitMirror]]
#: Tells the job's session that its page is published. Arguments: the job, the write result.
ArtifactNotifier = Callable[[DevJob, Mapping[str, object]], Awaitable[None]]


class PageReader(Protocol):
    """Reads an artifact's bytes. :class:`~personal_agent.storage.artifact_store.R2ArtifactStore`."""

    async def get(self, r2_key: str, *, trace_id: str | None = None) -> bytes:
        """Return the bytes at ``r2_key``."""
        ...


class ProgramWriter(Protocol):
    """Writes and deletes the object of a program. :class:`~personal_agent.storage.artifact_store.R2ArtifactStore`."""

    async def put(
        self,
        *,
        r2_key: str,
        content: bytes,
        content_type: str,
        metadata: Mapping[str, str] | None = None,
        trace_id: str | None = None,
        content_disposition: str | None = None,
    ) -> None:
        """Store ``content`` at ``r2_key``."""
        ...

    async def delete(self, r2_key: str, *, trace_id: str | None = None) -> None:
        """Delete the object at ``r2_key``. A missing object is no error."""
        ...


#: The content type of a stored program. A browser never shows or runs it in the page.
PROGRAM_CONTENT_TYPE = "application/octet-stream"


def job_branch(job_id: UUID) -> str:
    """Return the job's branch name (D8.4).

    Args:
        job_id: The job.

    Returns:
        ``job/<job id>``.
    """
    return f"job/{job_id}"


@dataclass(frozen=True)
class _AgentSource:
    """A page that an earlier job built: continue its repo from its result commit (D8.6)."""

    job_id: UUID
    repo: str
    commit: str


@dataclass(frozen=True)
class _PageSource:
    """A page that the agent did not build: import it into a new repo (D8.7)."""

    html: bytes


def _open_mirror() -> AbstractAsyncContextManager[GitMirror]:
    return GitMirror.open()


@dataclass(frozen=True)
class _PublishContext:
    """The identity that ``artifact_write_executor`` reads from its ``ctx`` (D9.9)."""

    user_id: UUID
    session_id: UUID
    trace_id: str


def page_title(page: bytes) -> str | None:
    """Return the text of the page's ``<title>``, for the artifact card, or ``None``.

    Args:
        page: The page bytes.

    Returns:
        The title, with entities decoded and spaces collapsed, at most 200 characters.
    """
    found = _TITLE.search(page[:65536])
    if found is None:
        return None
    text = " ".join(html_lib.unescape(found.group(1).decode("utf-8", "replace")).split())
    return text[:200] or None


async def push_artifact_event(job: DevJob, written: Mapping[str, object]) -> None:
    """Push the published page to the job's session as a ``dev_job_artifact`` state event.

    The event is durable in ``session_events``, so a client that connects later replays it. The
    job card (FRE-1688) renders it.

    Args:
        job: The job.
        written: The result of ``artifact_write_executor``.

    Raises:
        RuntimeError: If the transport did not persist the event.
    """
    # Imported here: the transport imports the service layer, which the dev-agent modules do not
    # need at import time.
    from personal_agent.transport.agui.transport import _push_event
    from personal_agent.transport.events import StateUpdateEvent

    value = {
        "job_id": str(job.id),
        "artifact_id": written.get("artifact_id"),
        "public_url": written.get("public_url"),
        "title": written.get("title"),
    }
    session = str(job.session_id)
    event = StateUpdateEvent(key="dev_job_artifact", value=value, session_id=session)
    if not await _push_event(event, session):
        # The transport reports a failed persist by its result, not by an exception.
        raise RuntimeError("the dev_job_artifact event was not persisted")


class GitHubRepoPipeline:
    """The steps of :class:`~personal_agent.dev_agent.supervisor.JobResultPipeline` (FRE-1685, FRE-1686)."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        launcher: AgentLauncher,
        host: RepoHost,
        pages: PageReader | None,
        checker: CheckLauncher | None = None,
        programs: ProgramWriter | None = None,
        notify: ArtifactNotifier = push_artifact_event,
        template_dir: Path = DEFAULT_TEMPLATE_DIR,
        python_template_dir: Path = DEFAULT_PYTHON_TEMPLATE_DIR,
        rust_template_dir: Path = DEFAULT_RUST_TEMPLATE_DIR,
        go_template_dir: Path = DEFAULT_GO_TEMPLATE_DIR,
        mirror: MirrorFactory = _open_mirror,
    ) -> None:
        """Create the pipeline.

        Args:
            pool: The gateway's pool, for the owner-scoped source lookup.
            launcher: Runs the handoff container.
            host: The repo host (the GitHub App).
            pages: Reads artifact bytes from R2. ``None`` refuses a fix of a non-agent page.
            checker: Runs the check containers. ``None`` ends every check ``check_unavailable``.
                For a ``python`` job it must also run the Python check
                (:class:`~personal_agent.dev_agent.python_check.PythonCheckLauncher`).
            programs: Stores the program of a passed Rust or Go check (FRE-1975, FRE-1968). ``None`` offers no
                download, and the card says so.
            notify: Tells the session that the page is published. A failure is logged only.
            template_dir: The page template.
            python_template_dir: The Python template.
            rust_template_dir: The Rust template.
            go_template_dir: The Go template.
            mirror: Opens a clean mirror. Tests pass a recording one.
        """
        self._pool = pool
        self._launcher = launcher
        self._host = host
        self._pages = pages
        self._checker = checker
        self._programs = programs
        self._notify = notify
        self._templates: dict[JobKind, Path] = {
            "page": template_dir,
            "python": python_template_dir,
            "rust": rust_template_dir,
            "go": go_template_dir,
        }
        self._mirror = mirror

    async def _resolve_source(self, job: DevJob) -> _AgentSource | _PageSource:
        """Find the fix source, owned by the job's user (D8.6, D8.7).

        Raises:
            DevJobRefusedError: ``source_not_found`` when no page of the user matches,
                ``source_repo_deleted`` when the owner deleted the repo of the job that built the
                page, ``artifact_store_unavailable`` without R2, ``source_too_large`` over 5 MB.
        """
        source_id = job.source_artifact_id
        if source_id is None:
            raise DevJobRefusedError("source_not_found")
        built = await self._pool.fetchrow(SOURCE_BUILT_SQL, source_id, job.user_id)
        if built is not None:
            if built["repo_deleted_at"] is not None:
                # FRE-1976: the page stays published after its repo is deleted. Do not fall back
                # to the page import: the owner chose to remove the project, not to move it.
                raise DevJobRefusedError("source_repo_deleted")
            return _AgentSource(
                job_id=built["id"], repo=built["repo"], commit=built["result_commit"]
            )
        row = await self._pool.fetchrow(SOURCE_PAGE_SQL, source_id, job.user_id, MAX_PAGE_BYTES)
        if row is None:
            raise DevJobRefusedError("source_not_found")
        if self._pages is None:
            raise DevJobRefusedError("artifact_store_unavailable")
        html = await self._pages.get(row["r2_key"], trace_id=job.trace_id.hex)
        if len(html) > MAX_PAGE_BYTES:
            raise DevJobRefusedError("source_too_large")
        return _PageSource(html=html)

    @staticmethod
    def _require_live(job: DevJob) -> None:
        """Refuse a job whose kind has no sandbox yet (ADR-0159 Amendment 2, B10).

        The tool refuses such a kind before the card, so no job of it should exist. This is the
        second guard, for a row that the table accepts and that nothing else has stopped.

        Args:
            job: The job.

        Raises:
            DevJobRefusedError: ``kind_not_live`` when the kind is not in ``LIVE_KINDS``.
        """
        if job.kind not in LIVE_KINDS:
            log.warning(
                "dev_job_kind_not_live",
                job_id=str(job.id),
                kind=job.kind,
                trace_id=job.trace_id.hex,
            )
            raise DevJobRefusedError("kind_not_live")

    def _template_of(self, kind: JobKind) -> Path:
        """Return the template repo of a kind that is live.

        Args:
            kind: The kind of the job. It is in ``LIVE_KINDS``.

        Returns:
            The template folder.
        """
        return self._templates[kind]

    async def prepare(self, job: DevJob, fence: Fence) -> PreparedJob:
        """Make the repo, store the base, and return the workspace tar (D8.4–D8.7).

        Args:
            job: The job.
            fence: The fence of the job's lease.

        Returns:
            The job with ``repo`` and ``base_commit``, and the workspace tar.

        Raises:
            DevJobRefusedError: If the fix source is refused, its repo is no longer private, or its
                commit is not in its repo.
        """
        self._require_live(job)
        source = None if job.mode == "build" else await self._resolve_source(job)
        branch = job_branch(job.id)
        if isinstance(source, _AgentSource):
            repo, base = source.repo, source.commit
            # D8.2 holds for every write, not only at creation: refuse a repo that is no longer
            # private.
            if not await self._host.is_private(repo):
                raise DevJobRefusedError("repo_not_private")
            remote = await self._host.remote(repo)
            async with self._mirror() as mirror:
                head = await mirror.fetch(remote, f"refs/heads/{job_branch(source.job_id)}")
                if head is None or not await mirror.is_ancestor(base, head):
                    raise DevJobRefusedError("source_commit_missing")

                async def record_base(conn: asyncpg.Connection) -> None:
                    await JobStore.record(conn, fence.lease, repo=repo, base_commit=base)

                await fence.run("record_base", record_base)
                workspace = await mirror.workspace_tar(base, branch)
        else:
            # FRE-1828: the repo that the approved card showed. A job from before migration 0047
            # has none, and keeps the old name.
            repo = job.planned_repo or f"page-{job.id.hex[:8]}"
            description = repo_description(job.task_text, job.id, datetime.now(UTC).date())

            async def create(conn: asyncpg.Connection) -> None:
                await self._host.create_private_repo(repo, description)
                await JobStore.record(conn, fence.lease, repo=repo)

            await fence.run("create_repo", create)
            async with self._mirror() as mirror:
                base = await mirror.commit_template(self._template_of(job.kind))
                if source is not None:
                    base = await mirror.commit_page(base, source.html)
                remote = await self._host.remote(repo)
                pushed = base

                async def push_base(conn: asyncpg.Connection) -> None:
                    await mirror.push(remote, pushed, MAIN)
                    await JobStore.record(conn, fence.lease, base_commit=pushed)

                await fence.run("push_base", push_base)
                workspace = await mirror.workspace_tar(base, branch)
        log.info(
            "dev_job_prepared",
            job_id=str(job.id),
            repo=repo,
            base_commit=base,
            source="agent" if isinstance(source, _AgentSource) else "page" if source else "none",
            trace_id=job.trace_id.hex,
        )
        return PreparedJob(job=replace(job, repo=repo, base_commit=base), workspace=workspace)

    async def handoff(self, job: DevJob, fence: Fence) -> str | None:
        """Bundle, save, check and push the agent's branch at every end state (D8.8, A2).

        1. The bundle of the agent's last commit is copied out first (A2.2.1).
        2. The save step bundles a save commit with the files that the agent did not commit
           (A2.2.2, A2.2.3). A failure, a limit or a timeout there keeps step 1's head, and the job
           records ``save_too_large`` or ``save_failed`` (A2.2.4).
        3. The head is the save commit when there is one, else the last commit. A head that holds a
           link is refused. Any other head is pushed to ``job/<job id>`` (A2.3). When GitHub
           refuses the save commit (a workflow file without the permission for it, push
           protection), the last commit is pushed instead and the job records ``save_failed``.
        4. Only then the page rules apply: a head without a valid ``dist/index.html`` is kept on
           its branch, and the handoff refuses it as a result.

        Args:
            job: The job, with ``repo`` and ``base_commit``.
            fence: The fence of the job's lease.

        Returns:
            The result commit, or ``None`` when the agent changed nothing.

        Raises:
            DevJobRefusedError: ``handoff_failed`` (no bundle), ``bundle_invalid``,
                ``head_not_descendant``, ``tree_has_link``, ``result_push_failed``, or, after the
                push, ``page_missing`` or ``page_too_large``.
        """
        if job.repo is None or job.base_commit is None:
            raise DevJobRefusedError("no_base")
        repo, branch = job.repo, job_branch(job.id)

        async def bundle_it(conn: asyncpg.Connection) -> bytes:
            del conn
            return await self._launcher.bundle_workspace(job.id, branch)

        try:
            bundle = await fence.run("handoff_bundle", bundle_it)
        except (DevAgentLaunchError, TimeoutError) as exc:
            # TimeoutError: the fence's action limit cut the handoff (code review finding 2).
            log.warning(
                "dev_job_handoff_failed",
                job_id=str(job.id),
                error=str(exc)[:300],
                trace_id=job.trace_id.hex,
            )
            raise DevJobRefusedError("handoff_failed") from exc
        save = await self._save_step(job, fence, branch)
        async with self._mirror() as mirror:
            try:
                bundle_head = await mirror.fetch_bundle(bundle, branch)
            except DevAgentRepoError as exc:
                raise DevJobRefusedError("bundle_invalid") from exc
            # The heads to try, best first. The last one is the agent's own last commit: it is
            # pushed when GitHub refuses the save commit (for example a workflow file without the
            # permission for it), so a refused save never loses the agent's commits (A2.2.4).
            candidates: list[tuple[str, str | None]] = []
            problem = save.problem
            if save.bundle is not None:
                try:
                    saved = await mirror.fetch_bundle(save.bundle, branch)
                    invalid = await mirror.save_problem(bundle_head, saved)
                except DevAgentRepoError as exc:
                    saved, invalid = None, str(exc)[:300]
                if invalid is None and saved is not None:
                    candidates.append((saved, problem))
                    problem = SAVE_FAILED
                else:
                    log.warning(
                        "dev_job_save_refused",
                        job_id=str(job.id),
                        error=(invalid or "")[:300],
                        trace_id=job.trace_id.hex,
                    )
                    problem = SAVE_FAILED
            candidates.append((bundle_head, problem))
            head, problem, page_problem = await self._publish(
                job, fence, mirror, branch, candidates
            )
            if head is None:
                return None
        log.info(
            "dev_job_result_pushed",
            job_id=str(job.id),
            repo=repo,
            result_commit=head,
            save_problem=problem,
            trace_id=job.trace_id.hex,
        )
        if page_problem is not None:
            # The work is on its branch. It cannot be delivered as a page (A2.3).
            raise DevJobRefusedError(page_problem)
        return head

    async def _save_step(self, job: DevJob, fence: Fence, branch: str) -> SaveResult:
        """Run the save step. A failure or a time limit is a result, never a raise (A2.2.4)."""

        async def save_it(conn: asyncpg.Connection) -> SaveResult:
            del conn
            return await self._launcher.save_workspace(job.id, branch)

        try:
            return await fence.run("handoff_save", save_it)
        except (DevAgentLaunchError, TimeoutError) as exc:
            log.warning(
                "dev_job_save_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                error=str(exc)[:300],
                trace_id=job.trace_id.hex,
            )
            return SaveResult(None, SAVE_FAILED)

    async def _record_save_problem(self, job: DevJob, fence: Fence, problem: str | None) -> None:
        """Store why the save step gave no save commit, when nothing is pushed.

        The record is best effort: a failure here must not stop the handoff (the work is more
        important than its note). A lost lease still ends it.
        """
        if problem is None:
            return

        async def record(conn: asyncpg.Connection) -> None:
            await JobStore.record(conn, fence.lease, save_problem=problem)

        try:
            await fence.run("record_save_problem", record)
        except LeaseLostError:
            raise
        except Exception as exc:  # noqa: BLE001 — the note is lost, the handoff goes on
            log.warning(
                "dev_job_save_problem_not_recorded",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    @staticmethod
    async def _push_head(
        mirror: GitMirror,
        remote: GitRemote,
        fence: Fence,
        branch: str,
        head: str,
        problem: str | None,
    ) -> None:
        """Push ``head`` to the job branch and store it, with its save problem, in one action."""

        async def push_result(conn: asyncpg.Connection) -> None:
            await mirror.push(remote, head, f"refs/heads/{branch}")
            await JobStore.record(
                conn,
                fence.lease,
                result_commit=head,
                save_problem=problem,
                clear_save_problem=True,
            )

        await fence.run("push_result", push_result)

    async def _publish(
        self,
        job: DevJob,
        fence: Fence,
        mirror: GitMirror,
        branch: str,
        candidates: list[tuple[str, str | None]],
    ) -> tuple[str | None, str | None, str | None]:
        """Push the first head that GitHub accepts to ``job/<job id>`` (A2.3).

        Each candidate is a head with the save problem to store when it is the one that is pushed.
        A refused push of a candidate goes on to the next one. The result commit and the save
        problem are stored in the push's own action, so a push never lacks its note, and a later
        save that works clears an old problem.

        Args:
            job: The job, with ``repo`` and ``base_commit``.
            fence: The fence of the job's lease.
            mirror: The clean mirror.
            branch: The job branch.
            candidates: The heads, best first.

        Returns:
            The pushed head (``None`` when the agent changed nothing), its save problem, and the
            page problem of the pushed head.

        Raises:
            DevJobRefusedError: ``head_not_descendant``, ``tree_has_link`` or ``result_push_failed``.
        """
        assert job.repo is not None and job.base_commit is not None
        base = job.base_commit
        for index, (head, problem) in enumerate(candidates):
            last = index == len(candidates) - 1
            if head == base:
                await self._record_save_problem(job, fence, problem)
                return None, problem, None
            if not await mirror.is_ancestor(base, head):
                await self._record_save_problem(job, fence, problem)
                raise DevJobRefusedError("head_not_descendant")
            try:
                if await mirror.link_problem(head) is not None:
                    await self._record_save_problem(job, fence, problem)
                    raise DevJobRefusedError("tree_has_link")
                remote = await self._host.remote(job.repo)

                await self._push_head(mirror, remote, fence, branch, head, problem)
            except DevAgentRepoError as exc:
                if last:
                    raise DevJobRefusedError("result_push_failed") from exc
                log.warning(
                    "dev_job_save_push_refused",
                    job_id=str(job.id),
                    error=str(exc)[:300],
                    trace_id=job.trace_id.hex,
                )
                continue
            except TimeoutError as exc:
                # The limit passed: keep a stable reason, so the supervisor can still end the job
                # as timed_out (code review finding 4).
                raise DevJobRefusedError("result_push_failed") from exc
            try:
                # The page rules of D8.8.3 apply to a page job only (A3.5).
                page_problem = await mirror.page_problem(head) if job.kind == "page" else None
                return head, problem, page_problem
            except DevAgentRepoError as exc:
                raise DevJobRefusedError("result_push_failed") from exc
        raise AssertionError("handoff has at least one candidate")

    async def _result_files(
        self, job: DevJob, commit: str, *, with_tests: bool
    ) -> tuple[bytes, dict[str, bytes], str | None]:
        """Read the page, and the tests if asked, at ``commit`` from a clean mirror.

        The job branch on GitHub must still be at ``commit``: the bytes are those of the result
        that the handoff pushed, never of the workspace (D9.9).

        Args:
            job: The job, with ``repo``.
            commit: The result commit.
            with_tests: Also read ``tests/``.

        Returns:
            The page, the test files, and why ``tests/`` cannot be used (over a cap), or ``None``.
            A ``tests/`` that cannot be used fails the repo tests step, not the job.

        Raises:
            DevJobRefusedError: ``no_result``, ``result_moved`` or ``result_unreadable``.
        """
        if job.repo is None:
            raise DevJobRefusedError("no_result")
        remote = await self._host.remote(job.repo)
        async with self._mirror() as mirror:
            try:
                head = await mirror.fetch(remote, f"refs/heads/{job_branch(job.id)}")
            except DevAgentRepoError as exc:
                log.warning(
                    "dev_job_result_fetch_failed",
                    job_id=str(job.id),
                    error=str(exc)[:300],
                    trace_id=job.trace_id.hex,
                )
                raise DevJobRefusedError("result_unreadable") from exc
            if head != commit:
                raise DevJobRefusedError("result_moved")
            tests: dict[str, bytes] = {}
            tests_problem: str | None = None
            try:
                page = await mirror.read_page(commit)
                if with_tests:
                    try:
                        tests = await mirror.files_under(
                            commit, "tests", max_files=MAX_TEST_FILES, max_bytes=MAX_TEST_BYTES
                        )
                    except DevAgentRepoError as exc:
                        tests_problem = str(exc)[:300]
            except DevAgentRepoError as exc:
                log.warning(
                    "dev_job_result_unreadable",
                    job_id=str(job.id),
                    error=str(exc)[:300],
                    trace_id=job.trace_id.hex,
                )
                raise DevJobRefusedError("result_unreadable") from exc
        return page, tests, tests_problem

    async def check(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Run the publish check on the result and store its result on the job (D7.3–D7.5).

        Three fenced runs: prepare (the toolkit check, the image id, the input volumes), the
        ``page`` run and the ``tests`` run, each within its own time limit. The check result is
        stored in a fourth fenced action. The check containers and volumes are removed after,
        and the end-state cleanup removes anything that is left, by label.

        Args:
            job: The job, with ``repo``.
            result_commit: The result commit.
            fence: The fence of the job's lease.

        Returns:
            Whether all three steps passed. A fail ends the job ``failed_check``.

        Raises:
            DevJobRefusedError: ``check_unavailable`` when the check could not run (no checker, a
                Docker or toolkit failure, or the fence's action limit). Then the page was not
                judged, and the job ends ``failed``.
        """
        self._require_live(job)
        if self._checker is None:
            raise DevJobRefusedError("check_unavailable")
        if is_toolchain_kind(job.kind):
            # One check for each toolchain kind. A kind with no entry has no check yet.
            return await self._toolchain_check(job.kind)(job, result_commit, fence)
        checker = self._checker
        page, tests, tests_problem = await self._result_files(job, result_commit, with_tests=True)
        page_problem = page_problem_of(page)
        inputs = check_inputs_tar(page, tests)

        async def prepare(conn: asyncpg.Connection) -> CheckSetup:
            del conn
            return await checker.prepare_check(job.id, inputs)

        def run_in(
            setup: CheckSetup, mode: CheckMode
        ) -> Callable[[asyncpg.Connection], Awaitable[tuple[list[CheckStep], str | None]]]:
            async def run(conn: asyncpg.Connection) -> tuple[list[CheckStep], str | None]:
                del conn
                output = await checker.run_check(job.id, setup, mode, RUN_SECONDS[mode])
                return parse_check_output(mode, output)

            return run

        try:
            setup = await fence.run("check_prepare", prepare)
            page_steps, manifest = await fence.run("check_page", run_in(setup, "page"))
            tests_steps, _ = await fence.run("check_tests", run_in(setup, "tests"))
        except (DevAgentLaunchError, DevAgentToolkitError, TimeoutError) as exc:
            log.warning(
                "dev_job_check_unavailable",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                error=str(exc)[:300],
                trace_id=job.trace_id.hex,
            )
            raise DevJobRefusedError("check_unavailable") from exc
        finally:
            await self._remove_check(job, fence)
        result = check_result(
            setup,
            page_steps,
            tests_steps,
            manifest,
            page_problem=page_problem,
            tests_problem=tests_problem,
        )
        await self._record_check(job, fence, result)
        return result.passed

    async def _python_files(
        self, job: DevJob, commit: str
    ) -> tuple[bytes | None, bytes | None, dict[str, bytes], str | None]:
        """Read ``pyproject.toml``, ``uv.lock`` and the whole tree at ``commit`` from a clean mirror.

        The job branch on GitHub must still be at ``commit``, as in :meth:`_result_files`.

        Args:
            job: The job, with ``repo``.
            commit: The result commit.

        Returns:
            ``pyproject.toml`` and ``uv.lock`` (``None`` for a missing one), the files of the tree,
            and why the tree cannot be used (over a cap), or ``None``. A tree that cannot be used
            fails the check, not the job.

        Raises:
            DevJobRefusedError: ``no_result``, ``result_moved`` or ``result_unreadable``.
        """
        blobs, files, problem = await self._locked_files(job, commit, ("pyproject.toml", "uv.lock"))
        return blobs[0], blobs[1], files, problem

    async def _locked_files(
        self, job: DevJob, commit: str, names: Sequence[str]
    ) -> tuple[list[bytes | None], dict[str, bytes], str | None]:
        """Read the named files and the whole tree at ``commit`` from a clean mirror.

        The job branch on GitHub must still be at ``commit``, as in :meth:`_result_files`.

        Args:
            job: The job, with ``repo``.
            commit: The result commit.
            names: The files for the fetch container (``pyproject.toml`` and ``uv.lock``, or
                ``Cargo.lock``).

        Returns:
            The bytes of each named file (``None`` for a missing one), the files of the tree, and
            why the tree cannot be used (over a cap), or ``None``. A tree that cannot be used fails
            the check, not the job.

        Raises:
            DevJobRefusedError: ``no_result``, ``result_moved`` or ``result_unreadable``.
        """
        if job.repo is None:
            raise DevJobRefusedError("no_result")
        remote = await self._host.remote(job.repo)
        async with self._mirror() as mirror:
            try:
                head = await mirror.fetch(remote, f"refs/heads/{job_branch(job.id)}")
            except DevAgentRepoError as exc:
                log.warning(
                    "dev_job_result_fetch_failed",
                    job_id=str(job.id),
                    error=str(exc)[:300],
                    trace_id=job.trace_id.hex,
                )
                raise DevJobRefusedError("result_unreadable") from exc
            if head != commit:
                raise DevJobRefusedError("result_moved")
            try:
                blobs = [
                    await mirror.read_file(commit, name, max_bytes=MAX_LOCK_BYTES) for name in names
                ]
                files = await mirror.all_files(
                    commit, max_files=MAX_REPO_FILES, max_bytes=MAX_REPO_BYTES
                )
            except DevAgentRepoError as exc:
                return [None] * len(names), {}, str(exc)[:300]
        return blobs, files, None

    def _toolchain_check(self, kind: JobKind) -> Callable[[DevJob, str, Fence], Awaitable[bool]]:
        """Return the check of a toolchain kind (ADR-0159 Amendment 2, B1.3).

        Args:
            kind: A kind for which :func:`is_toolchain_kind` is true.

        Returns:
            The method that runs the check and stores its result.

        Raises:
            DevJobRefusedError: ``kind_not_live`` when the kind has no check yet.
        """
        checks: dict[JobKind, Callable[[DevJob, str, Fence], Awaitable[bool]]] = {
            "python": self._check_python,
            "rust": self._check_rust,
            "go": self._check_go,
        }
        try:
            return checks[kind]
        except KeyError:
            raise DevJobRefusedError("kind_not_live") from None

    async def _check_python(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Run the publish check of a ``python`` job and store its result (ADR-0159 A3.4).

        Fenced runs: prepare (the image ids and the input volumes), the fetch, and three steps, each
        in its own container within its own time limit. A failed fetch runs no step. A failed step
        does not stop the others, so the result shows every problem at once. The result is stored in
        a last fenced action, and the containers and volumes are removed after.

        Args:
            job: The job, with ``repo``.
            result_commit: The result commit.
            fence: The fence of the job's lease.

        Returns:
            Whether all four steps passed. A fail ends the job ``failed_check``.

        Raises:
            DevJobRefusedError: ``check_unavailable`` when the check could not run (a Docker
                failure, or the fence's action limit), and the reasons of :meth:`_python_files`.
        """
        checker: PythonCheckLauncher = self._checker  # type: ignore[assignment]
        pyproject, lock, files, problem = await self._python_files(job, result_commit)
        if problem is not None:
            result = python_check_result(None, [], problem=problem)
            await self._record_check(job, fence, result)
            return False
        try:
            inputs, repo = fetch_inputs_tar(pyproject, lock), repo_tar(files)
        except ValueError as exc:
            # A committed file name that cannot be a path in the tar (a backslash, for example).
            # This is a problem of the repo, so the check fails and the job does not end in error.
            await self._record_check(
                job, fence, python_check_result(None, [], problem=str(exc)[:300])
            )
            return False

        async def prepare(conn: asyncpg.Connection) -> PythonCheckSetup:
            del conn
            return await checker.prepare_python_check(job.id, inputs, repo)

        def run_step(
            setup: PythonCheckSetup, name: PythonStepName
        ) -> Callable[[asyncpg.Connection], Awaitable[CheckStep]]:
            async def run(conn: asyncpg.Connection) -> CheckStep:
                del conn
                if name == "fetch":
                    output = await checker.run_python_fetch(job.id, setup, PYTHON_RUN_SECONDS[name])
                else:
                    output = await checker.run_python_step(
                        job.id, setup, name, PYTHON_RUN_SECONDS[name]
                    )
                return step_from_run(name, output)

            return run

        steps: list[CheckStep] = []
        try:
            setup = await fence.run("python_check_prepare", prepare)
            for name in PYTHON_STEPS:
                if name != "fetch" and not steps[0].passed:
                    steps.append(CheckStep(name, False, ("not run: the fetch step failed",)))
                    continue
                fence.phases.enter("fetch" if name == "fetch" else "check")
                steps.append(await fence.run(f"python_check_{name}", run_step(setup, name)))
        except (DevAgentLaunchError, TimeoutError) as exc:
            log.warning(
                "dev_job_check_unavailable",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                error=str(exc)[:300],
                trace_id=job.trace_id.hex,
            )
            raise DevJobRefusedError("check_unavailable") from exc
        finally:
            await self._remove_python_check(job, fence)
        result = python_check_result(setup, steps)
        await self._record_check(job, fence, result)
        return result.passed

    async def _check_rust(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Run the publish check of a ``rust`` job and store its result (ADR-0159 B5).

        See :meth:`_check_toolchain`. The fetch container gets ``Cargo.lock``.

        Args:
            job: The job, with ``repo``.
            result_commit: The result commit.
            fence: The fence of the job's lease.

        Returns:
            Whether all five steps passed. A fail ends the job ``failed_check``.

        Raises:
            DevJobRefusedError: ``check_unavailable`` when the check could not run, and the reasons
                of :meth:`_locked_files`.
        """
        return await self._check_toolchain(job, result_commit, fence, RUST_SPEC)

    async def _check_go(self, job: DevJob, result_commit: str, fence: Fence) -> bool:
        """Run the publish check of a ``go`` job and store its result (ADR-0159 B6).

        See :meth:`_check_toolchain`. The fetch container gets ``go.mod`` and ``go.sum``.

        Args:
            job: The job, with ``repo``.
            result_commit: The result commit.
            fence: The fence of the job's lease.

        Returns:
            Whether all five steps passed. A fail ends the job ``failed_check``.

        Raises:
            DevJobRefusedError: ``check_unavailable`` when the check could not run, and the reasons
                of :meth:`_locked_files`.
        """
        return await self._check_toolchain(job, result_commit, fence, GO_SPEC)

    async def _check_toolchain(
        self, job: DevJob, result_commit: str, fence: Fence, spec: ToolchainSpec
    ) -> bool:
        """Run the publish check of a toolchain job and store its result (ADR-0159 B5, B6).

        Fenced runs: prepare (the image ids and the input volumes), the fetch, and the networkless
        steps of the kind, each in its own container within its own time limit. A failed fetch runs no
        step, and a failed ``build`` runs none of the steps that judge a built program (they would
        judge a program that does not build). Any other failed step does not stop the rest, so the
        result shows every problem at once. A step that runs longer than the fence's default action
        limit asks for a longer one (B3.2). The result is stored in a last fenced action, and the
        containers and volumes are removed after.

        Args:
            job: The job, with ``repo``.
            result_commit: The result commit.
            fence: The fence of the job's lease.
            spec: The kind of the check: its steps, limits and fetch files.

        Returns:
            Whether all steps passed. A fail ends the job ``failed_check``.

        Raises:
            DevJobRefusedError: ``check_unavailable`` when the check could not run (a Docker
                failure, or the fence's action limit), and the reasons of :meth:`_locked_files`.
        """
        checker: ToolchainCheckLauncher = self._checker  # type: ignore[assignment]
        blobs, files, problem = await self._locked_files(job, result_commit, spec.fetch_files)
        if problem is not None:
            await self._record_check(
                job, fence, toolchain_check_result(spec, None, [], problem=problem)
            )
            return False
        try:
            inputs, repo = toolchain_inputs_tar(spec, blobs), repo_tar(files)
        except ValueError as exc:
            # A committed file name that cannot be a path in the tar (a backslash, for example).
            # This is a problem of the repo, so the check fails and the job does not end in error.
            await self._record_check(
                job, fence, toolchain_check_result(spec, None, [], problem=str(exc)[:300])
            )
            return False

        async def prepare(conn: asyncpg.Connection) -> ToolchainCheckSetup:
            del conn
            return await checker.prepare_toolchain_check(job.id, job.kind, inputs, repo)

        def run_step(
            setup: ToolchainCheckSetup, name: str
        ) -> Callable[[asyncpg.Connection], Awaitable[CheckStep]]:
            async def run(conn: asyncpg.Connection) -> CheckStep:
                del conn
                seconds = spec.run_seconds[name]
                if name == "fetch":
                    output = await checker.run_toolchain_fetch(job.id, job.kind, setup, seconds)
                else:
                    output = await checker.run_toolchain_step(
                        job.id, job.kind, setup, name, seconds
                    )
                return step_from_run(name, output)

            return run

        steps: list[CheckStep] = []
        program_note: str | None = None
        try:
            setup = await fence.run(f"{spec.kind}_check_prepare", prepare)
            for name in spec.steps:
                if name != "fetch" and not steps[0].passed:
                    steps.append(CheckStep(name, False, ("not run: the fetch step failed",)))
                    continue
                if name in spec.needs_build and not steps[1].passed:
                    steps.append(CheckStep(name, False, ("not run: the build step failed",)))
                    continue
                fence.phases.enter("fetch" if name == "fetch" else "check")
                steps.append(
                    await fence.run(
                        f"{spec.kind}_check_{name}",
                        run_step(setup, name),
                        timeout=spec.fence_seconds.get(name),
                    )
                )
            if spec.programs and toolchain_check_result(spec, setup, steps).passed:
                # Read while the check volume still exists, and only after every step passed.
                try:
                    program_note = await self._offer_program(job, fence, spec, setup, files)
                except LeaseLostError:
                    raise
                except Exception as exc:  # noqa: BLE001 — the program is a bonus: the check passed
                    program_note = self._program_unavailable(job, exc)
        except (DevAgentLaunchError, TimeoutError) as exc:
            log.warning(
                "dev_job_check_unavailable",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                error=str(exc)[:300],
                trace_id=job.trace_id.hex,
            )
            raise DevJobRefusedError("check_unavailable") from exc
        finally:
            await self._remove_toolchain_check(job, fence)
        result = toolchain_check_result(spec, setup, steps, program_note=program_note)
        await self._record_check(job, fence, result)
        return result.passed

    async def _offer_program(
        self,
        job: DevJob,
        fence: Fence,
        spec: ToolchainSpec,
        setup: ToolchainCheckSetup,
        files: Mapping[str, bytes],
    ) -> str | None:
        """Take the built programs out of the check volume and store them for download (FRE-1975, FRE-1968).

        The program is the binary that has the name of the root package (Rust) or of the last element
        of the module path (Go). Docker reads it out of the ``/build`` volume of the independent check,
        once for each system of the kind. The gateway parses each tar, takes only one regular file of
        the expected name under the size limit, checks its header for its system, hashes the bytes,
        puts them in the object store and records the row. A failure here never fails the job: the
        check passed, and the card then shows no download and says why. A system that fails does not
        stop the others. Only a lost lease raises.

        Args:
            job: The job, with ``repo``.
            fence: The fence of the job's lease.
            spec: The kind of the check. It names the systems and the folders of the programs.
            setup: The image ids of the check that just passed.
            files: The repo files at the result commit. The manifest names the program.

        Returns:
            ``None`` when at least one program is stored. Otherwise the reason of the first system
            that failed: ``no_program``, ``too_large``, ``not_a_program``, ``not_linux_x86_64``,
            ``not_darwin_arm64`` or ``unavailable``.

        Raises:
            LeaseLostError: If the job lost its lease.
        """
        name = spec.name_of(files.get(spec.manifest or "")) if spec.name_of is not None else None
        if not spec.programs or name is None:
            return "no_program"
        notes: list[str] = []
        for target in spec.programs:
            note = await self._offer_one_program(job, fence, spec, setup, target, name)
            if note is not None:
                notes.append(note)
                log.warning(
                    "dev_job_program_not_offered",
                    job_id=str(job.id),
                    system=target.system,
                    reason=note,
                    trace_id=job.trace_id.hex,
                )
        return notes[0] if len(notes) == len(spec.programs) else None

    async def _offer_one_program(
        self,
        job: DevJob,
        fence: Fence,
        spec: ToolchainSpec,
        setup: ToolchainCheckSetup,
        target: ProgramTarget,
        name: str,
    ) -> str | None:
        """Read, check and store the program of one system. See :meth:`_offer_program`."""
        checker: ToolchainCheckLauncher = self._checker  # type: ignore[assignment]

        async def read(conn: asyncpg.Connection) -> BytesResult:
            del conn
            return await checker.copy_toolchain_file(
                job.id,
                job.kind,
                setup,
                f"{target.folder}/{name}",
                MAX_PROGRAM_BYTES + TAR_OVERHEAD_BYTES,
            )

        try:
            copied = await fence.run(f"{spec.kind}_program_read", read)
            if copied.returncode == 125:
                return "too_large"
            if copied.returncode == 1 and "Could not find the file" in copied.stderr:
                return "no_program"  # a library, or a package whose binary has another name
            if copied.returncode != 0:
                raise DevAgentLaunchError(f"docker cp exited with {copied.returncode}")
            program = build_program(name, target.system, copied.stdout)
        except ProgramRejected as exc:
            log.warning(
                "dev_job_program_refused",
                job_id=str(job.id),
                system=target.system,
                code=exc.code,
                detail=str(exc)[:200],
                trace_id=job.trace_id.hex,
            )
            return exc.code
        except (DevAgentLaunchError, TimeoutError) as exc:
            return self._program_unavailable(job, exc)
        return await self._store_program(job, fence, spec, program)

    async def _store_program(
        self, job: DevJob, fence: Fence, spec: ToolchainSpec, program: ProgramFile
    ) -> str | None:
        """Put a program in the object store and record its row. See :meth:`_offer_program`."""
        writer = self._programs
        if writer is None:
            return self._program_unavailable(job, RuntimeError("no object store"))
        key = program_r2_key(job.user_id, job.id, program.system)

        async def store(conn: asyncpg.Connection) -> None:
            await writer.put(
                r2_key=key,
                content=program.content,
                content_type=PROGRAM_CONTENT_TYPE,
                metadata={"sha256": program.sha256},
                trace_id=job.trace_id.hex,
                content_disposition=f'attachment; filename="{program.file_name}"',
            )
            try:
                await JobStore.record_program(
                    conn,
                    fence.lease,
                    system=program.system,
                    file_name=program.file_name,
                    size_bytes=program.size_bytes,
                    sha256=program.sha256,
                    libc_floor=program.libc_floor,
                )
            except BaseException:
                # No row will name the object, so no delete would ever find it by the row.
                try:
                    await asyncio.shield(writer.delete(key, trace_id=job.trace_id.hex))
                except Exception:  # noqa: BLE001 — the first error is the one that matters
                    log.warning("dev_job_program_orphan", job_id=str(job.id), trace_id=None)
                raise

        try:
            await fence.run(f"{spec.kind}_program_store", store)
        except (ArtifactStoreError, asyncpg.PostgresError, TimeoutError) as exc:
            return self._program_unavailable(job, exc)
        log.info(
            "dev_job_program_stored",
            job_id=str(job.id),
            system=program.system,
            size=program.size_bytes,
            sha256=program.sha256,
            libc_floor=program.libc_floor,
            trace_id=job.trace_id.hex,
        )
        return None

    @staticmethod
    def _program_unavailable(job: DevJob, exc: BaseException) -> str:
        log.warning(
            "dev_job_program_unavailable",
            job_id=str(job.id),
            error_type=type(exc).__name__,
            error=str(exc)[:300],
            trace_id=job.trace_id.hex,
        )
        return "unavailable"

    async def _remove_toolchain_check(self, job: DevJob, fence: Fence) -> None:
        """Remove a toolchain check's containers and volumes. A failure is left to the cleanup."""
        checker: ToolchainCheckLauncher = self._checker  # type: ignore[assignment]

        async def remove(conn: asyncpg.Connection) -> None:
            del conn
            await checker.remove_toolchain_check(job.id, job.kind)

        try:
            await asyncio.shield(fence.run("toolchain_check_cleanup", remove))
        except Exception as exc:  # noqa: BLE001 — the end-state cleanup removes it by label
            log.warning(
                "dev_job_check_cleanup_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    async def _remove_python_check(self, job: DevJob, fence: Fence) -> None:
        """Remove the Python check's containers and volumes. A failure is left to the cleanup."""
        checker: PythonCheckLauncher = self._checker  # type: ignore[assignment]

        async def remove(conn: asyncpg.Connection) -> None:
            del conn
            await checker.remove_python_check(job.id)

        try:
            await asyncio.shield(fence.run("python_check_cleanup", remove))
        except Exception as exc:  # noqa: BLE001 — the end-state cleanup removes it by label
            log.warning(
                "dev_job_check_cleanup_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    async def _remove_check(self, job: DevJob, fence: Fence) -> None:
        """Remove the check's containers and volumes. A failure is left to the end-state cleanup."""
        if self._checker is None:
            return
        checker = self._checker

        async def remove(conn: asyncpg.Connection) -> None:
            del conn
            await checker.remove_check(job.id)

        try:
            await asyncio.shield(fence.run("check_cleanup", remove))
        except Exception as exc:  # noqa: BLE001 — the end-state cleanup removes it by label
            log.warning(
                "dev_job_check_cleanup_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    async def _record_check(
        self,
        job: DevJob,
        fence: Fence,
        result: CheckResult | PythonCheckResult | ToolchainCheckResult,
    ) -> None:
        body = result.to_json()
        stored = json.dumps(body)

        async def record(conn: asyncpg.Connection) -> None:
            await JobStore.record(conn, fence.lease, check_result=stored)

        await fence.run("record_check", record)
        log.info(
            "dev_job_checked",
            job_id=str(job.id),
            passed=result.passed,
            kind=job.kind,
            # `steps` is a number in the log index (the opencode_run_ended count): an object there
            # made Elasticsearch reject this whole event (FRE-1991).
            check_steps={s.name: s.passed for s in result.steps},
            **{k: v for k, v in body.items() if k.endswith("_digest")},
            trace_id=job.trace_id.hex,
        )

    async def deliver(self, job: DevJob, fence: Fence) -> None:
        """Publish the result page once, also across a crash and a resume (D9.8–D9.10).

        1. A fenced action preallocates the result artifact id on the job, or reads the one that
           an earlier attempt stored.
        2. The page is read at the result commit from a clean mirror.
        3. A fenced action publishes it through ``artifact_write_executor`` with that id, the job's
           user and session, and the repo name as the slug. The R2 key derives from the id, and
           the row insert does nothing when the row exists, so a retry leaves one object and one
           row.
        4. The session gets a ``dev_job_artifact`` event. A failure there is logged only.

        Args:
            job: The job, with ``repo`` and ``result_commit``.
            fence: The fence of the job's lease.

        Raises:
            DevJobRefusedError: ``no_result``, ``result_moved``, ``result_unreadable`` or
                ``page_not_utf8``.
        """
        # Imported here: the artifact tools import the service layer and the embedder.
        from personal_agent.tools.artifact_tools import artifact_write_executor

        if job.repo is None or job.result_commit is None:
            raise DevJobRefusedError("no_result")
        if is_toolchain_kind(job.kind):
            # A3.5: a toolchain job publishes no artifact. Nothing is preallocated, so the job has
            # no result artifact id. The supervisor then moves main and ends the job.
            log.info(
                "dev_job_no_artifact", job_id=str(job.id), kind=job.kind, trace_id=job.trace_id.hex
            )
            return
        slug = job.repo

        async def preallocate(conn: asyncpg.Connection) -> UUID:
            return await JobStore.preallocate_artifact(conn, fence.lease, uuid4())

        artifact_id = await fence.run("preallocate_artifact", preallocate)
        page, _, _ = await self._result_files(job, job.result_commit, with_tests=False)
        try:
            content = page.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DevJobRefusedError("page_not_utf8") from exc
        ctx = _PublishContext(
            user_id=job.user_id, session_id=job.session_id, trace_id=job.trace_id.hex
        )

        async def publish(conn: asyncpg.Connection) -> dict[str, object]:
            del conn
            return await artifact_write_executor(
                slug=slug,
                content_type=PAGE_CONTENT_TYPE,
                content=content,
                title=page_title(page),
                ctx=ctx,
                _commit_path="dev_agent",
                _artifact_id=artifact_id,
            )

        written = await fence.run("publish_artifact", publish)
        log.info(
            "dev_job_published",
            job_id=str(job.id),
            artifact_id=str(artifact_id),
            result_commit=job.result_commit,
            trace_id=job.trace_id.hex,
        )
        try:
            await self._notify(job, written)
        except Exception as exc:  # noqa: BLE001 — the page is published; the event is a notice
            log.warning(
                "dev_job_artifact_event_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
                trace_id=job.trace_id.hex,
            )

    async def advance_main(self, job: DevJob, fence: Fence) -> None:
        """Fast-forward ``main`` to the result, only if the result descends from it (D8.9).

        The job row gets ``main_moved``: ``true`` when ``main`` is at the result, ``false`` when
        ``main`` is not an ancestor of the result.

        Args:
            job: The job, with ``repo`` and ``result_commit``.
            fence: The fence of the job's lease.

        Raises:
            DevAgentRepoError: If the outcome is unknown (the push and the re-read failed). The
                column stays ``NULL``.
        """
        if job.repo is None or job.result_commit is None:
            return
        repo, result = job.repo, job.result_commit
        remote = await self._host.remote(repo)

        async def advance(conn: asyncpg.Connection) -> None:
            async with self._mirror() as mirror:
                head = await mirror.fetch(remote, f"refs/heads/{job_branch(job.id)}")
                if head != result:
                    raise DevAgentRepoError("the job branch is not at the result commit")
                moved = await fast_forward_main(mirror, remote, result)
            await JobStore.record(conn, fence.lease, main_moved=moved)
            log.info(
                "dev_job_main_advanced" if moved else "dev_job_main_not_moved",
                job_id=str(job.id),
                repo=repo,
                result_commit=result,
                trace_id=job.trace_id.hex,
            )

        await fence.run("advance_main", advance)


async def fast_forward_main(mirror: GitMirror, remote: GitRemote, result: str) -> bool:
    """Return whether ``main`` is at ``result`` after a fast-forward try (D8.9).

    The push is never forced, so GitHub refuses it if ``main`` moved since the fetch. After a
    failed push, ``main`` is read again: the push may have landed with a lost answer.

    Args:
        mirror: A mirror that holds ``result``.
        remote: The repo and its credential.
        result: The result commit.

    Returns:
        ``True`` when ``main`` is at ``result``, ``False`` when ``main`` is not its ancestor.

    Raises:
        DevAgentRepoError: If the outcome is unknown.
    """
    main = await mirror.fetch(remote, MAIN)
    if main == result:
        return True
    if main is not None and not await mirror.is_ancestor(main, result):
        return False
    try:
        await mirror.push(remote, result, MAIN)
        return True
    except DevAgentRepoError:
        again = await mirror.fetch(remote, MAIN)
        if again == result:
            return True
        if again is not None and not await mirror.is_ancestor(again, result):
            return False
        raise
