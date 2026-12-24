"""The owner's list of old coding jobs, and the delete of a job's repo (ADR-0159 D8.3, FRE-1976).

* ``GET /api/v1/dev-jobs`` lists the caller's jobs that have a repo.
* ``DELETE /api/v1/dev-jobs/{job_id}/repo`` deletes the repo that the job row names, and the
  program that the job holds for download.
* ``GET /api/v1/dev-jobs/{job_id}/programs/{system}`` downloads the program that a finished Rust job
  built (FRE-1975).

All need a verified identity (``get_request_user``). The probe identity never gets here: the
route is not on its list. The delete takes the job id and nothing else. The repo comes from the
caller's own job row (:func:`personal_agent.dev_agent.repo_delete.delete_job_repo`), so a client
cannot name a repo. No tool and no model path calls this module: only the owner's tap does.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

import asyncpg  # type: ignore[import-untyped]
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from personal_agent.dev_agent.github_app import GitHubAppHost
from personal_agent.dev_agent.job_card import card_context
from personal_agent.dev_agent.program_file import KNOWN_SYSTEMS, program_r2_key
from personal_agent.dev_agent.repo_delete import (
    LIST_LIMIT,
    DeleteOutcome,
    delete_job_repo,
    list_owner_repos,
)
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.storage import get_artifact_store
from personal_agent.storage.artifact_store import ArtifactStoreError

log = structlog.get_logger(__name__)

router = APIRouter(tags=["dev-jobs"])

_NOT_AVAILABLE = "The coding agent is not running on this deployment."


class DevJobRepoItem(BaseModel):
    """One job of the owner that has a repo."""

    model_config = ConfigDict(frozen=True)

    job_id: UUID
    kind: str
    mode: str
    state: str
    repo: str
    #: The link to the repo. ``None`` once the repo is deleted.
    repo_url: str | None
    created_at: datetime
    ended_at: datetime | None
    repo_deleted_at: datetime | None
    spend_usd: str | None
    can_delete: bool


class DevJobRepoList(BaseModel):
    """Response body of ``GET /api/v1/dev-jobs``."""

    model_config = ConfigDict(frozen=True)

    items: list[DevJobRepoItem]


class RepoDeleteResponse(BaseModel):
    """Response body of a delete that marked the job rows."""

    model_config = ConfigDict(frozen=True)

    result: Literal["deleted", "already_gone"]
    repo: str
    repo_deleted_at: datetime
    message: str


#: The status and the text of each result that changed nothing. ``{detail}`` is the HTTP status
#: line of GitHub's refusal, with no response body.
_REFUSALS: dict[str, tuple[int, str]] = {
    "not_found": (404, "No repo of yours matches this job."),
    "already_deleted": (409, "This repo is deleted already."),
    "job_active": (409, "A job that uses this repo has not ended. Try again when it ends."),
    "org_policy": (
        502,
        "GitHub refused the deletion. The organization may block it. Nothing changed. {detail}",
    ),
    "not_private": (
        502,
        "The repo is not a private repo of the organization. Nothing was deleted.",
    ),
    "github_failed": (502, "GitHub could not delete the repo. Nothing changed. {detail}"),
    "program_failed": (
        502,
        "The repo is gone from GitHub, but the program file could not be deleted. "
        "The project is not marked as deleted. Try again.",
    ),
}


def _runtime() -> tuple[asyncpg.Pool, GitHubAppHost]:
    """Return the running supervisor's pool and repo host.

    Raises:
        HTTPException: 503 when no supervisor runs, or GitHub is not set up.
    """
    from personal_agent.dev_agent.gateway import (  # noqa: PLC0415 — gateway imports the transport
        running_pool,
        running_repo_host,
    )

    pool, host = running_pool(), running_repo_host()
    if pool is None or host is None:
        raise HTTPException(status_code=503, detail=_NOT_AVAILABLE)
    return pool, host


def _pool() -> asyncpg.Pool:
    from personal_agent.dev_agent.gateway import running_pool  # noqa: PLC0415

    pool = running_pool()
    if pool is None:
        raise HTTPException(status_code=503, detail=_NOT_AVAILABLE)
    return pool


@router.get("/api/v1/dev-jobs", response_model=DevJobRepoList)
async def list_dev_jobs(
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
    k: int = Query(LIST_LIMIT, ge=1, le=LIST_LIMIT),
) -> DevJobRepoList:
    """List the caller's jobs that have a repo, newest first.

    Args:
        request_user: The verified caller. Only this user's jobs are read.
        k: The most rows to return.

    Returns:
        The jobs. A job whose repo was deleted stays, with its date and no link.
    """
    pool = _pool()
    base = card_context().repo_base_url
    items = await list_owner_repos(pool, user_id=request_user.user_id, limit=k)
    return DevJobRepoList(
        items=[
            DevJobRepoItem(
                job_id=item.job_id,
                kind=item.kind,
                mode=item.mode,
                state=item.state,
                repo=item.repo,
                repo_url=f"{base}/{item.repo}" if base and item.repo_deleted_at is None else None,
                created_at=item.created_at,
                ended_at=item.ended_at,
                repo_deleted_at=item.repo_deleted_at,
                spend_usd=item.spend_usd,
                can_delete=item.can_delete,
            )
            for item in items
        ]
    )


def _refusal(outcome: DeleteOutcome) -> HTTPException:
    status, text = _REFUSALS[outcome.result]
    return HTTPException(
        status_code=status, detail=text.format(detail=outcome.detail or "").strip()
    )


@router.delete("/api/v1/dev-jobs/{job_id}/repo", response_model=RepoDeleteResponse)
async def delete_dev_job_repo(
    job_id: UUID,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> RepoDeleteResponse:
    """Delete the repo that the caller's job row names, and mark the rows.

    The request has no body, and a body is ignored. The server finds the repo from the job row.

    Args:
        job_id: The job that the owner tapped.
        request_user: The verified caller. The job must be this user's.

    Returns:
        The result. ``already_gone`` means that GitHub had no such repo, and the rows were marked.

    Raises:
        HTTPException: 404 (no such job of the caller, or it has no repo), 409 (deleted already, or
            a job that uses the repo has not ended), 502 (GitHub refused or failed; nothing
            changed), 503 (the coding agent is not running).
    """
    pool, host = _runtime()
    outcome = await delete_job_repo(
        pool,
        host,
        job_id=job_id,
        user_id=request_user.user_id,
        now=datetime.now(timezone.utc),
        programs=get_artifact_store(),
    )
    if outcome.result not in ("deleted", "already_gone") or outcome.deleted_at is None:
        raise _refusal(outcome)
    repo = outcome.repo or ""
    message = (
        f"GitHub no longer had the repo {repo}. It is marked as deleted."
        if outcome.result == "already_gone"
        else f"Deleted the repo {repo}."
    )
    return RepoDeleteResponse(
        result=outcome.result,
        repo=repo,
        repo_deleted_at=outcome.deleted_at,
        message=message,
    )


# FRE-1975: the download of a program that a finished job built.

_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PROGRAM_SQL = """
    SELECT g.file_name, g.size_bytes, g.sha256
      FROM dev_job_programs g JOIN dev_jobs j ON j.id = g.job_id
     WHERE g.job_id = $1 AND g.system = $2 AND j.user_id = $3
       AND j.state = 'succeeded' AND j.repo_deleted_at IS NULL
"""


@router.get(
    "/api/v1/dev-jobs/{job_id}/programs/{system}",
    responses={
        200: {
            "content": {"application/octet-stream": {}},
            "description": "The program as an attachment.",
        },
        404: {"description": "No such program of the caller, or the job did not succeed."},
        502: {"description": "The stored file does not match its recorded hash."},
        503: {"description": "No supervisor, or no object store on this deployment."},
    },
)
async def download_dev_job_program(
    job_id: UUID,
    system: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> Response:
    """Serve the program that the caller's job built, as an attachment (FRE-1975).

    Only the owner of a job that succeeded can download, and only while the repo is not deleted.
    The response is an attachment with a content type that a browser never shows or runs in the
    page (``application/octet-stream``, ``nosniff``). There is no public link and no share link.
    The bytes are hashed again before they leave, and they must match the hash that the gateway
    recorded when it took the file from the check.

    Args:
        job_id: The job.
        system: The system of the program, for example ``linux-x86_64``.
        request_user: The verified caller. The job must be this user's.

    Returns:
        The file bytes with the download headers.

    Raises:
        HTTPException: 404, 502 or 503 as listed in the route responses.
    """
    if system not in KNOWN_SYSTEMS:
        raise HTTPException(status_code=404, detail="No such program.")
    pool = _pool()
    row = await pool.fetchrow(_PROGRAM_SQL, job_id, system, request_user.user_id)
    if row is None or not _FILE_NAME.fullmatch(row["file_name"]):
        raise HTTPException(status_code=404, detail="No such program.")
    store = get_artifact_store()
    if store is None:
        raise HTTPException(status_code=503, detail=_NOT_AVAILABLE)
    key = program_r2_key(request_user.user_id, job_id, system)
    try:
        body = await store.get(key)
    except ArtifactStoreError as exc:
        log.warning("dev_job_program_read_failed", job_id=str(job_id), trace_id=None)
        raise HTTPException(status_code=502, detail="The program could not be read.") from exc
    digest = hashlib.sha256(body).hexdigest()
    if digest != row["sha256"] or len(body) != row["size_bytes"]:
        log.error("dev_job_program_hash_mismatch", job_id=str(job_id), trace_id=None)
        raise HTTPException(
            status_code=502, detail="The stored program does not match its recorded hash."
        )
    log.info(
        "dev_job_program_download",
        job_id=str(job_id),
        user_id=str(request_user.user_id),
        system=system,
        size=len(body),
        trace_id=None,
    )
    return Response(
        content=body,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{row["file_name"]}"',
            "X-Content-Type-Options": "nosniff",
            "X-Content-SHA256": digest,
            "Cache-Control": "private, no-store",
        },
    )
