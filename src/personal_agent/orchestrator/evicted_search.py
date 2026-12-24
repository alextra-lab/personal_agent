"""A search over the tool results that the history limit removed (FRE-1990).

When the history is over its limit, the oldest results of earlier turns become stubs. The
originals stay in the stored exchanges of the session. With ``conversation_search_evicted_results``
on, the harness looks in those originals for the question of the new turn and hands the best
pieces to the model as an ``earlier_results`` tool result. No model runs in the search: it is a
BM25 ranking, and it takes well under a second for a few hundred pieces.

The method is the one that was measured offline (the probe files ``chunks_offline.py`` and
``find2.py`` of the helper study): pieces of 1,600 characters that overlap by 120, each with a
label (the tool, its first argument and the question of the turn that made the call), ranked for
the question, best 8 kept, shown in the order of the originals.

Everything here is a pure function of its input. Nothing reads or writes a store.
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

#: The length of a piece, in characters.
PIECE_CHARS = 1_600
#: How many pieces go to the model.
TOP_PIECES = 8
#: The search looks at this many ranks of each ranking. The scores fall with the rank.
RANK_DEPTH = 40
#: The most pieces that one search indexes: the newest ones. It bounds the time of a search on a
#: long conversation.
MAX_INDEXED_PIECES = 2_000
#: What the load leaves free in the history limit for the pieces of the new turn, in estimated
#: tokens: 8 pieces of 1,600 characters at about 2.3 characters for a token, rounded up.
SEARCH_RESERVE_TOKENS = 6_000
#: A result with less text than this has nothing to search (a failed call, a one-line answer).
_MIN_RESULT_CHARS = 40
_LABEL_CHARS = 160
_ASKED_CHARS = 200

_STOP = frozenset(
    "the a an of to in is are was were be how what which who when where do does did i you my me "
    "it its on at for with and or that this from by as many much will would after before have has "
    "not one give".split()
)
_WORD = re.compile(r"[a-z]+|\d+(?:[.,]\d+)*")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n")
_SUFFIX = re.compile(r"(ing|ed|es|s)$")


@dataclass(frozen=True)
class EvictedResult:
    """The original of one result that is no longer whole in the history.

    Attributes:
        result_id: The id that the stub of the result shows (``tr_`` and eight hex digits).
        label: The tool, its first argument and the question of the turn that made the call.
        content: The stored result.
    """

    result_id: str
    label: str
    content: str


@dataclass(frozen=True)
class Piece:
    """One piece of one result, with the label that the ranking reads.

    Attributes:
        result_id: The id of the result that holds the piece.
        label: The label of that result.
        text: The text of the piece.
    """

    result_id: str
    label: str
    text: str


def tokens(text: str) -> list[str]:
    """Split a text into search words: lower case, without stop words, with a light stem.

    Args:
        text: Any text.

    Returns:
        The words, in order. A word longer than four letters loses ``ing``, ``ed``, ``es`` or
        ``s`` at its end.
    """
    return [
        _SUFFIX.sub("", word) if len(word) > 4 and word.isalpha() else word
        for word in _WORD.findall(text.lower())
        if word not in _STOP
    ]


def split_pieces(text: str, size: int = PIECE_CHARS) -> list[str]:
    """Cut a text into pieces of about ``size`` characters at sentence and line ends.

    Each piece starts with the last ``min(120, size // 4)`` characters of the one before, so a
    fact at a boundary is whole in one of them.

    Args:
        text: The result.
        size: The length of a piece, in characters.

    Returns:
        The pieces, in order. Empty for a text with no words.
    """
    out: list[str] = []
    current = ""
    for line in _SENTENCE.split(text):
        if current and len(current) + len(line) > size:
            out.append(current)
            current = current[-min(120, size // 4) :]
        current += " " + line
    if current.strip():
        out.append(current)
    return out


def rank(texts: Sequence[str], query: str) -> list[int]:
    """Rank texts for a query with BM25 (``k1`` 1.2, ``b`` 0.75).

    Args:
        texts: The texts to rank.
        query: The query.

    Returns:
        The indexes of ``texts``, best first. The sort is stable, so equal scores keep their order.
    """
    documents = [collections.Counter(tokens(text)) for text in texts]
    count = len(documents)
    if count == 0:
        return []
    lengths = [sum(d.values()) for d in documents]
    average = (sum(lengths) / count) or 1.0
    frequency = collections.Counter(word for d in documents for word in d)
    words = set(tokens(query))
    scores: list[float] = []
    for document, length in zip(documents, lengths, strict=True):
        score = 0.0
        for word in words:
            if word not in document:
                continue
            idf = math.log(1 + (count - frequency[word] + 0.5) / (frequency[word] + 0.5))
            tf = document[word]
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / average))
        scores.append(score)
    return sorted(range(count), key=lambda i: -scores[i])


def label_for(tool: str, first_argument: str, asked: str) -> str:
    """Build the label of a result: the call and the question of its turn.

    Args:
        tool: The tool name.
        first_argument: The first argument of the call, as text.
        asked: The user text of the turn that made the call.

    Returns:
        ``<tool> "<argument>" | asked: <question>``, cut to the label sizes.
    """
    call = f'{tool} "{first_argument}"' if first_argument else tool
    return f"{call[:_LABEL_CHARS]} | asked: {' '.join(asked.split())[:_ASKED_CHARS]}"


def _pieces_of(results: Sequence[EvictedResult]) -> list[Piece]:
    """Cut the results into pieces, keeping the newest ``MAX_INDEXED_PIECES``."""
    pieces: list[Piece] = []
    for result in results:
        if len(result.content) < _MIN_RESULT_CHARS:
            continue
        pieces.extend(
            Piece(result.result_id, result.label, text.strip())
            for text in split_pieces(result.content)
            if text.strip()
        )
    return pieces[-MAX_INDEXED_PIECES:]


def find_pieces(
    question: str, results: Sequence[EvictedResult], top: int = TOP_PIECES
) -> tuple[Piece, ...]:
    """Find the pieces of the removed results that fit the question best.

    Args:
        question: The user text of the new turn.
        results: The originals, oldest first.
        top: How many pieces to return.

    Returns:
        At most ``top`` pieces, in the order of the originals. Empty when nothing is indexed.
    """
    pieces = _pieces_of(results)
    if not pieces:
        return ()
    texts = [f"{piece.label}\n{piece.text}" for piece in pieces]
    order = rank(texts, question)[:RANK_DEPTH]
    score: dict[int, float] = {}
    for position, index in enumerate(order):
        score[index] = score.get(index, 0.0) + 1 / (20 + position)
    best = sorted(score, key=lambda index: -score[index])[:top]
    return tuple(pieces[index] for index in sorted(best))


def render_pieces(pieces: Sequence[Piece]) -> str:
    """Write the pieces as the text of the ``earlier_results`` tool result.

    A piece is page text, so it is untrusted. The closing mark cannot occur inside a piece.

    Args:
        pieces: The pieces from :func:`find_pieces`.

    Returns:
        One ``<piece>`` element for each piece, or an empty string for no piece.
    """
    blocks = []
    for piece in pieces:
        label = piece.label.replace('"', "'").replace("<", "(").replace(">", ")")
        text = piece.text.replace("</piece>", "<\\/piece>")
        blocks.append(f'<piece from="result {piece.result_id}, {label}">\n{text}\n</piece>')
    return "\n\n".join(blocks)
