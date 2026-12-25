"""Facts that hold the waiting messages of a session as drafts (FRE-1997).

When a turn ends, the server decides whether the messages that the owner sent during the turn
may start the next turn. Three facts say no, and the turn itself does not keep them:

* **Stop.** ``USER_CANCEL`` sets a flag, and the executor clears it as soon as it has sent
  ``CANCELLED``. At the end of the turn the flag is gone.
* **An unanswered card.** A question or an approval that ended by its timeout, or because no
  client was connected, is a card that the owner did not answer.

Each fact is a time stamp of the session on the event loop clock. A turn asks "did the fact
happen since my start?", so a Stop of an earlier turn never holds the messages of a later one.
The state is in the process, like the waiters of ``ws_endpoint``: the service runs one worker.

This module imports nothing from the service, so the transport can call it without a cycle.
"""

from __future__ import annotations

import asyncio

_stopped_at: dict[str, float] = {}
_card_unanswered_at: dict[str, float] = {}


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
