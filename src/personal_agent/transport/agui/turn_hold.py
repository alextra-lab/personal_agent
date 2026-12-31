"""Facts that hold the waiting messages of a session as drafts (FRE-1997).

When a turn ends, the server decides whether the messages that the owner sent during the turn
may start the next turn. Three facts say no, and the turn itself does not keep them:

* **Stop.** ``USER_CANCEL`` sets a flag, and the executor clears it as soon as it has sent
  ``CANCELLED``. At the end of the turn the flag is gone. (FRE-2034: the flag is also cleared when
  the service accepts a request and when it starts a queued turn, never at the start of the
  executor, so a Stop that comes after the send is not lost.)
* **An unanswered card.** A question or an approval that ended by its timeout, or because no
  client was connected, is a card that the owner did not answer.

Each fact is a time stamp of the session on the event loop clock. A turn asks "did the fact
happen since my start?", so a Stop of an earlier turn never holds the messages of a later one.
The state is in the process, like the waiters of ``ws_endpoint``: the service runs one worker.

A Stop can also come before the request of its turn (FRE-2034): the app shows Stop from the moment
of the send, and the POST leaves later. The app sends the ``client_msg_id`` of the turn with the
Stop. The service remembers that id for a short time (see ``note_stopped_message``), and a request
with that id ends at once, with no model call. The ids belong to the authenticated user and the
session, and their number and their age are bounded.

This module imports nothing from the service, so the transport can call it without a cycle.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from uuid import UUID

#: How long a stopped id is remembered. The POST of a send can wait for the place of the device
#: (up to 4 s) and for the network, so the time is far above that, and far below a conversation.
STOPPED_ID_TTL_SECONDS = 300.0
#: How many ids one session keeps. The oldest goes first.
STOPPED_IDS_PER_SESSION = 16
#: How many (user, session) pairs the memory holds. The pair that was used longest ago goes first.
STOPPED_SESSIONS_MAX = 256
#: The longest id that is accepted. A ``client_msg_id`` is a UUID (36 characters).
_MAX_ID_LENGTH = 64

_stopped_at: dict[str, float] = {}
_card_unanswered_at: dict[str, float] = {}
#: ``(user id, session id) -> {client_msg_id: time of the Stop}``, oldest first.
_stopped_ids: OrderedDict[tuple[str, str], OrderedDict[str, float]] = OrderedDict()
_clock = time.monotonic


def _now() -> float:
    return asyncio.get_running_loop().time()


def note_stop(session_id: str) -> None:
    """Record that the owner pressed Stop on the session.

    Args:
        session_id: The session.
    """
    _stopped_at[session_id] = _now()


def note_card_unanswered(session_id: str) -> None:
    """Record that a card of the session ended without an answer of the owner.

    Args:
        session_id: The session.
    """
    _card_unanswered_at[session_id] = _now()


def stopped_since(session_id: str, since: float) -> bool:
    """Tell whether the owner pressed Stop at or after ``since``.

    Args:
        session_id: The session.
        since: A reading of the event loop clock, normally the start of a turn.

    Returns:
        ``True`` when a Stop is recorded at or after ``since``.
    """
    stamp = _stopped_at.get(session_id)
    return stamp is not None and stamp >= since


def card_unanswered_since(session_id: str, since: float) -> bool:
    """Tell whether a card ended without an answer at or after ``since``.

    Args:
        session_id: The session.
        since: A reading of the event loop clock, normally the start of a turn.

    Returns:
        ``True`` when such an ending is recorded at or after ``since``.
    """
    stamp = _card_unanswered_at.get(session_id)
    return stamp is not None and stamp >= since


def _valid_id(client_msg_id: object) -> str | None:
    """Return the id when it is a short printable string, else ``None``."""
    if (
        isinstance(client_msg_id, str)
        and 0 < len(client_msg_id) <= _MAX_ID_LENGTH
        and client_msg_id.isprintable()
    ):
        return client_msg_id
    return None


def _expire(ids: OrderedDict[str, float], now: float) -> None:
    for key in [k for k, stamp in ids.items() if now - stamp > STOPPED_ID_TTL_SECONDS]:
        del ids[key]


def note_stopped_message(user_id: UUID, session_id: str, client_msg_id: object) -> None:
    """Remember that the owner pressed Stop for the message with this id (FRE-2034).

    The request of that message may not have reached the service yet. The memory is bounded in
    time (``STOPPED_ID_TTL_SECONDS``) and in number (``STOPPED_IDS_PER_SESSION`` for each session,
    ``STOPPED_SESSIONS_MAX`` sessions). A value that is not a short printable string is ignored.

    Args:
        user_id: The authenticated user of the connection that sent the Stop.
        session_id: The session of that connection.
        client_msg_id: The id that the app sent with the Stop. Any type: the value comes from a client.
    """
    valid = _valid_id(client_msg_id)
    if valid is None:
        return
    now = _clock()
    key = (str(user_id), session_id)
    ids = _stopped_ids.pop(key, None)
    if ids is None:
        ids = OrderedDict()
    _expire(ids, now)
    ids.pop(valid, None)
    ids[valid] = now
    while len(ids) > STOPPED_IDS_PER_SESSION:
        ids.popitem(last=False)
    _stopped_ids[key] = ids
    while len(_stopped_ids) > STOPPED_SESSIONS_MAX:
        _stopped_ids.popitem(last=False)


def is_message_stopped(user_id: UUID, session_id: str, client_msg_id: str | None) -> bool:
    """Tell whether the owner pressed Stop for the message with this id (FRE-2034).

    The answer is the same for every call until the id expires, so a second request with the same
    id (a retry of the app) is stopped too.

    Args:
        user_id: The authenticated user of the request.
        session_id: The session of the request.
        client_msg_id: The ``client_msg_id`` of the request, or ``None`` for an old app.

    Returns:
        ``True`` when this user stopped this id on this session, and the Stop is still remembered.
    """
    if client_msg_id is None:
        return False
    key = (str(user_id), session_id)
    ids = _stopped_ids.get(key)
    if ids is None:
        return False
    _expire(ids, _clock())
    if not ids:
        del _stopped_ids[key]
        return False
    return client_msg_id in ids
