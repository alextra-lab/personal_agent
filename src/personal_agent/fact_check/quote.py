"""Find the quote of a statement in the stored answer text (FRE-2011).

The position is read on the text as it is stored, Markdown marks included, and counted in UTF-16 code
units, because the app slices a JavaScript string. A quote that is found exactly once gets a position.
No hit, or several hits, gives ``None``: the statement still shows in the list, without an inline mark.

Bold and italic marks, white space and the form of quotation marks and dashes do not count in the
comparison (the quote of the model often drops ``**``), but the span that comes back covers the stored
characters, marks included.
"""

from __future__ import annotations

import re

_SKIP = frozenset("*_`")
_FORM = str.maketrans(
    {
        "’": "'",
        "‘": "'",
        "“": '"',
        "”": '"',
        " ": " ",
        " ": " ",
        "–": "-",
        "—": "-",
        "‑": "-",
    }
)


_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_LINE_MARK = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|>[ \t]?|[-+*][ \t]+|\d+[.)][ \t]+)")


def _flat(text: str) -> tuple[str, list[int]]:
    """Return ``text`` without marks, and the position in ``text`` of each kept character."""
    out: list[str] = []
    pos: list[int] = []
    for i, ch in enumerate(text):
        if ch in _SKIP:
            continue
        ch = ch.translate(_FORM)
        if ch.isspace():
            if out and out[-1] == " ":
                continue
            ch = " "
        out.append(ch)
        pos.append(i)
    return "".join(out), pos


def spans(answer: str, quote: str) -> list[tuple[int, int]]:
    """Return every span of ``answer`` (code points, end excluded) where ``quote`` reads.

    Args:
        answer: The stored answer text.
        quote: The words that the model copied from the answer.

    Returns:
        The spans, in order. Empty when the quote is empty or not found.
    """
    flat_answer, pos = _flat(answer)
    flat_quote = _flat(quote)[0].strip()
    found: list[tuple[int, int]] = []
    i = flat_answer.find(flat_quote) if flat_quote else -1
    while i >= 0:
        found.append((pos[i], pos[i + len(flat_quote) - 1] + 1))
        i = flat_answer.find(flat_quote, i + 1)
    return found


def utf16_offset(text: str, index: int) -> int:
    """Return the number of UTF-16 code units in ``text[:index]``.

    Args:
        text: The text.
        index: A position in code points.

    Returns:
        The same position in UTF-16 code units.
    """
    return len(text[:index].encode("utf-16-le")) // 2


def locate(answer: str, quote: str) -> tuple[int, int] | None:
    """Return the UTF-16 position of the quote in the answer, or ``None``.

    Args:
        answer: The stored answer text.
        quote: The quote of the statement.

    Returns:
        ``(start, end)`` in UTF-16 code units, end excluded, when the quote is found exactly once.
        ``None`` for no hit or for several.
    """
    hits = spans(answer, quote)
    if len(hits) != 1:
        return None
    start, end = hits[0]
    return utf16_offset(answer, start), utf16_offset(answer, end)


def _readable(text: str) -> str:
    """Return ``text`` as a person reads it: a link keeps its words, a heading, quote or list mark goes."""
    return _LINE_MARK.sub("", _LINK.sub(r"\1", text))


def quote_in_answer(answer: str, quote: str) -> bool:
    """Tell whether the quote of a statement is in the answer (FRE-2032).

    The quote is first looked for as it stands (:func:`spans`). When that fails, link syntax and line marks
    are taken out of both texts and the quote is looked for again, so that a quote that runs across a
    Markdown link, a list item or a heading is not counted as changed. Several hits count as found.

    Args:
        answer: The stored answer text.
        quote: The quote of the statement.

    Returns:
        ``True`` when the words of the quote stand in the answer. ``False`` for an empty quote.
    """
    return bool(spans(answer, quote) or spans(_readable(answer), _readable(quote)))
