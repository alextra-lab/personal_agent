"""Facts of the world, with who said them: choose them and share the result space (FRE-2002).

A fact is one sentence that a turn stated about its subject (what happened, why, which value). The
extraction writes it as a ``:Fact`` node (:meth:`MemoryService.write_facts`). ``search_memory``
returns the facts that fit the query beside the passages of the original messages (FRE-2001).
This module holds the part that needs no database and no model:

* :class:`FactHit` is one fact as the search reads it.
* :func:`select_facts` ranks the facts with the plain word ranking of the passages and fills a
  character budget, in time order.
* :func:`fill_result` shares the one space of the result between facts and passages: about 11,000
  characters, 3,500 for facts and the rest for passages, and what one side leaves unused goes to
  the other side.

A fact is never replaced by a later one in this step: the reader sees both with their dates. The
node has a place for a later ``replaced_by`` link, and nothing here reads or writes it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from personal_agent.memory.passages import (
    RESULT_CHARS,
    Piece,
    _json_chars,
    rank_passages,
    select_passages,
)

#: The share of the result space that facts get by default, in characters.
FACT_CHARS = 3_500
#: The share that passages get by default. Together with ``FACT_CHARS`` it is ``RESULT_CHARS``.
PASSAGE_SHARE_CHARS = RESULT_CHARS - FACT_CHARS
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
    return "group" if turn_visibility == "group" else f"private:{user_id}"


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
    total_chars: int = RESULT_CHARS,
    fact_chars: int = FACT_CHARS,
) -> tuple[list[FactHit], list[Piece]]:
    """Share one result space between facts and passages.

    Facts get ``fact_chars`` and passages get the rest. The space that one side leaves unused goes
    to the other side: first the passages take what the facts did not use, then the facts take what
    the passages did not use. The sum never goes above ``total_chars``.

    Args:
        facts: The candidate facts.
        pieces: The candidate passages.
        query: The question.
        total_chars: The space of the whole result.
        fact_chars: The share of the facts.

    Returns:
        The chosen facts and the chosen passages, each in time order.
    """
    first = select_facts(facts, query, limit_chars=fact_chars)
    chosen_pieces = select_passages(
        pieces, query, limit_chars=total_chars - sum(fact_cost(f) for f in first)
    )
    used_by_pieces = sum(_json_chars(p.text) for p in chosen_pieces)
    chosen_facts = select_facts(facts, query, limit_chars=total_chars - used_by_pieces)
    return chosen_facts, chosen_pieces
