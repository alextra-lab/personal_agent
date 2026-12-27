"""Carry a correction of the person into the memory (FRE-2011).

When the person marks an item "corrected", the answer in the conversation is not rewritten. The memory gets
the correction in the smallest honest way:

* Of the ``:Fact`` nodes of that turn (the owner's own), ONE takes the correction as its text: the fact that holds
  the highest share of the words of the statement (at least 60 percent and two words). When two facts tie, none
  changes. The match reads the text that the fact had before any correction, so a second correction finds the
  same fact and replaces the first. The old text stays in ``content_before_correction``, and the fact keeps the id
  of the item. When the decision leaves "corrected", the old text comes back.
* A bare value ("1889", at most three words) does not become the whole fact. When the fact holds one number and the
  value starts with a number, the value replaces that number in the sentence. Else the fact becomes the statement
  plus ``Correction: <value>``.
* A turn that the consolidator has not written yet: the consolidator calls :func:`apply_to_extraction` before it
  writes the facts, and the same choice and the same composition apply. The fact is written with
  ``content_before_correction`` and ``corrected_by`` too (FRE-2016), so that a later "kept" restores it.

A sentence of a web page reaches the memory only after the person saw it and saved it: the app shows the
``found`` text, the person taps "Correct it" or edits the text, and the body of the decision route carries it.

What it does not reach: the text of the answer in the conversation, the ``Turn`` node (``assistant_response``,
summary), the message passages of the search, the embeddings, the entities and their descriptions, the facts of
other turns that repeat the claim, and a fact that the extraction worded with other words (the match is by the
words of the statement, so a miss leaves the fact as it is). ``memory_facts_corrected`` of the item says how many
facts the correction reached.
"""

from __future__ import annotations

import re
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


_NUMBER = re.compile(r"\d+(?:[.,:/\-]\d+)*")
#: A value of at most this many words is "bare": it names a value, not a sentence.
BARE_WORDS = 3


def share(statement: str, fact_text: str) -> float:
    """Return the share of the statement's words that a fact text holds, or 0 when it is too small a match.

    Args:
        statement: The statement that was checked.
        fact_text: The text of a stored or extracted fact.

    Returns:
        A number from 0 to 1. 0 when fewer than two words are shared or the share is under 60 percent.
    """
    wanted = words(statement)
    if not wanted:
        return 0.0
    shared = len(wanted & words(fact_text))
    ratio = shared / len(wanted)
    return ratio if shared >= MIN_SHARED and ratio >= MATCH_SHARE else 0.0


def matches(statement: str, fact_text: str) -> bool:
    """Tell whether a fact text covers the statement (see :func:`share`)."""
    return share(statement, fact_text) > 0.0


def choose(statement: str, texts: Sequence[str]) -> int | None:
    """Pick the one fact that a correction changes.

    Args:
        statement: The statement that was checked.
        texts: The texts that the facts of the turn had before any correction.

    Returns:
        The index of the fact with the highest share, or ``None`` when none matches or two facts tie.
    """
    scores = [share(statement, t) for t in texts]
    best = max(scores, default=0.0)
    if best <= 0.0 or scores.count(best) != 1:
        return None
    return scores.index(best)


def compose(statement: str, original: str, correction: str) -> str:
    """Return the new text of a fact for a correction.

    A correction of more than three words is a sentence and is the new text. A bare value replaces the one number
    of the fact when the value starts with a number. Else the new text is the statement plus ``Correction:`` and
    the value, so that the wrong value stays out of the sentence of the memory as a plain claim.

    Args:
        statement: The statement that was checked.
        original: The text of the fact before any correction.
        correction: The text that the person saved.

    Returns:
        The new text.
    """
    value = " ".join(correction.split())
    if len(value.split()) > BARE_WORDS:
        return value
    first, _, rest = value.partition(" ")
    numbers = list(_NUMBER.finditer(original))
    if len(numbers) == 1 and _NUMBER.fullmatch(first):
        old = numbers[0]
        after = original[old.end() :]
        if not rest or after.lstrip().lower().startswith(rest.lower()):
            return original[: old.start()] + first + after
    base = statement.strip()
    if base and base[-1] not in ".!?":
        base += "."
    return f"{base} Correction: {value}"


async def apply_to_memory(
    memory: Any, *, user_id: UUID, turn_id: str, item_id: UUID, statement: str, correction: str
) -> int:
    """Correct the one fact of a turn that is already in the memory.

    Args:
        memory: The :class:`~personal_agent.memory.service.MemoryService`.
        user_id: The owner of the turn.
        turn_id: The trace id of the turn.
        item_id: The item of the facts check, kept on the fact so that the decision can be undone.
        statement: The statement that was checked.
        correction: The text that the person saved.

    Returns:
        The number of facts changed (0 or 1). 0 when none matches, two tie, or the memory is not connected.
    """
    return int(
        await memory.correct_turn_facts(
            user_id=user_id,
            turn_id=turn_id,
            item_id=str(item_id),
            choose=lambda texts: choose(statement, texts),
            compose=lambda original: compose(statement, original, correction),
        )
    )


async def restore_in_memory(memory: Any, *, user_id: UUID, turn_id: str, item_id: UUID) -> int:
    """Give back the old text of the fact that this item corrected (the decision left "corrected").

    Args:
        memory: The :class:`~personal_agent.memory.service.MemoryService`.
        user_id: The owner of the turn.
        turn_id: The trace id of the turn.
        item_id: The item.

    Returns:
        The number of facts restored.
    """
    return int(
        await memory.restore_turn_facts(user_id=user_id, turn_id=turn_id, item_id=str(item_id))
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
        corrections = await store.corrected_statements(user_id, [turn_id])
    except Exception:  # noqa: BLE001 - the consolidation must not fail for an aid
        log.warning("fact_check_corrections_unreadable", turn_id=turn_id)
        return list(facts)
    if not corrections:
        return list(facts)
    out: list[Mapping[str, Any]] = [dict(f) for f in facts]
    originals = [str(f.get("content") or "") for f in facts]
    touched: set[int] = set()
    for found in corrections:
        index = choose(found.statement, originals)
        if index is not None:
            # FRE-2016: the old text and the item go with the fact, as a correction after the write does.
            # Without them a later "kept" has nothing to give back.
            out[index] = {
                **out[index],
                "content": compose(found.statement, originals[index], found.correction),
                "content_before_correction": originals[index],
                "corrected_by": str(found.item_id),
            }
            touched.add(index)
    changed = len(touched)
    log.info("fact_check_corrections_applied", turn_id=turn_id, facts_changed=changed)
    return out
