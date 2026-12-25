"""Facts of the world, with who said them: choose them and share the result space (FRE-2002).

A fact is one sentence that a turn stated about its subject (what happened, why, which value). The
extraction writes it as a ``:Fact`` node (:meth:`MemoryService.write_facts`). ``search_memory``
returns the facts that fit the query beside the passages of the original messages (FRE-2001).
This module holds the part that needs no database and no model:

* :class:`FactHit` is one fact as the search reads it.
* :func:`select_facts` ranks the facts with the plain word ranking of the passages and fills a
  character budget, in time order.
* :func:`fill_result` chooses the facts and the passages of a result, each in its own space of
  11,000 characters (about 22,000 together). The two do not share a space.

A fact is never replaced by a later one in this step: the reader sees both with their dates. The
node has a place for a later ``replaced_by`` link, and nothing here reads or writes it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from personal_agent.memory.models import conversation_mark
from personal_agent.memory.passages import (
    RESULT_CHARS,
    Piece,
    _json_chars,
    rank_passages,
    select_passages,
)

#: The space of the facts in a result, in characters. Facts and passages do NOT share one space:
#: each has its own (the measurement of 2026-12-25: with 11,000 characters of each, 44 of 48 and
#: 26 of 39 right; with one shared space of 11,000, 41 and 17).
FACT_CHARS = 11_000
#: The space of the passages in a result, in characters. It is the space of FRE-2001.
PASSAGE_CHARS = RESULT_CHARS
#: What the fixed part of one fact costs in the result (the date, the speaker and the labels), in
#: characters. A fact is short, about 110 characters, so without it the lines of a result would be
#: a third longer than its budget. The study counted the same part of each line in its space.
FACT_ITEM_CHARS = 40


@dataclass(frozen=True)
class FactHit:
    """One stored fact, as the search reads it.

    Attributes:
        fact_id: The stable id of the fact.
        text: The sentence, with the secrets redacted.
        about: The names of the entities that the fact is about.
        stated_by: Who stated it in the turn, as the model said it: ``user`` or ``assistant``.
        asserted_by: Who the words of the turn support, derived in Python: ``user`` or ``agent``.
        timestamp: When the turn took place.
        turn_id: The turn that holds the fact.
        session_id: The session of that turn.
    """

    fact_id: str
    text: str
    about: tuple[str, ...]
    stated_by: Literal["user", "assistant"]
    asserted_by: Literal["user", "agent"]
    timestamp: datetime
    turn_id: str
    session_id: str


def fact_visibility(turn_visibility: str, user_id: str) -> str:
    """Return the visibility that a fact gets: the visibility of its conversation (FRE-2002).

    This is the ONE place where a fact gets its visibility. A fact is as visible as the turn that
    stated it. The search that reads facts (``MemoryService.fact_candidates``) uses the filter of
    every other node: the owner reads the fact, and every user reads it when it is marked
    ``group``. Any value other than ``group`` is stored as ``private:<user_id>``, the form that
    this filter reads, so a new or unknown value never widens who reads a fact.

    Args:
        turn_visibility: The visibility of the turn that stated the fact.
        user_id: The owner of the turn.

    Returns:
        ``"group"`` or ``"private:<user_id>"``.
    """
    return conversation_mark("group" if turn_visibility == "group" else "private", user_id)


def fact_id_for(user_id: str, turn_id: str, content: str) -> str:
    """Return the stable id of a fact: the same turn and sentence give the same id.

    Args:
        user_id: The owner of the turn.
        turn_id: The turn that stated the fact.
        content: The sentence.

    Returns:
        A hex id. A second write of the same fact finds its node and adds nothing.
    """
    key = f"{user_id}\x1f{turn_id}\x1f{' '.join(content.split()).casefold()}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def fact_cost(fact: FactHit) -> int:
    """Return the characters that a fact takes in the result: its sentence, its names and its labels."""
    return FACT_ITEM_CHARS + _json_chars(fact.text) + sum(_json_chars(n) for n in fact.about)


def select_facts(
    facts: Sequence[FactHit], query: str, *, limit_chars: int = FACT_CHARS
) -> list[FactHit]:
    """Fill a character budget with the facts that fit the query best.

    The ranking is the one of the passages (:func:`rank_passages`), run over the sentences of the
    facts given. The best fact comes first until the budget is full.

    Args:
        facts: The candidate facts.
        query: The question.
        limit_chars: The most characters (see :func:`fact_cost`).

    Returns:
        The chosen facts in time order: by turn time, then turn, then by id.
    """
    if not facts or limit_chars <= 0:
        return []
    chosen: list[FactHit] = []
    used = 0
    for i in rank_passages([f.text for f in facts], query):
        cost = fact_cost(facts[i])
        if used + cost > limit_chars:
            break
        chosen.append(facts[i])
        used += cost
    return sorted(chosen, key=lambda f: (f.timestamp, f.turn_id, f.fact_id))


def fill_result(
    facts: Sequence[FactHit],
    pieces: Sequence[Piece],
    query: str,
    *,
    fact_chars: int = FACT_CHARS,
    passage_chars: int = PASSAGE_CHARS,
) -> tuple[list[FactHit], list[Piece]]:
    """Choose the facts and the passages of a result, each in its own space.

    Facts fill up to ``fact_chars`` and passages up to ``passage_chars``. What one side leaves
    unused is lost to the other side: the two do not share a space. The result holds about
    22,000 characters at most.

    Args:
        facts: The candidate facts.
        pieces: The candidate passages.
        query: The question.
        fact_chars: The space of the facts.
        passage_chars: The space of the passages.

    Returns:
        The chosen facts and the chosen passages, each in time order.
    """
    return (
        select_facts(facts, query, limit_chars=fact_chars),
        select_passages(pieces, query, limit_chars=passage_chars),
    )
