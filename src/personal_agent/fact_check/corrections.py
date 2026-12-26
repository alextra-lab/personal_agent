"""Carry a correction of the person into the memory (FRE-2011).

When the person marks an item "corrected", the answer in the conversation is not rewritten. The memory gets
the correction in the smallest honest way:

* The ``:Fact`` nodes of that turn (the owner's own) whose words cover most words of the statement take the
  correction as their text. The old text stays in ``content_before_correction``.
* A turn that the consolidator has not written yet: the consolidator calls :func:`apply_to_extraction` before it
  writes the facts, and the same match replaces the text.

What it does not reach: the text of the answer in the conversation, the ``Turn`` node (``assistant_response``,
summary), the message passages of the search, the embeddings, the entities and their descriptions, the facts of
other turns that repeat the claim, and a fact that the extraction worded with other words (the match is by the
words of the statement, so a miss leaves the fact as it is). ``memory_facts_corrected`` of the item says how many
facts the correction reached.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from typing import Any
from uuid import UUID

import structlog

from personal_agent.config import settings
from personal_agent.fact_check import store
from personal_agent.fact_check.passages import words

log = structlog.get_logger(__name__)

#: A fact matches a statement when it holds at least this share of the statement's words, and at least two.
MATCH_SHARE = 0.6
MIN_SHARED = 2


def matches(statement: str, fact_text: str) -> bool:
    """Tell whether a fact text covers the statement.

    Args:
        statement: The statement that was checked.
        fact_text: The text of a stored or extracted fact.

    Returns:
        ``True`` when the fact holds at least 60 percent of the statement's words, and two or more.
    """
    wanted = words(statement)
    if not wanted:
        return False
    shared = len(wanted & words(fact_text))
    return shared >= MIN_SHARED and shared / len(wanted) >= MATCH_SHARE


async def apply_to_memory(
    memory: Any, *, user_id: UUID, turn_id: str, statement: str, correction: str
) -> int:
    """Correct the facts of one turn that are already in the memory.

    Args:
        memory: The :class:`~personal_agent.memory.service.MemoryService`.
        user_id: The owner of the turn.
        turn_id: The trace id of the turn.
        statement: The statement that was checked.
        correction: The corrected text.

    Returns:
        The number of facts changed. 0 when none matches, or when the memory is not connected.
    """
    return int(
        await memory.correct_turn_facts(
            user_id=user_id,
            turn_id=turn_id,
            matches=lambda fact_text: matches(statement, fact_text),
            correction=correction,
        )
    )


async def apply_to_extraction(
    user_id: UUID | None, turn_id: str, facts: Sequence[MutableMapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Replace the text of extracted facts that a correction of the person covers (the consolidator calls it).

    It never raises: a fault leaves the facts as they are. With the switch off it does nothing.

    Args:
        user_id: The owner of the turn.
        turn_id: The trace id of the turn.
        facts: The facts that the extraction produced, each with ``content``.

    Returns:
        The facts, with the corrected text where a correction matched.
    """
    if not settings.fact_check_enabled or user_id is None or not facts:
        return list(facts)
    try:
        corrections = await store.corrected_statements(user_id, turn_id)
    except Exception:  # noqa: BLE001 - the consolidation must not fail for an aid
        log.warning("fact_check_corrections_unreadable", turn_id=turn_id)
        return list(facts)
    if not corrections:
        return list(facts)
    out: list[Mapping[str, Any]] = []
    changed = 0
    for fact in facts:
        content = str(fact.get("content") or "")
        replacement = next((c for s, c in corrections if matches(s, content)), None)
        if replacement is not None:
            fact = {**fact, "content": replacement}
            changed += 1
        out.append(fact)
    log.info("fact_check_corrections_applied", turn_id=turn_id, facts_changed=changed)
    return out
