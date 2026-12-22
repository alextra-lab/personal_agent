"""Private tool parameters: the log holds the type and the length, not the value (FRE-1941).

A tool definition marks a parameter ``private=True``. The execution layer then writes a mask
in place of its value in each log record of the call. The mask is text, so a log field that the
index maps as a keyword (``arguments.title``) still accepts it.

Masking happens at the log call only. The loop gate, the permission rules, the approval card and
the tool itself keep the real value. There is no pattern matching on values: the definition
says which parameter is private.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from typing import Any, Final

from personal_agent.tools.types import ToolDefinition

#: A private text shorter than this is not cut out of an error text. A text of one or two
#: characters would mangle the message and tells nothing. The argument fields mask it anyway. A
#: number is always cut out, but only as a whole number (``95`` in ``got 95.``, not in ``1950``).
_MIN_SCRUBBED_LENGTH: Final = 3


def private_names(tool_def: ToolDefinition) -> frozenset[str]:
    """Return the names of the private parameters of a tool.

    Args:
        tool_def: The tool definition.

    Returns:
        The parameter names marked ``private``.
    """
    return frozenset(p.name for p in tool_def.parameters if p.private)


def _length(value: Any) -> int:
    """Return the size of a value: its length, or the length of its JSON text."""
    if isinstance(value, (str, list, tuple, dict)):
        return len(value)
    return len(json.dumps(value, default=str))


def mask_value(value: Any) -> str:
    """Return the log text of a private value: its type and its length.

    Args:
        value: The value of a private parameter.

    Returns:
        Text such as ``[private:str:12]``. It is always text, whatever the type of the value.
    """
    return f"[private:{type(value).__name__}:{_length(value)}]"


def mask_arguments(arguments: Mapping[str, Any], names: Collection[str]) -> dict[str, Any]:
    """Return a copy of the arguments with each private value masked.

    Args:
        arguments: The arguments of the call.
        names: The private parameter names.

    Returns:
        A new dict. The input is not changed.
    """
    return {k: mask_value(v) if k in names else v for k, v in arguments.items()}


def _written_forms(value: Any) -> set[str]:
    """Return the texts in which a private value can reappear in an error message."""
    forms = {str(value), repr(value)}
    if isinstance(value, str):
        for ensure_ascii in (True, False):
            forms.add(json.dumps(value, ensure_ascii=ensure_ascii)[1:-1])
        return {form for form in forms if len(form) >= _MIN_SCRUBBED_LENGTH}
    forms.add(json.dumps(value, default=str))
    return {form for form in forms if form}


def scrub_text(text: str, arguments: Mapping[str, Any], names: Collection[str]) -> str:
    """Replace each private value in a text with its mask.

    An error text can repeat an argument (``invalid title ...``). This looks for the exact value
    of each private argument of the call, in the forms in which it is written. It does not look
    for anything that only resembles a private value.

    Args:
        text: An error text or a traceback bound for a log record.
        arguments: The arguments of the call.
        names: The private parameter names.

    Returns:
        The text with each private value replaced by its mask.
    """
    for name in names:
        if name not in arguments:
            continue
        value = arguments[name]
        mask = mask_value(value)
        for form in sorted(_written_forms(value), key=len, reverse=True):
            if isinstance(value, str):
                text = text.replace(form, mask)
            else:
                text = re.sub(rf"(?<![\w.]){re.escape(form)}(?!\w|\.\d)", mask, text)
    return text
