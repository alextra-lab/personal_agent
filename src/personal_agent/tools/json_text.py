"""Read a list or an object that a model sent as JSON text (FRE-2004).

A model sometimes sends an array or an object parameter as a string that holds JSON. A reading
model does this when it writes a long list: one wrong key breaks the whole text, and the schema
check then answers "is not of type 'array'" and names nothing. This module parses such a text. It
repairs exactly one fault, a key that lacks its opening quote (``places": [...]`` after ``{`` or
``,``). It guesses nothing else.

The scanner walks the text and tracks strings, so a text value that holds ``, name": `` is never
touched. A quote that it inserts is counted, so that a position in the repaired text maps back to
the text that the model sent.

Nothing here logs. The reason of a failure is the message of the JSON parser (it holds no text of
the value) and a position. The short ``near`` excerpt is for the model only.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Final

#: A key without its opening quote: a word, the closing quote, then the colon.
_BARE_KEY: Final = re.compile(r'([A-Za-z_][A-Za-z0-9_]*")\s*:')

#: How many characters of the text the model gets after the failing position.
_NEAR_CHARS: Final = 14


@dataclass(frozen=True)
class JsonTextError:
    """Why a text is not JSON, in the coordinates of the text that the model sent.

    Attributes:
        reason: The message of the JSON parser, such as ``Expecting ',' delimiter``. No value text.
        position: The character of the failure, counted from 1.
        near: A short excerpt of the text from the failure on, on one line. For the model only.
    """

    reason: str
    position: int
    near: str


def repair_missing_key_quotes(text: str) -> tuple[str, list[int]]:
    """Insert the opening quote of each key that lacks it.

    A key lacks its opening quote when, outside a string and directly after ``{`` or ``,``, a word
    is followed by a quote and a colon. Nothing else changes.

    Args:
        text: The JSON text as the model sent it.

    Returns:
        ``(repaired, inserted)``. ``inserted`` holds, for each added quote, its index in ``text``
        (the character before which it was put). It is empty when nothing was repaired.
    """
    out: list[str] = []
    inserted: list[int] = []
    in_string = False
    previous = ""
    i = 0
    size = len(text)
    while i < size:
        char = text[i]
        if in_string:
            out.append(char)
            if char == "\\" and i + 1 < size:
                out.append(text[i + 1])
                i += 2
                continue
            if char == '"':
                in_string = False
                previous = '"'
            i += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            i += 1
            continue
        if char.isspace():
            out.append(char)
            i += 1
            continue
        if previous in ("{", ",") and (char.isalpha() or char == "_"):
            match = _BARE_KEY.match(text, i)
            if match is not None:
                key = match.group(1)  # the word and its closing quote
                out.append('"')
                inserted.append(i)
                out.append(key)
                i += len(key)
                previous = '"'
                continue
        out.append(char)
        previous = char
        i += 1
    return "".join(out), inserted


def _original_index(repaired_index: int, inserted: list[int]) -> int:
    """Map an index of the repaired text to the index of the text that the model sent."""
    return repaired_index - sum(1 for k, at in enumerate(inserted) if at + k < repaired_index)


def _error(original: str, failure: json.JSONDecodeError, inserted: list[int]) -> JsonTextError:
    index = min(_original_index(failure.pos, inserted), len(original))
    near = " ".join(original[index : index + _NEAR_CHARS].split())
    return JsonTextError(reason=failure.msg, position=index + 1, near=near)


def parse_json_text(text: str, expected: type) -> tuple[Any, JsonTextError | None]:
    """Parse a text that should hold a list or an object, and repair a missing key quote.

    Args:
        text: The text that the model sent for an array or an object parameter.
        expected: ``list`` or ``dict``.

    Returns:
        ``(value, None)`` when the text holds that type, as it is or after the repair. When the text is
        valid JSON of another type, ``(text, None)``: the schema check then refuses it as before.
        When it is not JSON, ``(text, error)``, with the first failure that is left after the repair.
    """
    try:
        value = json.loads(text)
    except json.JSONDecodeError as first:
        repaired, inserted = repair_missing_key_quotes(text)
        if not inserted:
            return text, _error(text, first, [])
        try:
            value = json.loads(repaired)
        except json.JSONDecodeError as second:
            return text, _error(text, second, inserted)
    return (value, None) if isinstance(value, expected) else (text, None)
