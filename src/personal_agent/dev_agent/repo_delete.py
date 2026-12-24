"""The owner deletes the repo of an old job, and lists the repos of the old jobs (ADR-0159 D8.3).

FRE-1976. The owner's tap is the only way in: the Delete button of the job card and of the project
list. No tool, no model path and no timer reaches this code. The caller names a job, never a repo.
The repo comes from the ``dev_jobs`` row, and the row must belong to the caller.

One delete, in order:

1. Read the job row of this owner. No row, or a row with no repo: ``not_found``. A row that is
   marked already: ``already_deleted``.
2. Refuse ``job_active`` while a job that is not at an end state names the repo, in ``repo`` or in
   ``planned_repo`` (a queued fix job holds only the second).
3. Ask GitHub to delete the repo. No database transaction stays open during the call.
4. Only after GitHub says ``deleted`` or ``already_gone`` (404), set ``repo_deleted_at`` on every
   job row of this owner that names the repo. A fix job keeps the repo of the job that built the
   page, so more than one row can name it.

A refusal by GitHub writes nothing. The 404 rule is also the way back from a delete that GitHub did
and the database did not record: the next tap finds no repo, and marks the rows.

The job row, its cost and its history stay. A published page stays too: it is an artifact of its
own.

FRE-1975: a Rust job can hold a program for download (``dev_job_programs`` and one object for each
row). The delete removes it between step 3 and step 4:

3b. Delete the object of each program of the owner's rows that name the repo. A failure gives
    ``program_failed`` and changes nothing, so the rows are not marked while a download is left.
    Deleting an object that is gone is no error, so the next tap, which finds no repo at GitHub
    (``already_gone``), repeats it safely.
4.  The program rows go in the same statement that sets ``repo_deleted_at``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.dev_agent.github_app import RepoDeleteRefused
from personal_agent.dev_agent.jobs import ACTIVE_STATES, END_STATES
from personal_agent.dev_agent.program_file import program_r2_key
from personal_agent.exceptions import DevAgentRepoError
from personal_agent.storage.artifact_store import ArtifactStoreError

log = structlog.get_logger(__name__)

#: How many jobs the list returns at most.
LIST_LIMIT = 200

DeleteResult = Literal[
    "deleted",
    "already_gone",
    "not_found",
    "already_deleted",
    "job_active",
    "org_policy",
    "not_private",
    "github_failed",
    "program_failed",
]

_END_STATE_VALUES: list[str] = sorted(state.value for state in END_STATES)
_ACTIVE_STATE_VALUES: list[str] = sorted(state.value for state in ACTIVE_STATES)


class RepoDeleter(Protocol):
    """What the delete needs of GitHub. :class:`GitHubAppHost` in production."""

    async def delete_repo(self, name: str) -> Literal["deleted", "already_gone"]:
        """Delete the repo, or report that GitHub has none of that name."""
        ...


class ProgramDeleter(Protocol):
    """What the delete needs of the object store. :class:`R2ArtifactStore` in production."""

    async def delete(self, r2_key: str, *, trace_id: str | None = None) -> None:
        """Delete the object. A missing object is no error."""
        ...


@dataclass(frozen=True)
class DeleteOutcome:
    """What a delete did.

    Attributes:
        result: ``deleted`` and ``already_gone`` (GitHub had no such repo) mark the rows. Every
            other result changed nothing.
        repo: The repo that the job row names, once it was read.
        deleted_at: The date that the rows got, for the two results above.
        detail: For ``org_policy``, ``not_private`` and ``github_failed``: a text with the HTTP
            status and no response body.
    """

    result: DeleteResult
    repo: str | None = None
    deleted_at: datetime | None = None
    detail: str | None = None


@dataclass(frozen=True)
class OwnerJobRepo:
    """One row of the project list: a job of the owner that has a repo.

    Attributes:
        job_id: The job.
        kind: ``page``, ``python``, ``rust`` or ``go``.
        mode: ``build`` or ``fix``.
        state: The job's state.
        repo: The repo name.
        created_at: When the job was created.
        ended_at: When it ended, or ``None``.
        repo_deleted_at: When the owner deleted the repo, or ``None``.
        spend_usd: The job's spend as a decimal string, or ``None`` while unknown.
        can_delete: Whether a delete is allowed now: the job ended, the repo is not deleted, and
            no active job names it.
    """

    job_id: UUID
    kind: str
    mode: str
    state: str
    repo: str
    created_at: datetime
    ended_at: datetime | None
    repo_deleted_at: datetime | None
    spend_usd: str | None
    can_delete: bool


#: A job that is not at an end state and names the repo $1. ``repo`` is set by ``prepare``;
#: ``planned_repo`` is what the approved card showed, and it is all that a queued fix job holds.
_ACTIVE_NAMING = """
    SELECT 1 FROM dev_jobs
     WHERE (repo = $1 OR planned_repo = $1) AND state = ANY($2::text[])
     LIMIT 1
"""

_LIST_SQL = """
    SELECT j.id, j.kind, j.mode, j.state, j.repo, j.created_at, j.ended_at, j.repo_deleted_at,
           j.spend_usd,
           (j.state = ANY($3::text[]) AND j.repo_deleted_at IS NULL AND NOT EXISTS (
               SELECT 1 FROM dev_jobs a
                WHERE (a.repo = j.repo OR a.planned_repo = j.repo) AND a.state = ANY($4::text[])
           )) AS can_delete
      FROM dev_jobs j
     WHERE j.user_id = $1 AND j.repo IS NOT NULL
     ORDER BY j.created_at DESC
     LIMIT $2
"""


async def list_owner_repos(
    pool: asyncpg.Pool, *, user_id: UUID, limit: int = LIST_LIMIT
) -> list[OwnerJobRepo]:
    """List the jobs of one owner that have a repo, newest first.

    Args:
        pool: The gateway's pool.
        user_id: The owner. No other user's job is read.
        limit: The most rows to return.

    Returns:
        One entry for each job, a deleted one included.
    """
    rows = await pool.fetch(_LIST_SQL, user_id, limit, _END_STATE_VALUES, _ACTIVE_STATE_VALUES)
    return [
        OwnerJobRepo(
            job_id=row["id"],
            kind=row["kind"],
            mode=row["mode"],
            state=row["state"],
            repo=row["repo"],
            created_at=row["created_at"],
            ended_at=row["ended_at"],
            repo_deleted_at=row["repo_deleted_at"],
            spend_usd=None if row["spend_usd"] is None else str(row["spend_usd"]),
            can_delete=row["can_delete"],
        )
        for row in rows
    ]


async def delete_job_repo(
    pool: asyncpg.Pool,
    host: RepoDeleter,
    *,
    job_id: UUID,
    user_id: UUID,
    now: datetime,
    programs: ProgramDeleter | None = None,
) -> DeleteOutcome:
    """Delete the repo that one job row of this owner names, and mark the owner's rows of it.

    Args:
        pool: The gateway's pool.
        host: GitHub.
        job_id: The job that the owner tapped.
        user_id: The owner of the connection. The row must be this user's.
        now: The instant of the request. It becomes ``repo_deleted_at``.
        programs: The object store. A repo whose jobs hold a program is deleted only when this
            deletes the program first. ``None`` is right for a deployment with no object store,
            where no program exists.

    Returns:
        The outcome. Only ``deleted`` and ``already_gone`` changed the rows.
    """
    row = await pool.fetchrow(
        "SELECT repo, repo_deleted_at FROM dev_jobs WHERE id = $1 AND user_id = $2",
        job_id,
        user_id,
    )
    if row is None or row["repo"] is None:
        return DeleteOutcome("not_found")
    repo: str = row["repo"]
    if row["repo_deleted_at"] is not None:
        return DeleteOutcome("already_deleted", repo=repo, deleted_at=row["repo_deleted_at"])
    if await pool.fetchval(_ACTIVE_NAMING, repo, _ACTIVE_STATE_VALUES):
        return DeleteOutcome("job_active", repo=repo)
    try:
        answer = await host.delete_repo(repo)
    except ValueError:
        # The name in the row does not follow the convention. Nothing was sent.
        log.warning("dev_job_repo_delete_bad_name", job_id=str(job_id), trace_id=None)
        return DeleteOutcome("not_found")
    except RepoDeleteRefused as exc:
        log.warning(
            "dev_job_repo_delete_refused", job_id=str(job_id), reason=exc.reason, trace_id=None
        )
        # The reasons conflict, redirect and failed all read "GitHub could not delete it".
        match exc.reason:
            case "org_policy":
                result: DeleteResult = "org_policy"
            case "not_private":
                result = "not_private"
            case _:
                result = "github_failed"
        return DeleteOutcome(result, repo=repo, detail=str(exc))
    except DevAgentRepoError as exc:
        log.warning("dev_job_repo_delete_failed", job_id=str(job_id), trace_id=None)
        return DeleteOutcome("github_failed", repo=repo, detail=str(exc))
    # FRE-1975: the programs go before the rows are marked. A mark never says "deleted" while a
    # download is left.
    if not await _delete_programs(pool, programs, user_id=user_id, repo=repo, job_id=job_id):
        return DeleteOutcome("program_failed", repo=repo)
    # One statement: the program rows go in the same step that marks the repo as deleted.
    marked = await pool.execute(
        "WITH gone AS ("
        " DELETE FROM dev_job_programs WHERE job_id IN"
        "  (SELECT id FROM dev_jobs WHERE user_id = $1 AND repo = $2))"
        " UPDATE dev_jobs SET repo_deleted_at = $3"
        " WHERE user_id = $1 AND repo = $2 AND repo_deleted_at IS NULL",
        user_id,
        repo,
        now,
    )
    log.info(
        "dev_job_repo_deleted",
        job_id=str(job_id),
        repo=repo,
        already_gone=answer == "already_gone",
        rows_marked=marked,
        trace_id=None,
    )
    return DeleteOutcome(answer, repo=repo, deleted_at=now)


async def _delete_programs(
    pool: asyncpg.Pool,
    programs: ProgramDeleter | None,
    *,
    user_id: UUID,
    repo: str,
    job_id: UUID,
) -> bool:
    """Delete the object of each program of the owner's jobs that name ``repo``.

    Args:
        pool: The gateway's pool.
        programs: The object store, or ``None`` when the deployment has none.
        user_id: The owner. The key is built from this id, never from a stored name.
        repo: The repo that the owner deletes.
        job_id: The job that the owner tapped, for the log.

    Returns:
        ``True`` when no program is left, ``False`` when an object could not be deleted.
    """
    rows = await pool.fetch(
        "SELECT p.job_id, p.system FROM dev_job_programs p JOIN dev_jobs j ON j.id = p.job_id"
        " WHERE j.user_id = $1 AND j.repo = $2",
        user_id,
        repo,
    )
    if not rows:
        return True
    if programs is None:
        log.warning("dev_job_program_delete_no_store", job_id=str(job_id), trace_id=None)
        return False
    for row in rows:
        try:
            await programs.delete(program_r2_key(user_id, row["job_id"], row["system"]))
        except (ArtifactStoreError, ValueError) as exc:
            log.warning(
                "dev_job_program_delete_failed",
                job_id=str(job_id),
                error_type=type(exc).__name__,
                trace_id=None,
            )
            return False
    return True
