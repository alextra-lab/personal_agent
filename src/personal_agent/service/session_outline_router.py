"""The route of the outline of a conversation (FRE-2015).

``GET /api/sessions/{session_id}/outline`` returns the list that the app shows in its outline tab:
``{"items": [{"text", "done", "turn"?, "sub": [{"text", "done", "turn"?}]}]}``, or ``{"items": null}``
when the conversation has no outline. ``turn`` (FRE-2024) is the ``trace_id`` of the turn where a covered
item began: the app jumps to it. The route sends only turns that belong to this conversation. The route only reads. Every change goes by words, through the tool.

Only the owner of the conversation reads it. For any other caller the conversation does not exist:
the answer is 404, as for a conversation that was never made. A probe identity reaches the route
through no allow-list entry (403, as for every route that is not listed).

The log carries no item text.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from personal_agent.conversation_outline import to_json
from personal_agent.service import session_outline
from personal_agent.service.auth import RequestUser, get_request_user

router = APIRouter(prefix="/api/sessions/{session_id}/outline", tags=["outline"])


@router.get("")
async def get_outline(
    session_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> dict[str, Any]:
    """Return the outline of one of the caller's conversations.

    Args:
        session_id: The conversation.
        request_user: The caller.

    Returns:
        ``items``: the list, or ``None`` when the conversation has no outline.

    Raises:
        HTTPException: 404 when the conversation is not the caller's, or does not exist (also for an id
            that is not a UUID).
    """
    try:
        sid = UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    try:
        outline = await session_outline.read(sid, request_user.user_id, confined=True)
    except session_outline.NoSession:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    return {"items": None if outline is None else to_json(outline)}
