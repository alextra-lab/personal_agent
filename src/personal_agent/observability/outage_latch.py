"""Log a condition once per outage, not once per tick (FRE-1851).

The gateway starts without Elasticsearch and attaches later, so an outage can last for hours. A
monitor that finds no client used to warn on every tick. Now it warns when the outage begins, and
again only after a tick with a client has ended that outage.

State is per event name and lives in the process. Single-threaded use on the event loop is the
only use, so there is no lock.
"""

from __future__ import annotations

_announced: set[str] = set()


def first_miss(event: str) -> bool:
    """Say whether this is the first miss of *event* in the current outage.

    Args:
        event: The event name the caller logs.

    Returns:
        ``True`` the first time after a start or after :func:`present`, else ``False``.
    """
    if event in _announced:
        return False
    _announced.add(event)
    return True


def present(event: str) -> None:
    """Record that the thing is there again, which ends the outage of *event*.

    Args:
        event: The event name that :func:`first_miss` was called with.
    """
    _announced.discard(event)


def reset() -> None:
    """Forget every outage. For tests."""
    _announced.clear()
