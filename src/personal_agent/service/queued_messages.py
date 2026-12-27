"""Messages that the owner sends while a turn runs (FRE-1997, stages 1 and 2).

The owner can write while Seshat works. The message goes to the server and waits there. The server
is the source of truth, so a reload, a change of conversation and a second device show the same
list. Rows live in ``session_queued_messages`` (migration 0061). A row is in one of three states:

* ``waiting``: sent while a turn runs. It starts the next turn by itself when this turn ends well.
* ``draft``: held. It never starts by itself. The owner sends it with a button.
* ``delivered``: a turn took it. The row stays, so that a retry with the same ``client_msg_id``
  finds it and does not queue the message a second time.

**One turn for all waiting messages.** The owner adds thoughts to one request, so all waiting
messages go in one turn, as one user message, oldest first, joined by blank lines. One turn for
each message would run the model on half-formed input, several times.

**Who starts the next turn.** The server, at the end of every turn (:func:`end_of_turn`), inside the
turn's own task and under a per-session lock. The same lock guards :func:`enqueue`'s caller, so a
send at the exact moment the turn ends is either in the list before the decision, or finds the turn
closed and is sent as an ordinary message. It is never lost and never runs twice.

**The "turn is open" mark.** One mark for each session: the trace id of the turn that holds the
session. A turn sets it when it starts (``/chat/stream`` through :func:`try_open`, a queued turn
through :func:`end_of_turn`). :func:`end_of_turn` clears it under the lock. The mark gives the server
the guard against two turns on one session that the PWA alone held before. It ignores a mark whose
turn has no record in the request-task registry, so a bug cannot lock a session for ever.

The service runs one worker, so a process-local lock and mark are sound (as for the waiters of
``ws_endpoint``).

Every statement filters by ``user_id``, as for the other session tables. The tables have no
row-level security.

**Stage 2: a message for the running turn.** A message has a mode. ``after_turn`` waits for the end
of the turn, as in stage 1. ``running_turn`` (the default, when the kept results are on and the
message has no attachment) goes to the running turn at its next safe point: :func:`take_running_turn`
stores it in the conversation and marks it taken in ONE transaction, so that a crash leaves it in the
conversation once, or in the list once. The row then stays visible, as "sent to Seshat", until the
model call that held it returned (:func:`mark_read`). The turn that ends takes what still waits, in
both modes (rule 4 of the design).

Log lines carry event names and counts. They never carry the text of a message.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Row

from personal_agent.config import settings
from personal_agent.orchestrator.types import MidTurnBatch
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.request_tasks import get_request_task_registry
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

QueueState = Literal["waiting", "draft", "delivered"]
DeliverMode = Literal["after_turn", "running_turn"]

#: Blank line between two messages of one turn.
JOIN_SEPARATOR = "\n\n"
#: The longest text of one waiting message, in characters.
MAX_TEXT_CHARS = 20_000
#: The most waiting and draft messages that one session holds.
MAX_OPEN_MESSAGES = 20
#: The most attachments of one waiting message.
MAX_ATTACHMENTS = 10
#: A delivered row is kept this long (days), for a retry to find. The start-up sweep removes older ones.
DELIVERED_KEEP_DAYS = 7
#: A start-up check reverts a delivered row only inside this window (days): a crash can only hurt a recent one.
RECOVERY_WINDOW_DAYS = 1

#: Event types of a turn that say it did not end with an answer of the model.
_BLOCKING_EVENT_TYPES = frozenset({"CANCELLED", "RUN_ERROR", "INTERRUPT"})

_COLUMNS = (
    "id, seq, client_msg_id, content, attachments, state, deliver_mode, created_at, "
    "delivered_trace_id, meta"
)

#: The row that a mid-turn message leaves in ``sessions.messages``: the user message, with the trace id
#: of the turn (the recovery query of stage 1 matches it) and the mark that the history readers know.
_MID_TURN_SOURCE = "service.queued_mid_turn"

#: A taken message that no model call has returned for yet: it is still shown in the list.
_UNREAD = (
    "state = 'delivered' AND meta->>'mid_turn' = 'true' "
    "AND meta->>'read_at' IS NULL AND meta->>'closed_at' IS NULL"
)


class QueueFull(Exception):
    """The session holds ``MAX_OPEN_MESSAGES`` waiting and draft messages."""


@dataclass(frozen=True)
class QueuedMessage:
    """One row of ``session_queued_messages``.

    Attributes:
        id: The row id, as the API shows it.
        seq: The order of the queue, oldest first. Internal.
        client_msg_id: The key of idempotence that the client made for this send.
        content: The text of the message.
        attachments: The completed uploads of the message, as the client sent them.
        state: ``waiting``, ``draft`` or ``delivered``.
        deliver_mode: ``running_turn`` (the running turn reads it at its next safe point) or
            ``after_turn`` (it waits for the end of the turn).
        read: A taken message whose model call has returned (the client then shows it in the
            conversation as read).
        created_at: When the row was made.
        meta: The place of the send, as the client sent it: ``client_timezone`` and
            ``client_position`` (JSON text). Either key may be missing. The server never adds one.
    """

    id: str
    seq: int
    client_msg_id: str
    content: str
    attachments: tuple[dict[str, object], ...]
    state: QueueState
    created_at: datetime
    meta: Mapping[str, str] = field(default_factory=dict)
    deliver_mode: DeliverMode = "after_turn"
    read: bool = False

    def as_json(self) -> dict[str, object]:
        """Return the form that the API and the state event show.

        Returns:
            A JSON-ready dict. It holds no ``seq`` and no trace id.
        """
        return {
            "id": self.id,
            "client_msg_id": self.client_msg_id,
            "text": self.content,
            "attachments": list(self.attachments),
            "state": self.state,
            "mode": self.deliver_mode,
            "read": self.read,
            "created_at": self.created_at.isoformat(),
        }


def _place_meta(raw: object) -> dict[str, str]:
    """Read the place of a send from the ``meta`` column. Other keys of ``meta`` are ignored."""
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        return {}
    return {
        k: v
        for k, v in value.items()
        if k in ("client_timezone", "client_position") and isinstance(v, str)
    }


def _has_read_mark(raw: object) -> bool:
    """Tell whether a row's ``meta`` carries the mark that the model call returned."""
    value = json.loads(raw) if isinstance(raw, str) else raw
    return isinstance(value, dict) and value.get("read_at") is not None


def newest_place(messages: Sequence[QueuedMessage]) -> tuple[str | None, str | None]:
    """Return the time zone and the position of the newest message that carries one.

    The turn that takes a batch knows the place of the newest send: that is where the owner is now.
    The two values come from one message, so a zone is never paired with a position of another send.

    Args:
        messages: The taken messages.

    Returns:
        ``(client_timezone, client_position)``. Both are ``None`` when no message carries a place.
    """
    for message in sorted(messages, key=lambda m: m.seq, reverse=True):
        zone, position = message.meta.get("client_timezone"), message.meta.get("client_position")
        if zone is not None or position is not None:
            return zone, position
    return None, None


def _message(row: Row[tuple[object, ...]]) -> QueuedMessage:
    """Build a message from a row of the columns of ``_COLUMNS``."""
    data = row._mapping
    raw = data["attachments"]
    items = json.loads(raw) if isinstance(raw, str) else raw
    return QueuedMessage(
        id=str(data["id"]),
        seq=int(data["seq"]),
        client_msg_id=str(data["client_msg_id"]),
        content=str(data["content"]),
        attachments=tuple(dict(a) for a in items if isinstance(a, dict)),
        state=data["state"],
        created_at=data["created_at"],
        meta=_place_meta(data["meta"]),
        deliver_mode=data["deliver_mode"],
        read=_has_read_mark(data["meta"]),
    )


def joined_text(messages: Sequence[QueuedMessage]) -> str:
    """Join messages into the one user message of a turn, oldest first.

    Args:
        messages: The claimed messages.

    Returns:
        The texts, ordered by ``seq``, separated by a blank line.
    """
    return JOIN_SEPARATOR.join(m.content for m in sorted(messages, key=lambda m: m.seq))


def merged_attachments(messages: Sequence[QueuedMessage]) -> list[dict[str, object]]:
    """Join the attachments of messages, oldest first, one entry for each upload.

    Args:
        messages: The claimed messages.

    Returns:
        The attachment dicts. A repeated ``artifact_id`` appears once.
    """
    seen: set[object] = set()
    merged: list[dict[str, object]] = []
    for message in sorted(messages, key=lambda m: m.seq):
        for attachment in message.attachments:
            key = attachment.get("artifact_id")
            if key in seen:
                continue
            seen.add(key)
            merged.append(attachment)
    return merged


# ── The store ───────────────────────────────────────────────────────────────


async def enqueue(
    session_id: UUID,
    user_id: UUID,
    client_msg_id: str,
    content: str,
    attachments: Sequence[dict[str, object]],
    place: Mapping[str, str] | None = None,
    deliver_mode: DeliverMode = "after_turn",
) -> QueuedMessage:
    """Store a message as ``waiting``, or return the row of an earlier send with the same key.

    The caller holds the session lock and has checked that a turn is open. A double tap and a
    retry after a dropped connection send the same ``client_msg_id`` and so get one row back.

    Args:
        session_id: The session.
        user_id: The owner of the session.
        client_msg_id: The key of idempotence from the client.
        content: The text, stripped.
        attachments: The completed uploads.
        place: ``client_timezone`` and ``client_position`` of the send, kept in ``meta`` for the
            turn that takes the message. The position goes through the same consent check as the
            position of an ordinary send, when that turn starts.
        deliver_mode: ``running_turn`` for a message that the running turn may read at a safe point.
            The caller passes it only for a message with no attachment.

    Returns:
        The new row, or the existing row of this key in whatever state it is now.

    Raises:
        QueueFull: When the session holds ``MAX_OPEN_MESSAGES`` open messages and this key is new.
    """
    async with AsyncSessionLocal() as db:
        existing = (
            await db.execute(
                text(
                    f"SELECT {_COLUMNS} FROM session_queued_messages "  # noqa: S608
                    "WHERE session_id = :sid AND user_id = :uid AND client_msg_id = :cid"
                ),
                {"sid": session_id, "uid": user_id, "cid": client_msg_id},
            )
        ).first()
        if existing is not None:
            return _message(existing)
        open_count = (
            await db.execute(
                text(
                    "SELECT count(*) FROM session_queued_messages "
                    "WHERE session_id = :sid AND user_id = :uid AND state IN ('waiting', 'draft')"
                ),
                {"sid": session_id, "uid": user_id},
            )
        ).scalar_one()
        if open_count >= MAX_OPEN_MESSAGES:
            raise QueueFull
        row = (
            await db.execute(
                text(
                    "INSERT INTO session_queued_messages "
                    "(session_id, user_id, client_msg_id, content, attachments, meta, deliver_mode) "
                    "VALUES (:sid, :uid, :cid, :content, CAST(:att AS jsonb), CAST(:meta AS jsonb), "
                    ":mode) "
                    "ON CONFLICT (session_id, client_msg_id) DO NOTHING "
                    f"RETURNING {_COLUMNS}"  # noqa: S608
                ),
                {
                    "sid": session_id,
                    "uid": user_id,
                    "cid": client_msg_id,
                    "content": content,
                    "att": json.dumps(list(attachments)),
                    "meta": json.dumps(dict(place or {})),
                    "mode": deliver_mode,
                },
            )
        ).first()
        if row is None:
            # A second send with the same key won the insert between our read and our write.
            row = (
                await db.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM session_queued_messages "  # noqa: S608
                        "WHERE session_id = :sid AND user_id = :uid AND client_msg_id = :cid"
                    ),
                    {"sid": session_id, "uid": user_id, "cid": client_msg_id},
                )
            ).one()
        await db.commit()
    return _message(row)


async def list_open(session_id: UUID, user_id: UUID) -> list[QueuedMessage]:
    """List the messages that the client shows for a session, oldest first.

    These are the waiting and draft messages, and the messages that the running turn took and
    that no model call has returned for yet (FRE-1997, stage 2).

    Args:
        session_id: The session.
        user_id: The owner. Another user's rows are never returned.

    Returns:
        The messages.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    f"SELECT {_COLUMNS} FROM session_queued_messages "  # noqa: S608
                    "WHERE session_id = :sid AND user_id = :uid "
                    f"AND (state IN ('waiting', 'draft') OR ({_UNREAD})) "
                    "ORDER BY seq"
                ),
                {"sid": session_id, "uid": user_id},
            )
        ).all()
    return [_message(r) for r in rows]


async def find(session_id: UUID, user_id: UUID, client_msg_id: str) -> QueuedMessage | None:
    """Find the row of a send by its key of idempotence.

    Args:
        session_id: The session.
        user_id: The owner.
        client_msg_id: The key that the client made for the send.

    Returns:
        The row in whatever state it is in, or ``None``.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    f"SELECT {_COLUMNS} FROM session_queued_messages "  # noqa: S608
                    "WHERE session_id = :sid AND user_id = :uid AND client_msg_id = :cid"
                ),
                {"sid": session_id, "uid": user_id, "cid": client_msg_id},
            )
        ).first()
    return None if row is None else _message(row)


async def count_waiting(session_id: UUID, user_id: UUID) -> int:
    """Count the waiting messages of a session.

    Args:
        session_id: The session.
        user_id: The owner.

    Returns:
        The number of rows in state ``waiting``.
    """
    async with AsyncSessionLocal() as db:
        return int(
            (
                await db.execute(
                    text(
                        "SELECT count(*) FROM session_queued_messages "
                        "WHERE session_id = :sid AND user_id = :uid AND state = 'waiting'"
                    ),
                    {"sid": session_id, "uid": user_id},
                )
            ).scalar_one()
        )


async def edit(
    session_id: UUID, user_id: UUID, message_id: UUID, content: str
) -> QueuedMessage | Literal["missing", "delivered"]:
    """Change the text of a waiting or draft message.

    Args:
        session_id: The session.
        user_id: The owner.
        message_id: The row id.
        content: The new text, stripped.

    Returns:
        The changed row. ``"delivered"`` when a turn took the message already (nothing changes).
        ``"missing"`` when no such row exists for this owner.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    "UPDATE session_queued_messages SET content = :content, updated_at = NOW() "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid "
                    "AND state IN ('waiting', 'draft') "
                    f"RETURNING {_COLUMNS}"  # noqa: S608
                ),
                {"content": content, "id": message_id, "sid": session_id, "uid": user_id},
            )
        ).first()
        if row is not None:
            await db.commit()
            return _message(row)
        state = (
            await db.execute(
                text(
                    "SELECT state FROM session_queued_messages "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid"
                ),
                {"id": message_id, "sid": session_id, "uid": user_id},
            )
        ).scalar_one_or_none()
    return "missing" if state is None else "delivered"


async def delete(
    session_id: UUID, user_id: UUID, message_id: UUID
) -> Literal["deleted", "missing", "delivered"]:
    """Delete a waiting or draft message.

    Args:
        session_id: The session.
        user_id: The owner.
        message_id: The row id.

    Returns:
        ``"deleted"``; ``"delivered"`` when a turn took the message already (nothing changes);
        ``"missing"`` when no such row exists for this owner.
    """
    async with AsyncSessionLocal() as db:
        gone = (
            await db.execute(
                text(
                    "DELETE FROM session_queued_messages "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid "
                    "AND state IN ('waiting', 'draft') RETURNING id"
                ),
                {"id": message_id, "sid": session_id, "uid": user_id},
            )
        ).first()
        if gone is not None:
            await db.commit()
            return "deleted"
        state = (
            await db.execute(
                text(
                    "SELECT state FROM session_queued_messages "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid"
                ),
                {"id": message_id, "sid": session_id, "uid": user_id},
            )
        ).scalar_one_or_none()
    return "missing" if state is None else "delivered"


async def _move(session_id: UUID, user_id: UUID, source: str, target: str) -> int:
    """Move every row of a session from one open state to the other."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                "UPDATE session_queued_messages SET state = :target, updated_at = NOW() "
                "WHERE session_id = :sid AND user_id = :uid AND state = :source"
            ),
            {"sid": session_id, "uid": user_id, "source": source, "target": target},
        )
        await db.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]


async def hold_waiting(session_id: UUID, user_id: UUID) -> int:
    """Turn every waiting message of a session into a draft.

    Args:
        session_id: The session.
        user_id: The owner.

    Returns:
        The number of rows moved.
    """
    return await _move(session_id, user_id, "waiting", "draft")


async def release_drafts(session_id: UUID, user_id: UUID) -> int:
    """Turn every draft of a session into a waiting message (the owner tapped "send").

    Args:
        session_id: The session.
        user_id: The owner.

    Returns:
        The number of rows moved.
    """
    return await _move(session_id, user_id, "draft", "waiting")


async def claim_waiting(session_id: UUID, user_id: UUID, trace_id: str) -> list[QueuedMessage]:
    """Take every waiting message for the turn ``trace_id``, in one statement.

    The statement is the only way a row leaves ``waiting`` for ``delivered``, so two callers
    cannot take the same row. A row that the owner deleted before the statement is not taken.

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The trace id of the turn that takes the rows.

    Returns:
        The taken rows, oldest first. Empty when none waits.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    "UPDATE session_queued_messages SET state = 'delivered', "
                    "delivered_trace_id = :trace, delivered_at = NOW(), updated_at = NOW() "
                    "WHERE id IN ("
                    "SELECT id FROM session_queued_messages "
                    "WHERE session_id = :sid AND user_id = :uid AND state = 'waiting' "
                    "ORDER BY seq FOR UPDATE) "
                    f"RETURNING {_COLUMNS}"  # noqa: S608
                ),
                {"sid": session_id, "uid": user_id, "trace": trace_id},
            )
        ).all()
        await db.commit()
    return sorted((_message(r) for r in rows), key=lambda m: m.seq)


async def set_mode(
    session_id: UUID,
    user_id: UUID,
    message_id: UUID,
    mode: DeliverMode,
    content: str | None = None,
) -> QueuedMessage | Literal["missing", "delivered", "attachments"]:
    """Change when a waiting or draft message is read, and optionally its text (FRE-1997, stage 2).

    The mode and the text change in ONE statement, so a save of an edit and the way back to the
    running turn never leave the row half changed.

    ``running_turn``: the running turn reads it at its next safe point. ``after_turn``: it waits for
    the end of the turn. A message with attachments only waits for the end of the turn, because
    the model call of a turn routes by the attachments of its request.

    Args:
        session_id: The session.
        user_id: The owner.
        message_id: The row id.
        mode: The new mode.
        content: The new text, stripped, or ``None`` to keep the text.

    Returns:
        The changed row. ``"delivered"`` when a turn took the message already (nothing changes),
        ``"attachments"`` for ``running_turn`` on a message with attachments, ``"missing"`` when no
        such row exists for this owner.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    "UPDATE session_queued_messages SET deliver_mode = :mode, "
                    "content = COALESCE(CAST(:content AS text), content), updated_at = NOW() "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid "
                    "AND state IN ('waiting', 'draft') "
                    "AND (:mode = 'after_turn' OR attachments = '[]'::jsonb) "
                    f"RETURNING {_COLUMNS}"  # noqa: S608
                ),
                {
                    "mode": mode,
                    "content": content,
                    "id": message_id,
                    "sid": session_id,
                    "uid": user_id,
                },
            )
        ).first()
        if row is not None:
            await db.commit()
            return _message(row)
        found = (
            await db.execute(
                text(
                    "SELECT state FROM session_queued_messages "
                    "WHERE id = :id AND session_id = :sid AND user_id = :uid"
                ),
                {"id": message_id, "sid": session_id, "uid": user_id},
            )
        ).scalar_one_or_none()
    if found is None:
        return "missing"
    return "delivered" if found == "delivered" else "attachments"


async def take_running_turn(
    session_id: UUID, user_id: UUID, trace_id: str, headroom_tokens: int
) -> MidTurnBatch | None:
    """Take the waiting messages for the running turn, and store them in the conversation.

    ONE transaction does both: it marks the rows ``delivered`` with the trace id of the turn, and
    it appends the user message to ``sessions.messages``. The recovery query of stage 1 counts a
    delivered row as stored when any user row carries its trace id, and the request of the turn
    always has one. Two transactions would let a crash between them lose the message. With one, a
    crash leaves the message in the conversation once, or in the list once.

    Only ``running_turn`` rows with no attachment are taken, oldest first, and only as many as fit
    in ``headroom_tokens``: the compaction gate measured the prompt before the take, and one take
    can hold 20 messages of 20,000 characters. A row that does not fit, and the rows behind it,
    stay waiting and start the next turn.

    Args:
        session_id: The session.
        user_id: The owner. The row of ``sessions`` is matched by it too.
        trace_id: The trace id of the running turn.
        headroom_tokens: The most estimated tokens that the batch may add to the prompt.

    Returns:
        The batch, or ``None`` when nothing was taken (nothing waits, nothing fits, or the
        session is gone).
    """
    from personal_agent.llm_client.token_counter import estimate_tokens  # noqa: PLC0415
    from personal_agent.orchestrator.session_history import MID_TURN_KEY  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    f"SELECT {_COLUMNS} FROM session_queued_messages "  # noqa: S608
                    "WHERE session_id = :sid AND user_id = :uid AND state = 'waiting' "
                    "AND deliver_mode = 'running_turn' AND attachments = '[]'::jsonb "
                    "ORDER BY seq FOR UPDATE"
                ),
                {"sid": session_id, "uid": user_id},
            )
        ).all()
        chosen: list[QueuedMessage] = []
        used = 0
        for candidate in (_message(r) for r in rows):
            cost = estimate_tokens(candidate.content) + estimate_tokens(JOIN_SEPARATOR)
            if used + cost > headroom_tokens:
                break
            chosen.append(candidate)
            used += cost
        if not chosen:
            return None
        body = joined_text(chosen)
        ids = [UUID(m.id) for m in chosen]
        marked = await db.execute(
            text(
                "UPDATE session_queued_messages SET state = 'delivered', "
                "delivered_trace_id = :trace, delivered_at = NOW(), updated_at = NOW(), "
                "meta = meta || '{\"mid_turn\": true}'::jsonb "
                "WHERE id = ANY(CAST(:ids AS uuid[])) AND session_id = :sid AND user_id = :uid "
                "AND state = 'waiting'"
            ),
            {"ids": ids, "trace": trace_id, "sid": session_id, "uid": user_id},
        )
        now = datetime.now(timezone.utc)
        row = {
            "role": "user",
            "content": body,
            "trace_id": trace_id,
            "timestamp": now.isoformat(),
            MID_TURN_KEY: True,
            "metadata": {
                "source": _MID_TURN_SOURCE,
                "queued_message_ids": [str(i) for i in ids],
            },
        }
        stored = await db.execute(
            text(
                "UPDATE sessions "
                "SET messages = CASE jsonb_typeof(messages) WHEN 'array' THEN messages "
                "ELSE '[]'::jsonb END || CAST(:message AS jsonb), "
                "last_active_at = :now, purged_at = NULL "
                "WHERE session_id = :sid AND user_id = :uid"
            ),
            {"message": json.dumps([row]), "now": now, "sid": session_id, "uid": user_id},
        )
        if int(marked.rowcount) != len(ids) or int(stored.rowcount) != 1:  # type: ignore[attr-defined]
            await db.rollback()
            return None
        await db.commit()
    return MidTurnBatch(ids=tuple(str(i) for i in ids), text=body)


async def mark_read(session_id: UUID, user_id: UUID, message_ids: Sequence[str]) -> int:
    """Record that the model call which held the messages has returned (FRE-1997, stage 2).

    Args:
        session_id: The session.
        user_id: The owner.
        message_ids: The ids of the taken messages.

    Returns:
        The number of rows marked.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                "UPDATE session_queued_messages SET meta = meta || "
                "jsonb_build_object('read_at', NOW()), updated_at = NOW() "
                "WHERE id = ANY(CAST(:ids AS uuid[])) AND session_id = :sid AND user_id = :uid "
                f"AND {_UNREAD}"
            ),
            {"ids": [UUID(i) for i in message_ids], "sid": session_id, "uid": user_id},
        )
        await db.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]


async def settle_unread(
    session_id: UUID, user_id: UUID, trace_id: str | None = None
) -> list[MidTurnBatch]:
    """Close the messages that a turn took and that no model call returned for (FRE-1997).

    The call that held them failed, was stopped, or timed out. The messages are in the
    conversation either way. Without this, they would stay in the list as "sent" for ever. They
    are marked closed (``meta.closed_at``), not read: the history route tells the client that no
    call returned for them.

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The trace id of the turn that ended. ``None``: every turn of the session (no turn
            runs, so none can still wait for a call).

    Returns:
        One batch for each take, with the ids and the text that the take stored (the texts of its
        rows, oldest first, joined as the take joined them).
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    "UPDATE session_queued_messages SET meta = meta || "
                    "jsonb_build_object('closed_at', NOW()), updated_at = NOW() "
                    "WHERE session_id = :sid AND user_id = :uid "
                    "AND (CAST(:trace AS text) IS NULL OR delivered_trace_id = :trace) "
                    f"AND {_UNREAD} "
                    "RETURNING id, content, seq, delivered_at"
                ),
                {"sid": session_id, "uid": user_id, "trace": trace_id},
            )
        ).all()
        await db.commit()
    # One take marks all of its rows in one transaction, so they share one ``delivered_at``.
    takes: dict[datetime, list[tuple[str, str]]] = {}
    for row in sorted(rows, key=lambda r: r.seq):
        takes.setdefault(row.delivered_at, []).append((str(row.id), str(row.content)))
    return [
        MidTurnBatch(ids=tuple(i for i, _ in group), text=JOIN_SEPARATOR.join(c for _, c in group))
        for group in takes.values()
    ]


async def revert_claim(session_id: UUID, user_id: UUID, trace_id: str) -> int:
    """Give the rows of a turn back as drafts, because the turn never stored its user message.

    A row that the running turn took (stage 2) is never given back: its text is in the conversation
    already, because the take stored it in the same transaction.

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The trace id that :func:`claim_waiting` recorded.

    Returns:
        The number of rows reverted.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                "UPDATE session_queued_messages SET state = 'draft', delivered_trace_id = NULL, "
                "delivered_at = NULL, updated_at = NOW() "
                "WHERE session_id = :sid AND user_id = :uid AND state = 'delivered' "
                "AND delivered_trace_id = :trace AND COALESCE(meta->>'mid_turn', '') <> 'true'"
            ),
            {"sid": session_id, "uid": user_id, "trace": trace_id},
        )
        await db.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]


@dataclass(frozen=True)
class Recovery:
    """What the start-up sweep did.

    Attributes:
        held: Waiting rows turned into drafts. No turn runs after a restart.
        reverted: Delivered rows whose turn never stored its user message, turned into drafts.
        pruned: Delivered rows older than ``DELIVERED_KEEP_DAYS``, deleted.
        settled: Messages that a running turn took (stage 2) and that no call had returned for, marked
            as read. Their text is in the conversation, because the take is one transaction.
    """

    held: int
    reverted: int
    pruned: int
    settled: int = 0


async def recover_after_restart() -> Recovery:
    """Settle the table when the gateway starts (every turn of the old process is gone).

    * Waiting rows become drafts: nothing runs, so nothing will take them.
    * A delivered row of the last day whose user message is not in its session is a message that a
      crash kept from the conversation. It becomes a draft again, so nothing is lost. A delivered
      row whose message is stored stays delivered, so nothing runs twice.
    * Delivered rows older than ``DELIVERED_KEEP_DAYS`` are deleted.

    Returns:
        The three counts.
    """
    async with AsyncSessionLocal() as db:
        held = await db.execute(
            text(
                "UPDATE session_queued_messages SET state = 'draft', updated_at = NOW() "
                "WHERE state = 'waiting'"
            )
        )
        reverted = await db.execute(
            text(
                "UPDATE session_queued_messages q SET state = 'draft', delivered_trace_id = NULL, "
                "delivered_at = NULL, updated_at = NOW() "
                "WHERE q.state = 'delivered' AND q.delivered_trace_id IS NOT NULL "
                "AND q.delivered_at > NOW() - make_interval(days => :window) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM sessions s, jsonb_array_elements("
                "CASE jsonb_typeof(s.messages) WHEN 'array' THEN s.messages ELSE '[]'::jsonb END"
                ") AS m WHERE s.session_id = q.session_id AND jsonb_typeof(m) = 'object' "
                "AND m->>'role' = 'user' AND m->>'trace_id' = q.delivered_trace_id)"
            ),
            {"window": RECOVERY_WINDOW_DAYS},
        )
        pruned = await db.execute(
            text(
                "DELETE FROM session_queued_messages WHERE state = 'delivered' "
                "AND delivered_at < NOW() - make_interval(days => :keep)"
            ),
            {"keep": DELIVERED_KEEP_DAYS},
        )
        settled = await db.execute(
            text(
                "UPDATE session_queued_messages SET meta = meta || "
                "jsonb_build_object('closed_at', NOW()), updated_at = NOW() "
                f"WHERE {_UNREAD}"  # noqa: S608
            )
        )
        await db.commit()
    return Recovery(
        held=int(held.rowcount),  # type: ignore[attr-defined]
        reverted=int(reverted.rowcount),  # type: ignore[attr-defined]
        pruned=int(pruned.rowcount),  # type: ignore[attr-defined]
        settled=int(settled.rowcount),  # type: ignore[attr-defined]
    )


async def has_pending_state(session_id: UUID) -> bool:
    """Tell whether the session holds a question that the next message would answer.

    The orchestrator keeps two such states in ``sessions.metadata``: a pending confirmation of a
    cloud attachment, and a pending offer to read more pages of a document. The next message
    answers either with a "yes". A waiting message must never answer a question.

    Args:
        session_id: The session.

    Returns:
        ``True`` when either state is stored.
    """
    from personal_agent.service.repositories.session_repository import SessionRepository

    async with AsyncSessionLocal() as db:
        repo = SessionRepository(db)
        return (await repo.load_pending_confirmation(session_id)) is not None or (
            await repo.load_pending_document_continuation(session_id)
        ) is not None


# ── The end of a turn ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class TurnEnd:
    """What the server knows about how a turn ended.

    Attributes:
        outcome_clean: The request-task record holds no ``failed`` and no ``timed_out`` stamp.
        error_category: The category of a classified error that the orchestrator returned, or ``None``.
        event_types: The AG-UI types of the events that the turn sent.
        stopped: The owner pressed Stop since the turn started.
        card_unanswered: A question or approval of the turn ended by a timeout or a lost client.
        pending_state: The session holds a question that the next message would answer.
    """

    outcome_clean: bool
    error_category: str | None
    event_types: frozenset[str]
    stopped: bool
    card_unanswered: bool
    pending_state: bool = False


def auto_start_allowed(end: TurnEnd) -> bool:
    """Decide whether waiting messages may start the next turn by themselves.

    Only a turn that ended well allows it. After Stop, an error, a timeout, a card that the owner
    did not answer, or a stored question, the messages stay as drafts.

    Args:
        end: How the turn ended.

    Returns:
        ``True`` when the waiting messages may start the next turn.
    """
    return (
        end.outcome_clean
        and end.error_category is None
        and not (end.event_types & _BLOCKING_EVENT_TYPES)
        and not end.stopped
        and not end.card_unanswered
        and not end.pending_state
    )


@dataclass(frozen=True)
class TurnLaunch:
    """What a turn that the server starts needs from the turn before it, or from the request.

    The position is never carried over: a position belongs to one request (FRE-230).

    Attributes:
        session_id: The session.
        user_id: The owner.
        user_email: The verified email of the owner, or ``None``.
        user_display_name: The display name, or ``None``.
        probe_turn: Whether the identity is the probe identity.
        client_timezone: The time zone of the client, or ``None`` (the stored zone then applies).
        client_position: A position as JSON text, or ``None``. It is set only by the place of a
            queued message, never copied from the turn that ended.
        visibility: The value of the conversation as the turn before it launched (FRE-674), or
            ``None`` when the caller does not know it. A stored value wins and a different one
            is refused; the value only matters when the first turn failed before the row existed.
    """

    session_id: str
    user_id: UUID
    user_email: str | None
    user_display_name: str | None
    probe_turn: bool
    client_timezone: str | None
    client_position: str | None = None
    visibility: Literal["private", "group"] | None = None


#: Claims the waiting messages and starts one turn with them. Returns that turn's trace id, or
#: ``None`` when nothing waited. Registered by ``service.app``.
TurnStarter = Callable[[TurnLaunch], Awaitable[str | None]]
#: Tells the client the open list. The default sends a persisted state event.
SnapshotNotifier = Callable[[str, Sequence[QueuedMessage]], Awaitable[None]]

_starter: TurnStarter | None = None


def register_turn_starter(starter: TurnStarter) -> None:
    """Set the function that starts a turn with the waiting messages.

    Args:
        starter: The function. ``service.app`` registers it when it is imported.
    """
    global _starter
    _starter = starter


def get_turn_starter() -> TurnStarter:
    """Return the registered turn starter.

    Returns:
        The starter.

    Raises:
        RuntimeError: When none is registered.
    """
    if _starter is None:
        raise RuntimeError("no queued-turn starter is registered")
    return _starter


_open_marks: dict[str, str] = {}
_locks: dict[str, asyncio.Lock] = {}


def session_lock(session_id: str) -> asyncio.Lock:
    """Return the lock of a session, made on first use.

    The decision at the end of a turn, :func:`enqueue`'s caller, the edit that moves rows and the
    list that settles orphans all take it. One entry stays for each session that used the feature.

    Args:
        session_id: The session.

    Returns:
        The session's lock.
    """
    lock = _locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[session_id] = lock
    return lock


#: The prefix of a mark that a route holds while it starts a turn, before the turn has a record.
_RESERVED_PREFIX = "reserved:"


def _registry_alive(trace_id: str) -> bool:
    if trace_id.startswith(_RESERVED_PREFIX):
        return True
    return get_request_task_registry().get(trace_id) is not None


def is_open(session_id: str, *, alive: Callable[[str], bool] = _registry_alive) -> bool:
    """Tell whether a turn holds the session.

    A mark whose turn has no record in the request-task registry is stale (the turn died before
    its end handler ran). It is removed, and the session counts as closed.

    Args:
        session_id: The session.
        alive: Tells whether a trace id still has a live record.

    Returns:
        ``True`` when a live turn holds the session.
    """
    held = _open_marks.get(session_id)
    if held is None:
        return False
    if alive(held):
        return True
    del _open_marks[session_id]
    log.warning("queue_stale_mark_removed", session_id=session_id)
    return False


def try_open(
    session_id: str, trace_id: str, *, alive: Callable[[str], bool] = _registry_alive
) -> bool:
    """Mark the session as held by the turn ``trace_id``, unless a live turn holds it.

    The check and the mark have no ``await`` between them, so two callers cannot both win.

    Args:
        session_id: The session.
        trace_id: The turn that wants the session.
        alive: Tells whether a trace id still has a live record.

    Returns:
        ``True`` when the mark is set. ``False`` when another live turn holds the session.
    """
    if is_open(session_id, alive=alive):
        return False
    _open_marks[session_id] = trace_id
    return True


def reserve(session_id: str) -> str | None:
    """Hold the session for a turn that a route is about to start.

    The route has to claim the messages (an ``await``) before it can spawn the turn. The reserve
    closes that gap, so that an ordinary send cannot start a second turn in it. The route ends the
    reserve with :func:`mark_open` (the turn started) or :func:`close_mark` (it did not).

    Args:
        session_id: The session.

    Returns:
        The token that holds the mark, or ``None`` when a live turn holds the session.
    """
    token = f"{_RESERVED_PREFIX}{uuid4().hex}"
    return token if try_open(session_id, token) else None


def mark_open(session_id: str, trace_id: str) -> None:
    """Hand the mark to the turn ``trace_id``, which has a record in the registry.

    Args:
        session_id: The session.
        trace_id: The turn that holds the session now.
    """
    _open_marks[session_id] = trace_id


def close_mark(session_id: str, trace_id: str) -> None:
    """Clear the mark, only when ``trace_id`` still holds it.

    Args:
        session_id: The session.
        trace_id: The turn that gives the session up.
    """
    if _open_marks.get(session_id) == trace_id:
        del _open_marks[session_id]


async def snapshot_to_client(session_id: str, items: Sequence[QueuedMessage]) -> None:
    """Send the open list to the client as a persisted state event (the default notifier).

    Args:
        session_id: The session.
        items: The open messages.
    """
    from personal_agent.transport.agui.transport import emit_queued_messages

    await emit_queued_messages(session_id=session_id, items=[m.as_json() for m in items])


@dataclass(frozen=True)
class EndOfTurn:
    """What :func:`end_of_turn` did.

    Attributes:
        action: ``off`` (the switch is off), ``idle`` (nothing waited), ``held`` (the waiting
            messages became drafts), ``started`` (a turn took them) or ``failed`` (the start failed
            and the messages became drafts).
        trace_id: The trace id of the turn that started, or ``None``.
        held: How many messages became drafts.
    """

    action: Literal["off", "idle", "held", "started", "failed"]
    trace_id: str | None = None
    held: int = 0


async def end_of_turn(
    *,
    launch: TurnLaunch,
    trace_id: str,
    end: TurnEnd,
    starter: TurnStarter | None = None,
    notify: SnapshotNotifier = snapshot_to_client,
) -> EndOfTurn:
    """Decide at the end of a turn what the waiting messages do, and do it.

    Runs inside the turn's own task, last, under the session lock. The turn still has its record
    in the registry, so the session stays open while this runs. At the end the mark is either
    cleared (the session is closed: the next send is an ordinary send) or handed to the turn that
    started (the session stays open).

    Args:
        launch: The identity and place of the turn that ended.
        trace_id: The trace id of the turn that ended. It holds the mark.
        end: How the turn ended.
        starter: Starts the next turn. Defaults to the registered one.
        notify: Tells the client the open list when messages became drafts.

    Returns:
        What was done.
    """
    session_id = launch.session_id
    sid = UUID(session_id)
    async with session_lock(session_id):
        if not settings.queued_messages_enabled:
            close_mark(session_id, trace_id)
            return EndOfTurn("off")
        try:
            if await count_waiting(sid, launch.user_id) == 0:
                close_mark(session_id, trace_id)
                return EndOfTurn("idle")
            end = replace(end, pending_state=await has_pending_state(sid))
            if not auto_start_allowed(end):
                held = await hold_waiting(sid, launch.user_id)
                close_mark(session_id, trace_id)
                log.info(
                    "queue_held_at_turn_end",
                    trace_id=trace_id,
                    queue_held=held,
                    session_id=session_id,
                )
                await notify(session_id, await list_open(sid, launch.user_id))
                return EndOfTurn("held", held=held)
            started = await (starter or get_turn_starter())(launch)
            if started is None:
                close_mark(session_id, trace_id)
                return EndOfTurn("idle")
            mark_open(session_id, started)
            log.info("queue_turn_started", trace_id=trace_id, session_id=session_id)
            return EndOfTurn("started", trace_id=started)
        except Exception:
            log.exception("queue_end_of_turn_failed", trace_id=trace_id, session_id=session_id)
            close_mark(session_id, trace_id)
            held = 0
            try:
                held = await hold_waiting(sid, launch.user_id)
                await notify(session_id, await list_open(sid, launch.user_id))
            except Exception:
                log.exception(
                    "queue_hold_after_failure_failed", trace_id=trace_id, session_id=session_id
                )
            return EndOfTurn("failed", held=held)
