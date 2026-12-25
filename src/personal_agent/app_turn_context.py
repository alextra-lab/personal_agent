"""The app-turn marker: one context variable for "the app started this turn" (FRE-1998 part C).

A turn that the app started through ``/chat/stream`` has the owner behind it, even when the
app has not opened a socket for the session yet (the phone is locked). A card of such a turn
waits for the owner and sends the owner push. An eval run, a ``/chat`` call and a probe turn
have no owner behind them: their cards refuse at once.

The marker is bound once, where the stream turn starts, and it ends with the turn: the context
variable lives in the turn's task, so a tool call and a sub-agent inherit it, and nothing
outlives the task. This module imports only the standard library, like ``probe_context``.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

_APP_TURN: ContextVar[bool] = ContextVar("app_turn", default=False)


def is_app_turn() -> bool:
    """Return whether the current context belongs to a turn that the app started.

    Returns:
        ``True`` inside a context that :func:`bind_app_turn` marked, else ``False``.
    """
    return _APP_TURN.get()


def bind_app_turn() -> Token[bool]:
    """Mark the current context as a turn that the app started.

    Returns:
        The token for :func:`reset_app_turn`.
    """
    return _APP_TURN.set(True)


def reset_app_turn(token: Token[bool] | None) -> None:
    """Undo :func:`bind_app_turn`. Call it in a ``finally``.

    Args:
        token: The value that :func:`bind_app_turn` returned, or ``None`` for no mark.
    """
    if token is None:
        return
    _APP_TURN.reset(token)
