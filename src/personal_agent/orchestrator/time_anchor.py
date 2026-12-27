"""Stored times for replayed turns and recalled memories (FRE-1918).

The model has no clock of its own. A replayed earlier user message and a recalled memory
carry no time unless the harness writes it. Without one, the model guesses ("yesterday"
for a turn 13 minutes old).

Every time here is the **stored** time: the ``timestamp`` the session store wrote with the
message, the episode's own time, the entity's ``first_seen`` / ``last_seen``. None is the
current time, and none is relative ("13 min ago"). The text of a replayed turn is a pure
function of its stored record. It is the same on every later turn, so the cached prefix
of the conversation does not move (ADR-0081). The model works out "how long ago" from the
current time of the turn, which the volatile block already carries.

All times render in UTC. A fixed zone keeps the text stable if the place of the user
changes between turns.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

_REPLAY_MARKER = "[earlier turn, "


def parse_stored_time(value: object) -> datetime | None:
    """Read a stored time as an aware UTC datetime.

    Args:
        value: An ISO-8601 string, a ``datetime`` or a Neo4j ``DateTime`` (``to_native``).
            A value without a zone reads as UTC.

    Returns:
        The instant in UTC, or ``None`` when the value is absent or unreadable.
    """
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif hasattr(value, "to_native"):
        native = value.to_native()
        if not isinstance(native, datetime):
            return None
        parsed = native
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def format_utc_minute(value: object) -> str | None:
    """Render a stored time as ``2026-12-21 05:43 UTC``, or ``None`` when it has no time."""
    parsed = parse_stored_time(value)
    return parsed.strftime("%Y-%m-%d %H:%M UTC") if parsed else None


def format_utc_date(value: object) -> str | None:
    """Render a stored time as ``2026-12-21``, or ``None`` when it has no time."""
    parsed = parse_stored_time(value)
    return parsed.strftime("%Y-%m-%d") if parsed else None


def seen_clause(first_seen: object, last_seen: object) -> str | None:
    """Describe when an entity was seen, from its stored dates.

    Args:
        first_seen: The entity's stored ``first_seen``.
        last_seen: The entity's stored ``last_seen``.

    Returns:
        ``first seen D1, last seen D2``; ``seen D`` when both fall on one day; one half when
        the other is missing; ``None`` when neither is stored.
    """
    first = format_utc_date(first_seen)
    last = format_utc_date(last_seen)
    if first and last:
        return f"seen {first}" if first == last else f"first seen {first}, last seen {last}"
    if first:
        return f"first seen {first}"
    if last:
        return f"last seen {last}"
    return None


_SENT_FORM_OPEN = "<turn_context>"


def _stamp(timestamp: object) -> str | None:
    rendered = format_utc_minute(timestamp)
    return f"{_REPLAY_MARKER}{rendered}]" if rendered else None


def stamp_replayed_turns(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give each replayed earlier user message its stored time, as one leading line.

    Only user messages are stamped, once each, and only when the store kept a readable
    ``timestamp`` for them. A message that already carries the line is left alone, so the
    call is safe on a history that was stamped before. The input is not mutated.

    Args:
        messages: The session history, before this turn's own user message is appended.

    Returns:
        A new list. A stamped message is a copy whose content starts with
        ``[earlier turn, YYYY-MM-DD HH:MM UTC]`` and a newline (a leading text block for a
        block-form message).
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        # FRE-1997: a message that the owner sent during a turn is part of that turn, and the model
        # read it without a stamp. A stamp would change its bytes after the first request.
        stamp = (
            _stamp(message.get("timestamp"))
            if message.get("role") == "user" and message.get("mid_turn") is not True
            else None
        )
        content = message.get("content")
        if isinstance(content, str) and content.startswith(_SENT_FORM_OPEN):
            # FRE-1990: a user message stored as it was sent has its own block with the date and
            # the time of that turn. A stamp line would change the bytes of the sent form. The
            # plain text that a reader without kept results gets is stamped as before.
            plain = message.get("plain_content")
            if (
                stamp is not None
                and isinstance(plain, str)
                and not plain.startswith(_REPLAY_MARKER)
            ):
                out.append({**message, "plain_content": f"{stamp}\n{plain}"})
            else:
                out.append(message)
            continue
        if stamp is None:
            out.append(message)
        elif isinstance(content, str):
            if content.startswith(_REPLAY_MARKER):
                out.append(message)
            else:
                out.append({**message, "content": f"{stamp}\n{content}"})
        elif isinstance(content, list):
            first = content[0] if content else None
            already = (
                isinstance(first, dict)
                and first.get("type") == "text"
                and str(first.get("text", "")).startswith(_REPLAY_MARKER)
            )
            out.append(
                message
                if already
                else {**message, "content": [{"type": "text", "text": stamp}, *content]}
            )
        else:
            out.append(message)
    return out
