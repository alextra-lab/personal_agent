"""The JSON of a check for the routes and for the state event (FRE-2011)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from personal_agent.fact_check.store import CheckRow, ItemRow

#: The verdicts that an open item counts for in the red icon.
RED_VERDICTS: frozenset[str] = frozenset({"wrong", "values_differ"})


def open_count(items: Sequence[ItemRow]) -> int:
    """Count the open items with the verdict ``wrong`` or ``values_differ``."""
    return sum(1 for i in items if i.decision == "open" and i.verdict in RED_VERDICTS)


def icon(check: CheckRow, items: Sequence[ItemRow]) -> str | None:
    """Return the icon of an answer: ``grey``, ``red``, ``green`` or ``None``.

    ``grey`` while a check runs. ``red`` while an item that is ``wrong`` or ``values_differ`` is open.
    ``green`` when the main statement is confirmed and nothing is open. No icon without items.
    ``unclear`` and ``no_source`` show in the list only.

    Args:
        check: The check.
        items: Its items.

    Returns:
        The icon name or ``None``.
    """
    if check.state == "running":
        return "grey"
    if not items:
        return None
    if open_count(items) > 0:
        return "red"
    main = next((i for i in items if i.main), None)
    if main is not None and main.verdict == "confirmed":
        return "green"
    return None


def check_json(check: CheckRow, items: Sequence[ItemRow]) -> dict[str, Any]:
    """Return one check with its items for the API and the ``fact_check`` event.

    Args:
        check: The check.
        items: Its items, main claim first.

    Returns:
        A JSON-ready dict.
    """
    return {
        "id": str(check.id),
        "session_id": str(check.session_id),
        "message_id": check.message_id,
        "state": check.state,
        "reason": check.reason,
        "searches": check.searches,
        "cost_usd": round(check.cost_usd, 6),
        "seconds": round(check.seconds, 2),
        "judge": check.judge,
        "created_at": check.created_at.isoformat(),
        "finished_at": check.finished_at.isoformat() if check.finished_at else None,
        "icon": icon(check, items),
        "open_count": open_count(items),
        # The rounds (FRE-2031): the statements still to check, how many were listed, how many rounds ran, and
        # the listed ones that were not checked (counts by reason and relevance, no text).
        "pending": check.pending,
        "listed": check.listed,
        "rounds": check.rounds,
        "not_checked": check.not_checked,
        "items": [i.as_json() for i in items],
    }
