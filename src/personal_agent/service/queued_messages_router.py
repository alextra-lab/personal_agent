"""Routes for the messages that the owner sends while a turn runs (FRE-1997, stages 1 and 2).

* ``GET    /api/sessions/{id}/queued-messages``        the open list, and whether a turn is open
* ``POST   /api/sessions/{id}/queued-messages``        queue a message (idempotent on ``client_msg_id``)
* ``PATCH  /api/sessions/{id}/queued-messages/{mid}``  change the text or the mode of a waiting or draft message
* ``DELETE /api/sessions/{id}/queued-messages/{mid}``  delete a waiting or draft message
* ``POST   /api/sessions/{id}/queued-messages/send``   send the drafts

The behaviour lives in :mod:`personal_agent.service.queued_messages`. With
``queued_messages_enabled`` off, ``GET`` answers ``enabled: false`` and every other route answers 404,
and no statement names the table. A probe identity reaches none of these routes (the allow-list of
``service.auth`` refuses them with 403).

Every route answers with the whole open list (``items``), so the client replaces its list and does
not have to merge.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from personal_agent.config import settings
from personal_agent.service import queued_messages as queue
from personal_agent.service.auth import RequestUser, get_request_user
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.trace import read_or_mint_trace_id

log = get_logger(__name__)

router = APIRouter(prefix="/api/sessions/{session_id}/queued-messages", tags=["queued-messages"])


class AttachmentIn(BaseModel):
    """One completed upload, as the composer sends it."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=1, max_length=64)
    content_type: str = Field(min_length=1, max_length=100)
    title: str = Field(max_length=255)


class EnqueueBody(BaseModel):
    """Body of ``POST``: one message to queue."""

    model_config = ConfigDict(extra="forbid")

    client_msg_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=1, max_length=queue.MAX_TEXT_CHARS)
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=queue.MAX_ATTACHMENTS)
    # FRE-1997, stage 2: when the message is read. ``None``: the server decides (the running turn, when
    # the kept results are on and the message has no attachment; else the end of the turn).
    mode: Literal["running_turn", "after_turn"] | None = None
    # FRE-1997: the place of this send, as an ordinary send carries it. The position is checked
    # again against the owner's consent when the turn that takes the message starts.
    client_timezone: str | None = Field(default=None, max_length=64)
    client_position: str | None = Field(default=None, max_length=512)


class EditBody(BaseModel):
    """Body of ``PATCH``: the new text, the new mode, or both."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, min_length=1, max_length=queue.MAX_TEXT_CHARS)
    mode: Literal["running_turn", "after_turn"] | None = None


class QueueList(BaseModel):
    """The open list of a session.

    Attributes:
        enabled: ``False`` when the switch is off. The client then shows no queue.
        turn_open: ``True`` when a turn holds the session.
        midturn_enabled: ``True`` when a running turn can read a waiting message at a safe point
            (stage 2). The client then offers the choice of the mode.
        items: The waiting and draft messages, and the messages that a turn took and no call has
            returned for yet, oldest first.
    """

    enabled: bool
    turn_open: bool
    items: list[dict[str, object]]
    midturn_enabled: bool = False


class QueueChange(BaseModel):
    """The answer of a route that changed the list.

    Attributes:
        item: The message that the route stored or changed, when there is one.
        items: The open list after the change.
        started: ``True`` when the route started a turn (``send`` with no turn open).
    """

    item: dict[str, object] | None = None
    items: list[dict[str, object]]
    started: bool = False


def _session_uuid(session_id: str) -> UUID:
    try:
        return UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="session_id must be a valid UUID") from exc


def _require_enabled() -> None:
    if not settings.queued_messages_enabled:
        raise HTTPException(status_code=404, detail="queued messages are off")


def _midturn_enabled() -> bool:
    """Whether the running turn may read a waiting message (the kept results are on)."""
    return settings.queued_messages_enabled and settings.conversation_keep_tool_results


async def _owns_session(session_id: UUID, user_id: UUID) -> bool:
    """Return whether the session exists and belongs to the caller."""
    async with AsyncSessionLocal() as db:
        found = (
            await db.execute(
                text("SELECT 1 FROM sessions WHERE session_id = :sid AND user_id = :uid"),
                {"sid": session_id, "uid": user_id},
            )
        ).first()
    return found is not None


async def _require_owned_session(session_id: UUID, user_id: UUID) -> None:
    """Refuse with 404 when the session does not exist or is not the caller's."""
    if not await _owns_session(session_id, user_id):
        raise HTTPException(status_code=404, detail="Session not found")


async def _open_items(session_id: UUID, user_id: UUID) -> list[dict[str, object]]:
    return [m.as_json() for m in await queue.list_open(session_id, user_id)]


@router.get("", response_model=QueueList)
async def list_queued(
    session_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> QueueList:
    """Return the open list of the session.

    A waiting message that no live turn can take (the turn died before it could decide) becomes a
    draft here, so a reload shows the truth and nothing waits for ever.

    Args:
        session_id: The session.
        request_user: The caller.

    Returns:
        The list, with ``enabled`` and ``turn_open``.
    """
    sid = _session_uuid(session_id)
    if not settings.queued_messages_enabled:
        return QueueList(enabled=False, turn_open=False, items=[])
    # A session that is not the caller's, and a session that has no row yet (a new conversation),
    # answer the same: no turn, no items. The answer never tells whether a turn runs on another
    # user's session.
    owned = await _owns_session(sid, request_user.user_id)
    async with queue.session_lock(session_id):
        turn_open = owned and queue.is_open(session_id)
        if owned and not turn_open:
            await queue.hold_waiting(sid, request_user.user_id)
            await queue.settle_unread(sid, request_user.user_id)
        items = await _open_items(sid, request_user.user_id) if owned else []
    return QueueList(
        enabled=True, turn_open=turn_open, items=items, midturn_enabled=_midturn_enabled()
    )


@router.post("", response_model=QueueChange)
async def enqueue_message(
    session_id: str,
    body: EnqueueBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> QueueChange:
    """Queue a message while a turn runs.

    The same ``client_msg_id`` gives the same row: a double tap and a retry after a dropped
    connection never queue a message twice, also after a turn took it. With no turn open the route
    answers 409 ``no_turn_running`` and stores nothing: the client sends the message as an
    ordinary message.

    Args:
        session_id: The session.
        body: The message.
        request_user: The caller.

    Returns:
        The stored row and the open list.

    Raises:
        HTTPException: 404 when the switch is off or the session is not the caller's, 409
            ``no_turn_running`` or ``queue_full``, 422 for an empty text.
    """
    _require_enabled()
    sid = _session_uuid(session_id)
    content = body.text.strip()
    if not content:
        raise HTTPException(status_code=422, detail="text must not be empty")
    await _require_owned_session(sid, request_user.user_id)
    async with queue.session_lock(session_id):
        existing = await queue.find(sid, request_user.user_id, body.client_msg_id)
        if existing is not None:
            return QueueChange(
                item=existing.as_json(), items=await _open_items(sid, request_user.user_id)
            )
        if not queue.is_open(session_id):
            raise HTTPException(status_code=409, detail="no_turn_running")
        try:
            stored = await queue.enqueue(
                sid,
                request_user.user_id,
                body.client_msg_id,
                content,
                [a.model_dump() for a in body.attachments],
                {
                    k: v
                    for k, v in (
                        ("client_timezone", body.client_timezone),
                        ("client_position", body.client_position),
                    )
                    if v
                },
                # A message with attachments only waits for the end of the turn: the model call
                # routes by the attachments of its request on each pass.
                "running_turn"
                if _midturn_enabled() and body.mode != "after_turn" and not body.attachments
                else "after_turn",
            )
        except queue.QueueFull as exc:
            raise HTTPException(status_code=409, detail="queue_full") from exc
        except IntegrityError as exc:
            # The session was deleted after the check of the owner: the foreign key refused the row.
            raise HTTPException(status_code=404, detail="Session not found") from exc
        items = await _open_items(sid, request_user.user_id)
    log.info("queue_message_queued", session_id=session_id, queue_open=len(items))
    return QueueChange(item=stored.as_json(), items=items)


@router.post("/send", response_model=QueueChange)
async def send_drafts(
    session_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> QueueChange:
    """Send the drafts: they become waiting messages, and a turn starts at once if none runs.

    With a turn open, the drafts wait for it as any waiting message does (and become drafts again
    if it ends badly). With no turn open, one turn takes all of them.

    Args:
        session_id: The session.
        request_user: The caller.

    Returns:
        The open list, and whether a turn started.

    Raises:
        HTTPException: 404 when the switch is off or the session is not the caller's, 500 when the
            turn could not start (the messages are drafts again).
    """
    _require_enabled()
    sid = _session_uuid(session_id)
    await _require_owned_session(sid, request_user.user_id)
    started = False
    async with queue.session_lock(session_id):
        await queue.release_drafts(sid, request_user.user_id)
        token = queue.reserve(session_id)
        if token is not None:
            # No turn holds the session: this route starts the turn, and holds the mark meanwhile.
            try:
                trace_id = await queue.get_turn_starter()(
                    queue.TurnLaunch(
                        session_id=session_id,
                        user_id=request_user.user_id,
                        user_email=request_user.email,
                        user_display_name=request_user.display_name,
                        probe_turn=request_user.is_probe,
                        client_timezone=None,
                    )
                )
            except Exception as exc:
                log.exception(
                    "queue_send_drafts_failed",
                    session_id=session_id,
                    trace_id=read_or_mint_trace_id(),
                )
                queue.close_mark(session_id, token)
                await queue.hold_waiting(sid, request_user.user_id)
                raise HTTPException(status_code=500, detail="could not start the turn") from exc
            if trace_id is None:
                queue.close_mark(session_id, token)
            else:
                queue.mark_open(session_id, trace_id)
                started = True
        items = await _open_items(sid, request_user.user_id)
    return QueueChange(items=items, started=started)


@router.patch("/{message_id}", response_model=QueueChange)
async def edit_message(
    session_id: str,
    message_id: str,
    body: EditBody,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> QueueChange:
    """Change the text or the mode of a waiting or draft message.

    Args:
        session_id: The session.
        message_id: The row id.
        body: The new text, the new mode, or both.
        request_user: The caller.

    Returns:
        The changed row and the open list.

    Raises:
        HTTPException: 404 when the switch is off or no such message exists, 409 ``delivered``
            when a turn took the message already, 409 ``attachments`` or ``mode_unavailable`` for
            a mode that the message or the server cannot have, 422 for an empty body or text.
    """
    _require_enabled()
    sid = _session_uuid(session_id)
    mid = _session_uuid(message_id)
    content = body.text.strip() if body.text is not None else None
    if content is None and body.mode is None:
        raise HTTPException(status_code=422, detail="text or mode is required")
    if content is not None and not content:
        raise HTTPException(status_code=422, detail="text must not be empty")
    if body.mode == "running_turn" and not _midturn_enabled():
        raise HTTPException(status_code=409, detail="mode_unavailable")
    result: queue.QueuedMessage | str = "missing"
    if body.mode is not None:
        result = await queue.set_mode(sid, request_user.user_id, mid, body.mode)
        if not isinstance(result, queue.QueuedMessage):
            _refuse(result)
    if content is not None:
        result = await queue.edit(sid, request_user.user_id, mid, content)
        if not isinstance(result, queue.QueuedMessage):
            _refuse(result)
    if not isinstance(result, queue.QueuedMessage):
        raise AssertionError("unreachable")  # _refuse raises for every string result
    return QueueChange(item=result.as_json(), items=await _open_items(sid, request_user.user_id))


@router.delete("/{message_id}", response_model=QueueChange)
async def delete_message(
    session_id: str,
    message_id: str,
    request_user: Annotated[RequestUser, Depends(get_request_user)],  # noqa: B008
) -> QueueChange:
    """Delete a waiting or draft message.

    Args:
        session_id: The session.
        message_id: The row id.
        request_user: The caller.

    Returns:
        The open list.

    Raises:
        HTTPException: 404 when the switch is off or no such message exists, 409 ``delivered``
            when a turn took the message already.
    """
    _require_enabled()
    sid = _session_uuid(session_id)
    mid = _session_uuid(message_id)
    result = await queue.delete(sid, request_user.user_id, mid)
    _refuse(result)
    return QueueChange(items=await _open_items(sid, request_user.user_id))


def _refuse(result: queue.QueuedMessage | str) -> None:
    """Raise the HTTP error for a ``missing`` or ``delivered`` result of an edit or a delete."""
    if result == "missing":
        raise HTTPException(status_code=404, detail="no such message")
    if result == "delivered":
        raise HTTPException(status_code=409, detail="delivered")
    if result == "attachments":
        raise HTTPException(status_code=409, detail="attachments")
