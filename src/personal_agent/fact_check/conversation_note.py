"""The note that tells the model of a conversation about a correction of the person (FRE-2016).

When the person decides an item of the facts check, the stored answer is not rewritten. The model reads the
decision in a harness tool exchange (``user_corrections``), once, in the turn after the decision:

* The note holds only what changed against the last note that is in view: a new correction, a new value, or
  a withdrawal (the decision left "corrected"). A withdrawal is written only when a correction note of the same
  item is in view.
* The state is the messages in view and the rows of Postgres. No process keeps any state, so a second process,
  a restart and a replayed history give the same note.
* A line is a pure function of the item. The last line of an item in view is compared to the line that the item
  gives now, so "nothing changed" is a string comparison.

This module holds no database code, so the execution context can import it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


#: A statement or a value is cut to this many characters. The route cleans both to 200 already.
MAX_TEXT_CHARS = 200
#: The note holds at most this many lines. A line that does not fit is not in view, so a later turn writes it.
MAX_LINES = 20

_LINE = re.compile(
    r"^- \[([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\] (.+)$", re.MULTILINE
)
_CORRECTED = "The user corrected"


@dataclass(frozen=True)
class DecidedItem:
    """One item of the facts check on which the person has decided at least once.

    Attributes:
        item_id: The item id (a lower-case UUID string).
        message_id: The trace id of the answer that holds the statement.
        statement: The checked statement.
        decision: ``open``, ``corrected``, ``kept`` or ``unimportant``.
        correction: The value of the person, when ``corrected``.
    """

    item_id: str
    message_id: str
    statement: str
    decision: str
    correction: str | None


def quoted(text: str) -> str:
    """Return the text on one line, cut to :data:`MAX_TEXT_CHARS`, with no double quote in it."""
    flat = " ".join(text.split()).replace('"', "'")
    return flat if len(flat) <= MAX_TEXT_CHARS else flat[: MAX_TEXT_CHARS - 1] + "…"


def corrected_line(item: DecidedItem) -> str:
    """Return the line of a correction.

    Args:
        item: An item whose decision is ``corrected`` and that has a value.

    Returns:
        One line.
    """
    return (
        f'- [{item.item_id}] {_CORRECTED} your statement "{quoted(item.statement)}". '
        f'The value of the user: "{quoted(item.correction or "")}".'
    )


def withdrawn_line(item: DecidedItem) -> str:
    """Return the line of a withdrawal.

    Args:
        item: An item whose decision left ``corrected``.

    Returns:
        One line.
    """
    return (
        f'- [{item.item_id}] The user withdrew the correction of your statement "{quoted(item.statement)}". '
        "The earlier value of the user no longer applies."
    )


def lines_in_view(messages: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Read the last line of each item from the correction notes in the messages.

    Only a tool message of the harness counts, so no user or assistant text can write a line. The history
    limit never turns this result into a stub (``session_history._KEPT_WHOLE``).

    Args:
        messages: The messages of the request.

    Returns:
        The last line of each item id, in the order of the messages.
    """
    # Imported here: the orchestrator package imports this module when it loads (a cycle at the top).
    from personal_agent.orchestrator.untrusted_channel import USER_CORRECTIONS_TOOL  # noqa: PLC0415

    last: dict[str, str] = {}
    for message in messages:
        content = message.get("content")
        if (
            message.get("role") != "tool"
            or message.get("name") != USER_CORRECTIONS_TOOL
            or not isinstance(content, str)
        ):
            continue
        for match in _LINE.finditer(content):
            last[match.group(1)] = match.group(0)
    return last


def new_lines(items: Sequence[DecidedItem], messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return the lines that the messages in view do not hold yet.

    An item counts only when the answer that holds its statement is in view: its assistant message carries
    the trace id.

    Args:
        items: The decided items of the conversation, oldest first.
        messages: The messages of the request, before the note.

    Returns:
        The new lines, at most :data:`MAX_LINES` (the newest items).
    """
    answers = {
        str(m["trace_id"]) for m in messages if m.get("role") == "assistant" and m.get("trace_id")
    }
    seen = lines_in_view(messages)
    out: list[str] = []
    for item in items:
        if item.message_id not in answers:
            continue
        last = seen.get(item.item_id)
        if item.decision == "corrected" and item.correction:
            line = corrected_line(item)
            if last != line:
                out.append(line)
        elif last is not None and last.partition("] ")[2].startswith(_CORRECTED):
            out.append(withdrawn_line(item))
    return out[-MAX_LINES:]


def note_text(items: Sequence[DecidedItem], messages: Sequence[Mapping[str, Any]]) -> str | None:
    """Return the note for the next request, or ``None`` when nothing changed.

    Args:
        items: The decided items of the conversation, oldest first.
        messages: The messages of the request, before the note.

    Returns:
        The lines joined by a newline, or ``None``.
    """
    lines = new_lines(items, messages)
    return "\n".join(lines) if lines else None
