"""The message of the person in this turn, and the visibility of its conversation (FRE-2004).

``outline_change`` refuses to replace a stored value unless the assistant quotes, in the words of the person,
that they took the old value back. The tool can only check the quote against the message of this turn. The
orchestrator sets that message here, in the parent task of a tool round, as :mod:`owner_context` does for the
owner marker. A task that no turn started, such as a background job, has none, and a quote cannot be checked
there.

The same module holds the visibility of the conversation (``private`` or ``group``, FRE-674). The outline
tools refuse a group conversation, because the words of the assistant in a group conversation become group
memory. The orchestrator sets the value from the session row. A task that no turn started has none, and the
tools treat that as a refusal.

The text is never logged from here.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

_TURN_MESSAGE: ContextVar[str | None] = ContextVar("turn_message", default=None)
_SESSION_VISIBILITY: ContextVar[str | None] = ContextVar("session_visibility", default=None)


def current_turn_message() -> str | None:
    """Return the message of the person in the turn that the current context belongs to.

    Returns:
        The message, or ``None`` when no turn set one.
    """
    return _TURN_MESSAGE.get()


def bind_turn_message(message: str | None) -> Token[str | None]:
    """Set the message of the person for the current context.

    Args:
        message: The message of this turn, or ``None`` to clear it.

    Returns:
        The token for :func:`reset_turn_message`.
    """
    return _TURN_MESSAGE.set(message)


def reset_turn_message(token: Token[str | None]) -> None:
    """Undo :func:`bind_turn_message`.

    Args:
        token: The value that :func:`bind_turn_message` returned.
    """
    _TURN_MESSAGE.reset(token)


def current_session_visibility() -> str | None:
    """Return the visibility of the conversation that the current context belongs to.

    Returns:
        ``private`` or ``group`` as the session row holds it, or ``None`` when no turn set one.
    """
    return _SESSION_VISIBILITY.get()


def bind_session_visibility(visibility: str | None) -> Token[str | None]:
    """Set the visibility of the conversation for the current context.

    Args:
        visibility: The value of the session row, or ``None`` to clear it.

    Returns:
        The token for :func:`reset_session_visibility`.
    """
    return _SESSION_VISIBILITY.set(visibility)


def reset_session_visibility(token: Token[str | None]) -> None:
    """Undo :func:`bind_session_visibility`.

    Args:
        token: The value that :func:`bind_session_visibility` returned.
    """
    _SESSION_VISIBILITY.reset(token)
