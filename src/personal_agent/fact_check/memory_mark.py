"""Mark the turns that the person corrected, where the memory shows them (FRE-2016).

``search_memory`` and the recall of the gateway show the stored text of an earlier turn: the summary, the
answer of the assistant, a passage. The stored text is not rewritten when the person corrects a statement of an
answer. These readers ask here for the corrections of the turns they are about to show, and put them next to the
old text, so that the model reads both.

One read for all turns of a result. It reads the rows of the caller only (another user's correction is never
shown), and only the items that are ``corrected`` now (a withdrawn decision gives no mark). It never raises: a
failed read gives no mark, and the result goes on without it. No log line holds a statement or a value.
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

import structlog

from personal_agent.config import settings
from personal_agent.fact_check.conversation_note import quoted
from personal_agent.probe_context import is_probe_turn

log = structlog.get_logger(__name__)

#: A turn shows at most this many corrections.
MAX_PER_TURN = 3
#: What a mark says to the model, once per result.
MARK_NOTE = (
    "A turn with user_correction holds a statement that the user corrected later. "
    "The stored text is the old one: read the value of the user next to it."
)


async def corrections_by_turn(
    user_id: UUID | None, turn_ids: Iterable[str], *, trace_id: str | None = None
) -> dict[str, list[dict[str, str]]]:
    """Read the corrections of some turns of one user.

    Args:
        user_id: The caller. ``None`` reads nothing.
        turn_ids: The trace ids of the turns that a reader is about to show.
        trace_id: The trace of the request, for the log.

    Returns:
        For each corrected turn: up to :data:`MAX_PER_TURN` entries with ``statement`` and ``value``, each
        on one line and cut like a line of the note. Empty with the check off, on a probe turn, for no user, and
        on a failed read.
    """
    ids = sorted({t for t in turn_ids if t})
    if user_id is None or not ids or not settings.fact_check_enabled or is_probe_turn():
        return {}
    from personal_agent.fact_check import store  # noqa: PLC0415

    try:
        found = await store.corrected_statements(user_id, ids)
    except Exception as exc:  # noqa: BLE001 - the mark is an aid; the result goes on without it
        log.warning("fact_marks_unreadable", trace_id=trace_id, error_type=type(exc).__name__)
        return {}
    out: dict[str, list[dict[str, str]]] = {}
    for row in found:
        entries = out.setdefault(row.message_id, [])
        if len(entries) < MAX_PER_TURN:
            entries.append(
                {
                    "statement": quoted(row.statement),
                    "value": quoted(row.correction),
                }
            )
    return out


def mark_sentence(entries: Iterable[dict[str, str]]) -> str:
    """Return the marks of a turn as one sentence, for a reader that shows plain text.

    Args:
        entries: The entries of :func:`corrections_by_turn` for one turn.

    Returns:
        The sentence, or ``""`` for no entry.
    """
    return " ".join(
        f'The user corrected the statement "{e["statement"]}" to "{e["value"]}".' for e in entries
    )
