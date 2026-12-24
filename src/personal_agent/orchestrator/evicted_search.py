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
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from personal_agent.request_gateway.budget import estimate_tokens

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
#: The most estimated tokens that the rendered pieces may hold. The reserve of the history limit
#: is ``SEARCH_RESERVE_TOKENS``; the rest is for the provenance paragraph and the tags. The
#: estimate counts a CSV or a table at about one character for a token, so the limit is in
#: tokens, not in characters: a character limit cannot keep such a block inside the reserve.
MAX_BLOCK_TOKENS = SEARCH_RESERVE_TOKENS - 600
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


def _segments(text: str, size: int) -> list[str]:
    """Split a text at sentence and line ends, and cut a segment that is longer than ``size``.

    A page of one long line, a CSV with no line end that the splitter knows, or a listing with
    no full stop would otherwise be one piece with no limit. A long segment is cut at the last
    space before ``size`` when there is one in its second half, else at ``size``.
    """
    out: list[str] = []
    for segment in _SENTENCE.split(text):
        while len(segment) > size:
            cut = segment.rfind(" ", size // 2, size)
            cut = cut if cut > 0 else size
            out.append(segment[:cut])
            segment = segment[cut:]
        out.append(segment)
    return out


def split_pieces(text: str, size: int = PIECE_CHARS) -> list[str]:
    """Cut a text into pieces of about ``size`` characters at sentence and line ends.

    Each piece starts with the last ``min(120, size // 4)`` characters of the one before, so a
    fact at a boundary is whole in one of them. A piece is never longer than ``size`` plus that
    overlap, also when the text has no sentence end or line end.

    Args:
        text: The result.
        size: The length of a piece, in characters.

    Returns:
        The pieces, in order. Empty for a text with no words.
    """
    out: list[str] = []
    current = ""
    for line in _segments(text, size):
        if current and len(current) + len(line) > size:
            out.append(current)
            current = current[-min(120, size // 4) :]
        current += " " + line
    if current.strip():
        out.append(current)
    return out


def scores(texts: Sequence[str], query: str) -> list[float]:
    """Score texts for a query with BM25 (``k1`` 1.2, ``b`` 0.75).

    Args:
        texts: The texts to score.
        query: The query.

    Returns:
        One score for each text. A text with no word of the query scores 0.
    """
    documents = [collections.Counter(tokens(text)) for text in texts]
    count = len(documents)
    if count == 0:
        return []
    lengths = [sum(d.values()) for d in documents]
    average = (sum(lengths) / count) or 1.0
    frequency = collections.Counter(word for d in documents for word in d)
    words = set(tokens(query))
    out: list[float] = []
    for document, length in zip(documents, lengths, strict=True):
        score = 0.0
        for word in words:
            if word not in document:
                continue
            idf = math.log(1 + (count - frequency[word] + 0.5) / (frequency[word] + 0.5))
            tf = document[word]
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / average))
        out.append(score)
    return out


def rank(texts: Sequence[str], query: str) -> list[int]:
    """Rank texts for a query with BM25.

    Args:
        texts: The texts to rank.
        query: The query.

    Returns:
        The indexes of ``texts``, best first. The sort is stable, so equal scores keep their order.
    """
    found = scores(texts, query)
    return sorted(range(len(found)), key=lambda i: -found[i])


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


_BODY = re.compile(r'<piece from="[^"]*">\n(.*?)\n</piece>', re.DOTALL)


def piece_body(text: str) -> str:
    """Return the text of a piece as the block shows it: a closing mark cannot occur inside."""
    return text.replace("</piece>", "<\\/piece>")


def seen_pieces(blocks: Collection[str]) -> frozenset[str]:
    """Read the pieces that earlier ``earlier_results`` blocks in view already hold.

    Args:
        blocks: The text of those tool results.

    Returns:
        The body of each piece in them, as :func:`piece_body` wrote it.
    """
    return frozenset(m.group(1) for block in blocks for m in _BODY.finditer(block))


def _pieces_of(results: Sequence[EvictedResult], seen: Collection[str] = ()) -> list[Piece]:
    """Cut the results into pieces, keeping the newest ``MAX_INDEXED_PIECES``.

    A piece that a block in view already holds (``seen``) is left out, so it is not shown twice.
    """
    pieces: list[Piece] = []
    for result in results:
        if len(result.content) < _MIN_RESULT_CHARS:
            continue
        pieces.extend(
            Piece(result.result_id, result.label, text.strip())
            for text in split_pieces(result.content)
            if text.strip() and piece_body(text.strip()) not in seen
        )
    return pieces[-MAX_INDEXED_PIECES:]


def find_pieces(
    question: str,
    results: Sequence[EvictedResult],
    top: int = TOP_PIECES,
    seen: Collection[str] = (),
) -> tuple[Piece, ...]:
    """Find the pieces of the removed results that fit the question best.

    Only a piece that shares a word with the question can come back: a question such as "Thanks."
    finds nothing. The pieces are taken best first while the block stays within
    ``MAX_BLOCK_TOKENS`` estimated tokens.

    Args:
        question: The user text of the new turn.
        results: The originals, oldest first.
        top: How many pieces to return at most.
        seen: The bodies of the pieces that a block in view already holds.

    Returns:
        At most ``top`` pieces, in the order of the originals. Empty when nothing fits.
    """
    pieces = _pieces_of(results, seen)
    if not pieces:
        return ()
    texts = [f"{piece.label}\n{piece.text}" for piece in pieces]
    found = scores(texts, question)
    order = [i for i in sorted(range(len(found)), key=lambda i: -found[i]) if found[i] > 0]
    score: dict[int, float] = {}
    for position, index in enumerate(order[:RANK_DEPTH]):
        score[index] = score.get(index, 0.0) + 1 / (20 + position)
    best: list[int] = []
    used = 0
    for index in sorted(score, key=lambda i: -score[i]):
        cost = estimate_tokens(render_pieces([pieces[index]])) + 2
        if used + cost > MAX_BLOCK_TOKENS:
            continue
        best.append(index)
        used += cost
        if len(best) == top:
            break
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
        blocks.append(
            f'<piece from="result {piece.result_id}, {label}">\n{piece_body(piece.text)}\n</piece>'
        )
    return "\n\n".join(blocks)
