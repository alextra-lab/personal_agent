"""The probe-turn marker: one context variable that every write path reads (FRE-1886).

A probe turn is a test turn that an automated runner sends to the live service under its own
identity. It must not reach the owner's memory, Captain's Log or location, and it has a daily
cost cap. The marker lives in a context variable so that a background task, a sub-agent and a
model call inherit it from the request that started them, with no argument to thread.

The marker is bound once at request ingress, from the verified identity (``RequestUser.is_probe``)
and from nothing else. This module imports only the standard library and ``structlog``, so any
layer (memory, cost gate, telemetry) can import it without a cycle.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

import structlog

_PROBE_TURN: ContextVar[bool] = ContextVar("probe_turn", default=False)


def is_probe_turn() -> bool:
    """Return whether the current context belongs to a probe turn.

    Returns:
        ``True`` inside a context that :func:`bind_probe_turn` marked, else ``False``.
    """
    return _PROBE_TURN.get()


def bind_probe_turn(probe_turn: bool) -> Token[bool] | None:
    """Mark the current context as a probe turn, and tag every log event with it.

    Args:
        probe_turn: ``RequestUser.is_probe`` of the request. ``False`` binds nothing.

    Returns:
        The token for :func:`reset_probe_turn`, or ``None`` when ``probe_turn`` is false.
    """
    if not probe_turn:
        return None
    structlog.contextvars.bind_contextvars(probe_turn=True)
    return _PROBE_TURN.set(True)


def reset_probe_turn(token: Token[bool] | None) -> None:
    """Undo :func:`bind_probe_turn`. Call it in a ``finally``.

    Args:
        token: The value that :func:`bind_probe_turn` returned.
    """
    if token is None:
        return
    _PROBE_TURN.reset(token)
    structlog.contextvars.unbind_contextvars("probe_turn")
