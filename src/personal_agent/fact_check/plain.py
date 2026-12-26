"""Plain short text for the ``found`` value and the correction of an item (FRE-2011).

The ``found`` text of an item comes from a web page, so it is untrusted. The app shows it and pre-fills it as the
correction, and a tap sends it back as the person's correction, which the memory then keeps. So the text is
cleaned on the way out and on the way in: no control characters, no Markdown, no links, at most 200 characters.
"""

from __future__ import annotations

import re
import unicodedata

#: The longest ``found`` text or correction, in characters.
MAX_PLAIN_CHARS = 200

_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"(?:https?|ftp)://\S+|www\.\S+", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
_LINE_MARK = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s?|[-+*]\s+|\d+[.)]\s+)")
_EMPHASIS = re.compile(r"\*+|`+|~~+|(?<!\w)_+|_+(?!\w)")
_BRACKETS = re.compile(r"[\[\]]")
_SPACE = re.compile(r"\s+")


def clean_plain(value: str | None, limit: int = MAX_PLAIN_CHARS) -> str:
    """Return a value as short plain text: no control characters, no Markdown, no links.

    Links in ``[text](url)`` form keep their text. A bare URL is dropped. HTML tags are dropped. Emphasis marks,
    heading, quote and list marks and back-ticks are dropped. Lone surrogates are dropped. White space becomes
    one space. A longer text is cut at a word end and gets an ellipsis, so the result has at most ``limit``
    characters.

    Args:
        value: The text, or ``None``.
        limit: The longest result, in characters.

    Returns:
        The clean text. It is empty when nothing is left.
    """
    if not value:
        return ""
    text = value.encode("utf-8", "ignore").decode("utf-8", "ignore")
    text = "".join(
        " " if ch in "\t\r\x0b\x0c" else ch
        for ch in text
        if ch in "\t\n\r\x0b\x0c" or unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Co", "Cn"}
    )
    text = _IMAGE.sub(r"\1", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    text = _TAG.sub("", text)
    text = _LINE_MARK.sub("", text)
    text = _EMPHASIS.sub("", text)
    text = _BRACKETS.sub("", text).replace("\\", "")
    text = _SPACE.sub(" ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut[limit // 2 :]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,;:.") + "…"
