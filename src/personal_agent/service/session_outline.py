"""Storage of the outline of a conversation (FRE-2015, migration 0067).

The outline is one JSON value in ``sessions.outline`` (``NULL`` when the conversation has none). It goes
away with its conversation: the row is deleted, or the retention sweep sets the value to ``NULL``.

Every statement names the session AND its user, so a person reaches only the outline of their own
conversation. A session that is not theirs reads like a session that does not exist.

The column is not part of ``SessionModel``: only these statements name it, so a gateway that runs before
the migration fails here and nowhere else (the callers treat that as "no outline").

Nothing here logs the text of an item.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import text

from personal_agent.conversation_outline import Change, Outline, from_json, to_json
from personal_agent.service.database import AsyncSessionLocal


class NoSession(Exception):  # noqa: N818 - a normal answer: the session is not the caller's, or is gone
    """The session does not exist, or it belongs to another user."""


async def read(session_id: UUID, user_id: UUID) -> Outline | None:
    """Read the outline of a conversation.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.

    Returns:
        The list, or ``None`` when the conversation has no outline.

    Raises:
        NoSession: The conversation does not exist or is not the caller's.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text("SELECT outline FROM sessions WHERE session_id = :s AND user_id = :u"),
                {"s": session_id, "u": user_id},
            )
        ).first()
    if row is None:
        raise NoSession
    return from_json(row[0]) or None


async def update(
    session_id: UUID, user_id: UUID, operation: Callable[[Outline | None], Change]
) -> Change:
    """Apply one operation to the outline of a conversation, as one step that no other step can split.

    The row is locked until the step ends, so two calls of one turn (the tool calls of a round run
    together) cannot overwrite each other.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.
        operation: A function of the present list that returns the change. It may raise
            :class:`~personal_agent.conversation_outline.OutlineRefused`; then nothing is written.

    Returns:
        The change that the operation made.

    Raises:
        NoSession: The conversation does not exist or is not the caller's.
    """
    async with AsyncSessionLocal() as db, db.begin():
        row = (
            await db.execute(
                text(
                    "SELECT outline FROM sessions WHERE session_id = :s AND user_id = :u FOR UPDATE"
                ),
                {"s": session_id, "u": user_id},
            )
        ).first()
        if row is None:
            raise NoSession
        change = operation(from_json(row[0]) or None)
        value = None if change.outline is None else json.dumps(to_json(change.outline))
        await db.execute(
            text(
                "UPDATE sessions SET outline = CAST(:o AS jsonb) "
                "WHERE session_id = :s AND user_id = :u"
            ),
            {"o": value, "s": session_id, "u": user_id},
        )
    return change
