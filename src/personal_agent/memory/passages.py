"""Passages of stored messages: cut, rank and choose (FRE-2001).

``search_memory`` reads the original messages of the best turns, question and answer, and shows
the passages that fit the query. This module holds the part that needs no database and no model:

* :func:`cut_passages` cuts a message into passages of about 1,100 characters at paragraph or
  sentence borders.
* :func:`rank_passages` ranks passages with the plain word ranking (BM25) of the study of FRE-1986,
  stage 3. It is a small function of its own, with no new dependency. It reads letters of every
  language and folds accents, so that "Kueche" and "Küche", "cafe" and "café" are one word.
* :func:`select_passages` fills a character budget with the best passages, and returns them in
  time order.

Search by meaning has one place: the ``order`` that :func:`select_passages` takes. A reranker
would reorder the ranked passages before the budget is filled. It is not built (FRE-2001).
"""

from __future__ import annotations

import collections
import json
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

#: The size of one passage, in characters.
PASSAGE_CHARS = 1_100
#: The most that a result holds, in characters of passage text.
RESULT_CHARS = 11_000
#: The most passages of one turn, unless a passage is among the best ``HIGH_RANK`` of the query.
MAX_PER_TURN = 3
HIGH_RANK = 8
#: The most distinct words that go to the full-text index in one query.
MAX_QUERY_WORDS = 40

#: The tools whose result is text of a web page or of a vendor that read one. An answer of the
#: assistant in a turn that called one of them can quote that text.
WEB_TOOL_NAMES = frozenset({"web_search", "fetch_url", "perplexity_query", "get_library_docs"})

_OVERLAP_CHARS = 120
_BORDER = re.compile(r"(?<=[.!?])\s+|\n")
_WORD = re.compile(r"[^\W\d_]+|\d+(?:[.,]\d+)*")
_STOP = frozenset(
    (
        # English: the list of the study.
        "the a an of to in is are was were be how what which who when where do does did i you my "
        "me it its on at for with and or that this from by as many much will would after before "
        "have has not one give "
        # German and French: the question words and the articles that a question holds.
        "der die das den dem des ein eine einen einem einer und ist sind war waren wie was wer "
        "wann wo wurde nicht von zu mit auf für im am um "
        "le la les un une des du de et est sont était que qui quand où dans pour par sur "
        "au aux ce cette ces"
    ).split()
)


@dataclass(frozen=True)
class Piece:
    """One passage of one stored message, before the choice.

    Attributes:
        turn_id: The turn that holds the message.
        session_id: The session of the turn.
        timestamp: When the turn took place.
        role: Who said it: the user or the assistant.
        index: The place of the passage in its message, from 0.
        text: The passage.
        web_text_possible: True when the turn used a tool that reads web pages.
    """

    turn_id: str
    session_id: str
    timestamp: datetime
    role: Literal["user", "assistant"]
    index: int
    text: str
    web_text_possible: bool = False


def fold(text: str) -> str:
    """Lower-case a text and remove the accents, so that two spellings of a word are one.

    Args:
        text: Any text.

    Returns:
        The folded text. "Küche" and "kuche" give the same result, and so do "Straße" and "strasse".
    """
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def tokens(text: str) -> list[str]:
    """Split a text into the words that the ranking counts.

    Args:
        text: Any text.

    Returns:
        Folded words and numbers, without stop words. A word of more than four letters loses a
        plural or past ending.
    """
    out: list[str] = []
    for word in _WORD.findall(fold(text)):
        if word in _STOP:
            continue
        if len(word) > 4 and word.isalpha():
            word = re.sub(r"(ing|ed|es|s)$", "", word)
        out.append(word)
    return out


def _split_long(line: str, size: int) -> list[str]:
    """Cut a line that is longer than ``size`` at spaces, or at ``size`` when it has none."""
    parts: list[str] = []
    while len(line) > size:
        cut = line.rfind(" ", size // 2, size)
        cut = cut if cut > 0 else size
        parts.append(line[:cut])
        line = line[cut:].lstrip()
    return [*parts, line] if line else parts


def cut_passages(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """Cut a message into passages of about ``size`` characters.

    A cut falls at a paragraph or sentence border. A passage starts with the end of the one before
    it (at most 120 characters, from a word border), so that a value at a border is whole in one
    of the two. A line with no border and more than ``size`` characters is cut at a space.

    Args:
        text: The message.
        size: The size of a passage, in characters.

    Returns:
        The passages in order. An empty message gives an empty list.
    """
    out: list[str] = []
    cur = ""
    carry = min(_OVERLAP_CHARS, size // 4)
    for line in _BORDER.split(text):
        for part in _split_long(line.strip(), size):
            if cur and len(cur) + len(part) > size:
                out.append(cur.strip())
                tail = cur[-carry:]
                cur = tail.split(" ", 1)[1] if " " in tail else ""
            cur += " " + part
    if cur.strip():
        out.append(cur.strip())
    return out


def rank_passages(texts: Sequence[str], query: str) -> list[int]:
    """Rank passages for a query with BM25. The word statistics come from the passages given.

    Args:
        texts: The passages.
        query: The question.

    Returns:
        The indexes of the passages, best first. A passage with no query word comes last, in the
        order given.
    """
    docs = [collections.Counter(tokens(t)) for t in texts]
    n = len(docs)
    if n == 0:
        return []
    avg = sum(sum(d.values()) for d in docs) / n or 1.0
    df = collections.Counter(w for d in docs for w in d)
    words = set(tokens(query))
    scores: list[float] = []
    for d in docs:
        length = sum(d.values())
        scores.append(
            sum(
                math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                * d[w]
                * 2.2
                / (d[w] + 1.2 * (0.25 + 0.75 * length / avg))
                for w in words
                if w in d
            )
        )
    return sorted(range(n), key=lambda i: -scores[i])


def _json_chars(text: str) -> int:
    """Return the length of a text as the tool result carries it, without the quotes.

    The result is JSON with ASCII escapes, so an accented letter costs six characters. The budget
    counts that cost, so that a text in a language with many accents still fits the tool bound.
    """
    return len(json.dumps(text)) - 2


def select_passages(
    pieces: Sequence[Piece],
    query: str,
    *,
    limit_chars: int = RESULT_CHARS,
    order: Sequence[int] | None = None,
) -> list[Piece]:
    """Fill a character budget with the passages that fit the query best.

    The budget counts each passage as the tool result writes it (see :func:`_json_chars`).

    The best passage comes first until the budget is full. A turn gives at most ``MAX_PER_TURN``
    passages, unless a further passage is among the best ``HIGH_RANK``.

    Args:
        pieces: Every passage of the candidate turns.
        query: The question.
        limit_chars: The most characters of passage text.
        order: The indexes of ``pieces``, best first. ``None`` ranks them with
            :func:`rank_passages`. A reranker passes its own order here.

    Returns:
        The chosen passages in time order: by turn time, then turn, then the user before the
        assistant, then the place in the message.
    """
    ranked = list(order) if order is not None else rank_passages([p.text for p in pieces], query)
    chosen: list[Piece] = []
    per_turn: collections.Counter[str] = collections.Counter()
    used = 0
    for position, i in enumerate(ranked):
        piece = pieces[i]
        cost = _json_chars(piece.text)
        if used + cost > limit_chars:
            break
        if per_turn[piece.turn_id] >= MAX_PER_TURN and position >= HIGH_RANK:
            continue
        chosen.append(piece)
        per_turn[piece.turn_id] += 1
        used += cost
    return sorted(
        chosen,
        key=lambda p: (p.timestamp, p.turn_id, p.role != "user", p.index),
    )


def query_words(query: str) -> str:
    """Turn a question into the words for the full-text index.

    Lower case, so that a word such as AND or NOT is a word and not a Lucene operator. Distinct
    words only, in order, at most ``MAX_QUERY_WORDS``. Accents stay (the index folds them), and so
    does the punctuation inside a word, as in ``2,400``. The caller escapes the result.

    Args:
        query: The question of the user.

    Returns:
        The words, separated by spaces. Empty when the question holds no letter or digit.
    """
    if not re.search(r"\w", query):
        return ""
    return " ".join(list(dict.fromkeys(query.lower().split()))[:MAX_QUERY_WORDS])
