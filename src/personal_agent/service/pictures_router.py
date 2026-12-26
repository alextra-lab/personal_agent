"""Routes of the pictures in the chat (FRE-2006).

* ``GET /api/v1/sessions/{session_id}/pictures?trace_id=``  the picture places of one answer, in order
* ``GET /api/v1/pictures/{picture_id}``                      the WebP bytes of one picture

A picture belongs to the user whose turn made it. Only that user reads it: the check is the ``user_id``
of the row, never the visibility of the conversation, so a group conversation does not share its pictures.
For anyone else (and for a purged conversation, an expired row or a place with no bytes) the answer is
404, as for an id that never existed. With ``pictures_enabled`` off every route answers 404. A probe
identity reaches none of these routes (the allow-list of ``service.auth``).

The bytes are served as ``image/webp`` with ``nosniff`` and a locked-down CSP, ``Cache-Control: private``
so no shared cache keeps them. The list holds titles and links, never bytes.
"""

from __future__ import annotations

import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from personal_agent.config import settings
from personal_agent.pictures import store
from personal_agent.service.auth import RequestUser, get_request_user

router = APIRouter(tags=["pictures"])

_TRACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class PicturePlace(BaseModel):
    """One picture place of an answer.

    Attributes:
        id: The picture id. The bytes are at ``/api/v1/pictures/{id}`` when ``status`` is ``ok``.
        position: The place in the answer, from 1.
        subject: What the person asked for.
        title: The title of the result.
        site: The site name.
        link: The page that holds the picture.
        status: ``ok`` or ``failed`` (the place shows the title and the link only).
        width: Width of the stored picture, or ``None``.
        height: Height of the stored picture, or ``None``.
    """

    model_config = ConfigDict(frozen=True)

    id: UUID
    position: int
    subject: str
    title: str
    site: str
    link: str
    status: str
    width: int | None
    height: int | None


def _require_enabled() -> None:
    if not settings.pictures_enabled:
        raise HTTPException(status_code=404, detail="pictures are off")


@router.get("/api/v1/sessions/{session_id}/pictures")
async def list_pictures(
    session_id: UUID,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
    trace_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> list[PicturePlace]:
    """List the picture places of one answer of the caller's own conversation.

    Args:
        session_id: The conversation.
        request_user: The caller.
        trace_id: The turn that made the pictures (the trace id of the answer).

    Returns:
        The places in order. Empty when the caller has none for this answer (also another user's).

    Raises:
        HTTPException: 404 when pictures are off; 422 for a bad trace id.
    """
    _require_enabled()
    if not _TRACE_ID.fullmatch(trace_id):
        raise HTTPException(status_code=422, detail="bad trace id")
    metas = await store.list_for_answer(request_user.user_id, session_id, trace_id)
    return [
        PicturePlace(
            id=m.id,
            position=m.position,
            subject=m.subject,
            title=m.title,
            site=m.site,
            link=m.page_url,
            status=m.status,
            width=m.width,
            height=m.height,
        )
        for m in metas
    ]


@router.get("/api/v1/pictures/{picture_id}")
async def get_picture(
    picture_id: UUID,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> Response:
    """Serve one stored picture to its owner.

    Args:
        picture_id: The picture.
        request_user: The caller.

    Returns:
        The WebP bytes.

    Raises:
        HTTPException: 404 when pictures are off, or the picture is not the caller's, is gone, or
            holds no bytes.
    """
    _require_enabled()
    data = await store.read_bytes(request_user.user_id, picture_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return Response(
        content=data,
        media_type="image/webp",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": "inline",
        },
    )
