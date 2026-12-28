"""Storage of the outline of a conversation (FRE-2015, migration 0067).

The outline is one JSON value in ``sessions.outline`` (``NULL`` when the conversation has none). It goes
away with its conversation: the row is deleted, or the retention sweep sets the value to ``NULL``.

Every statement names the session AND its user, so a person reaches only the outline of their own
conversation. A session that is not theirs reads like a session that does not exist.

The column is not part of ``SessionModel``: only these statements name it, so a gateway that runs before
the migration fails here and nowhere else (the callers treat that as "no outline").

The value is the bare list of items, or (FRE-2024) an object that holds the list and the cursor of the
links (``conversation_outline.Cursor``). A link is the ``trace_id`` of a turn of THIS conversation:
the statements here read the turns of the same row, and drop every link that is not one of them.

The same statement gives ``op=link`` (FRE-2026) the first 200 characters and the time of each question.
Nothing here logs the text of an item, or the words of a question.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

from sqlalchemy import text

from personal_agent.conversation_outline import (
    Change,
    Outline,
    Talk,
    confine,
    from_stored,
    normalize,
    to_stored,
)
from personal_agent.service.database import AsyncSessionLocal


class NoSession(Exception):  # noqa: N818 - a normal answer: the session is not the caller's, or is gone
    """The session does not exist, or it belongs to another user."""


# The questions of the person in this conversation, oldest first:
# [trace_id, first 200 characters on one line, time]. One statement with the outline, so the turns and
# the list are of the same row. Only the first words leave the database: the match of ``start`` needs
# them, and so does the list of ``op=link`` (FRE-2026, 160 characters). A long pasted text is cut
# before its white space is folded, so the work stays bounded.
_FOLD = r"\s+"


def _questions(with_words: bool) -> str:
    """Return the sub select of the questions of the person: ``[trace_id, first words, time]`` for each."""
    pair = "m->>'trace_id'"
    if with_words:
        pair += (
            f", left(regexp_replace(left(COALESCE(m->>'content', ''), 1000), '{_FOLD}', ' ', 'g'), 200)"
            ", COALESCE(m->>'timestamp', '')"
        )
    return (
        f"COALESCE((SELECT jsonb_agg(jsonb_build_array({pair})) "
        "FROM jsonb_array_elements(CASE jsonb_typeof(sessions.messages) WHEN 'array' "
        "THEN sessions.messages ELSE CAST('[]' AS jsonb) END) AS m "
        "WHERE m->>'role' = 'user' AND m->>'trace_id' IS NOT NULL), CAST('[]' AS jsonb))"
    )


def _talk(rows: object, current: str | None) -> Talk:
    """Build the turns of the conversation from the rows of ``_QUESTIONS``."""
    turns: list[str] = []
    seen: set[str] = set()
    openings: list[str] = []
    texts: list[str] = []
    stamps: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, list) or not row or not isinstance(row[0], str):
            continue
        if row[0] in seen:  # one turn can hold several questions (a message sent during the answer)
            continue
        seen.add(row[0])
        turns.append(row[0])
        words = row[1].strip() if len(row) > 1 and isinstance(row[1], str) else ""
        openings.append(normalize(words))
        texts.append(words)
        stamps.append(row[2] if len(row) > 2 and isinstance(row[2], str) else "")
    return Talk(
        current=current if current in seen else None,
        turns=tuple(turns),
        openings=tuple(openings),
        texts=tuple(texts),
        stamps=tuple(stamps),
    )


async def read(session_id: UUID, user_id: UUID, *, confined: bool = False) -> Outline | None:
    """Read the outline of a conversation.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.
        confined: Drop every link that is not a turn of this conversation (the route for the app).

    Returns:
        The list, or ``None`` when the conversation has no outline.

    Raises:
        NoSession: The conversation does not exist or is not the caller's.
    """
    columns = f"outline, {_questions(False)}" if confined else "outline, NULL"
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(f"SELECT {columns} FROM sessions WHERE session_id = :s AND user_id = :u"),  # noqa: S608 - constants
                {"s": session_id, "u": user_id},
            )
        ).first()
    if row is None:
        raise NoSession
    outline, _ = from_stored(row[0])
    if confined:
        outline = confine(outline, _talk(row[1], None).turns)
    return outline or None


async def update(
    session_id: UUID,
    user_id: UUID,
    operation: Callable[[Outline | None, Talk], Change],
    *,
    current_turn: str | None = None,
) -> Change:
    """Apply one operation to the outline of a conversation, as one step that no other step can split.

    The row is locked until the step ends, so two calls of one turn (the tool calls of a round run
    together) cannot overwrite each other.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.
        operation: A function of the present list and of the turns of the conversation that returns the
            change. It may raise :class:`~personal_agent.conversation_outline.OutlineRefused`; then
            nothing is written.
        current_turn: The ``trace_id`` of this turn. It counts as a turn of the conversation only when
            its question is stored.

    Returns:
        The change that the operation made.

    Raises:
        NoSession: The conversation does not exist or is not the caller's.
    """
    async with AsyncSessionLocal() as db, db.begin():
        row = (
            await db.execute(
                text(
                    f"SELECT outline, {_questions(True)} FROM sessions "  # noqa: S608 - constant
                    "WHERE session_id = :s AND user_id = :u FOR UPDATE"
                ),
                {"s": session_id, "u": user_id},
            )
        ).first()
        if row is None:
            raise NoSession
        present, cursor = from_stored(row[0])
        talk = replace(_talk(row[1], current_turn), cursor=cursor)
        change = operation(present or None, talk)
        value = None
        if change.outline is not None:
            kept = confine(
                change.outline, talk.turns
            )  # a link to another conversation is never kept
            value = json.dumps(to_stored(kept, change.cursor or cursor))
            change = replace(change, outline=kept)
        await db.execute(
            text(
                "UPDATE sessions SET outline = CAST(:o AS jsonb) "
                "WHERE session_id = :s AND user_id = :u"
            ),
            {"o": value, "s": session_id, "u": user_id},
        )
    return change
