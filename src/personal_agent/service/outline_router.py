"""Routes of the living outline for the app (FRE-2004, stage 1: the server).

* ``GET    /api/outlines``                                  the outlines that the caller may read
* ``POST   /api/outlines``                                  make an outline
* ``PATCH  /api/outlines/{id}``                             change the title or the visibility (owner)
* ``GET    /api/outlines/{id}``                             the whole outline: every entry, every state
* ``POST   /api/outlines/{id}/changes``                     change by the owner: a list of operations
* ``GET    /api/outlines/{id}/entries/{n}/history``         every version of one entry
* ``POST   /api/outlines/{id}/changes/{change_id}/undo``    undo one change (owner)
* ``GET    /api/outlines/{id}/export?format=md|json``       the whole outline as a file

Who may do what: the owner reads and changes. When an outline is marked ``group``, every signed-in user
may read it (list, read, history, export), and only the owner changes it. For anyone else a private
outline does not exist: the routes answer 404, as for an outline that was never made. A probe identity
reaches none of these routes (the allow-list of ``service.auth``).

With ``outline_enabled`` off, ``GET /api/outlines`` answers ``enabled: false`` and every other route
answers 404, and no statement names a table.

A change by the owner uses the same rules as a change by the assistant (a stale version is refused, one
operation changes one entry), except that the owner speaks for themself: ``basis`` is not needed and
the owner may settle a contradiction.

Log lines carry counts and ids, never the text of an entry.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from personal_agent.config import settings
from personal_agent.outline import render, store
from personal_agent.outline.model import (
    MAX_OPS_PER_CALL,
    MAX_OUTLINE_TITLE_CHARS,
    OpInvalid,
    Visibility,
    parse_ops,
)
from personal_agent.outline.near import possible_pairs
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.trace import read_or_mint_trace_id

log = get_logger(__name__)

router = APIRouter(prefix="/api/outlines", tags=["outlines"])


class OutlineCreate(BaseModel):
    """Body of ``POST /api/outlines``."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_OUTLINE_TITLE_CHARS)
    visibility: Visibility = "private"


class OutlinePatch(BaseModel):
    """Body of ``PATCH /api/outlines/{id}``: the fields to change."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=MAX_OUTLINE_TITLE_CHARS)
    visibility: Visibility | None = None


class ChangeBody(BaseModel):
    """Body of ``POST /api/outlines/{id}/changes``."""

    model_config = ConfigDict(extra="forbid")

    ops: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_OPS_PER_CALL)


def _require_enabled() -> None:
    if not settings.outline_enabled:
        raise HTTPException(status_code=404, detail="outlines are off")


def _uuid(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="the outline id must be a valid UUID") from exc


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Outline not found")


def _error(exc: store.OutlineError) -> HTTPException:
    status = {
        "not_found": 404,
        "exists": 409,
        "later_change": 409,
        "nothing_to_undo": 409,
        "too_many_outlines": 409,
    }.get(exc.code, 422)
    return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


def _visible(change: store.ChangeRecord, access: store.Access) -> dict[str, Any]:
    """Return a change for the API. A reader of a group outline does not get the owner's conversation ids."""
    item = change.as_json()
    if access != "owner":
        item["session_id"] = None
        item["trace_id"] = None
    return item


def _file_name(title: str, suffix: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-")[:60] or "outline"
    return f"{stem}.{suffix}"


@router.get("")
async def list_outlines(
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """List the outlines that the caller may read: their own, and the group outlines of others.

    Args:
        request_user: The caller.

    Returns:
        ``enabled`` and ``outlines`` with the counts of each. ``mine`` tells the caller's own.
    """
    if not settings.outline_enabled:
        return {"enabled": False, "outlines": []}
    summaries = await store.list_outlines(request_user.user_id)
    return {"enabled": True, "outlines": [s.as_json() for s in summaries]}


@router.post("", status_code=201)
async def create_outline(
    body: OutlineCreate,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Make an outline for the caller.

    Args:
        body: The title and the visibility (``private`` by default).
        request_user: The caller.

    Returns:
        The new outline.

    Raises:
        HTTPException: 404 when the switch is off, 409 when the title exists or the limit is reached.
    """
    _require_enabled()
    try:
        row = await store.create_outline(request_user.user_id, body.title, body.visibility)
    except store.OutlineError as exc:
        raise _error(exc) from exc
    return row.as_json()


@router.patch("/{outline_id}")
async def update_outline(
    outline_id: str,
    body: OutlinePatch,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Change the title or the visibility of the caller's own outline.

    Args:
        outline_id: The outline.
        body: The fields to change.
        request_user: The caller.

    Returns:
        The outline after the change.

    Raises:
        HTTPException: 404 when the switch is off or the caller does not own the outline.
    """
    _require_enabled()
    try:
        row = await store.update_outline(
            request_user.user_id,
            _uuid(outline_id),
            title=body.title,
            visibility=body.visibility,
        )
    except store.OutlineError as exc:
        raise _error(exc) from exc
    return row.as_json()


@router.get("/{outline_id}")
async def read_outline(
    outline_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Return the whole outline: every entry in every state, and the order of the sections.

    Args:
        outline_id: The outline.
        request_user: The caller.

    Returns:
        ``outline``, ``sections`` (in order), ``entries`` and ``possible``. Each entry holds its ``id``,
        number ``n``, ``version`` and every field. ``possible`` lists the pairs of entries (``a``, ``b``)
        that look as if they cannot both be true and that nobody has answered.

    Raises:
        HTTPException: 404 when the switch is off, or the outline is not the caller's and not a group outline.
    """
    _require_enabled()
    oid = _uuid(outline_id)
    row = await store.get_outline(request_user.user_id, oid)
    entries = await store.load_entries(request_user.user_id, oid) if row else None
    if row is None or entries is None:
        raise _not_found()
    ordered = sorted(entries, key=lambda e: e.n)
    seen: dict[str, None] = {}
    for entry in ordered:
        if entry.kind == "entry" and entry.section:
            seen.setdefault(entry.section, None)
    return {
        "outline": row.as_json(),
        "sections": list(seen),
        "entries": [render.entry_export(e) for e in ordered],
        "possible": [{"a": a.n, "b": b.n} for a, b in possible_pairs(ordered)],
    }


@router.post("/{outline_id}/changes")
async def change_outline(
    outline_id: str,
    body: ChangeBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Change the outline as its owner: a list of operations, one entry each.

    Args:
        outline_id: The outline.
        body: The operations. An entry that exists needs the version that the page read (``v``).
        request_user: The caller.

    Returns:
        ``results`` (one for each operation, applied or refused with a reason) and ``applied``.

    Raises:
        HTTPException: 404 when the switch is off or the caller does not own the outline, 422 for a bad list.
    """
    _require_enabled()
    try:
        parsed = parse_ops(body.ops)
    except OpInvalid as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    call = await store.apply_ops(
        request_user.user_id,
        _uuid(outline_id),
        parsed,
        author="owner",
        session_id=None,
        trace_id=read_or_mint_trace_id(),
    )
    if call is None:
        raise _not_found()
    return {
        "applied": call.applied,
        "refused": len(call.results) - call.applied,
        "results": [r.as_json() for r in call.results],
    }


@router.get("/{outline_id}/entries/{n}/history")
async def entry_history(
    outline_id: str,
    n: int,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Return every version of one entry, newest first, with who changed it and why.

    Args:
        outline_id: The outline.
        n: The entry number.
        request_user: The caller.

    Returns:
        ``n`` and ``changes``. Each change holds the complete old and new value, the author
        (``owner`` or ``assistant``), the conversation id (empty when the conversation was deleted),
        the turn id, the reason and the time.

    Raises:
        HTTPException: 404 when the switch is off or the caller has no access.
    """
    _require_enabled()
    oid = _uuid(outline_id)
    row = await store.get_outline(request_user.user_id, oid)
    changes = await store.history(request_user.user_id, oid, n) if row else None
    if row is None or changes is None:
        raise _not_found()
    return {"n": n, "changes": [_visible(c, row.access) for c in changes]}


@router.post("/{outline_id}/changes/{change_id}/undo")
async def undo_change(
    outline_id: str,
    change_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Undo one change of the caller's own outline.

    The old value comes back as a new version, and the change log keeps both. A change that is not the
    latest of its entry is refused: undo the later change first.

    Args:
        outline_id: The outline.
        change_id: The change to reverse.
        request_user: The caller.

    Returns:
        The entry after the undo.

    Raises:
        HTTPException: 404 when the switch is off, the caller does not own the outline or the change
            is unknown. 409 ``later_change`` or ``nothing_to_undo``.
    """
    _require_enabled()
    try:
        entry = await store.undo(
            request_user.user_id,
            _uuid(outline_id),
            _uuid(change_id),
            trace_id=read_or_mint_trace_id(),
        )
    except store.OutlineError as exc:
        raise _error(exc) from exc
    return {"entry": render.entry_export(entry)}


@router.get("/{outline_id}/export")
async def export_outline(
    outline_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
    format: Annotated[str, Query(pattern="^(md|json)$")] = "md",  # noqa: A002
) -> Response:
    """Export the whole outline as a file: Markdown for reading, JSON for everything.

    The JSON holds every entry in every state, with ids, versions and links, and the change log.

    Args:
        outline_id: The outline.
        request_user: The caller.
        format: ``md`` (the default) or ``json``.

    Returns:
        The file, as an attachment.

    Raises:
        HTTPException: 404 when the switch is off or the caller has no access.
    """
    _require_enabled()
    oid = _uuid(outline_id)
    row = await store.get_outline(request_user.user_id, oid)
    entries = await store.load_entries(request_user.user_id, oid) if row else None
    if row is None or entries is None:
        raise _not_found()
    if format == "json":
        changes = await store.all_changes(request_user.user_id, oid) or []
        body = json.dumps(
            {
                "outline": row.as_json(),
                "entries": [render.entry_export(e) for e in sorted(entries, key=lambda e: e.n)],
                "possible": render.possible_export(entries),
                "changes": [_visible(c, row.access) for c in changes],
            },
            ensure_ascii=False,
            indent=2,
        )
        media, name = "application/json", _file_name(row.title, "json")
    else:
        body = render.to_markdown(row.title, entries)
        media, name = "text/markdown; charset=utf-8", _file_name(row.title, "md")
    log.info("outline_exported", outline_id=str(oid), format=format, entries=len(entries))
    return Response(
        content=body,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
