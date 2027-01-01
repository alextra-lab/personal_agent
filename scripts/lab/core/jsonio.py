"""Read JSON out of a model reply (FRE-2040)."""

from __future__ import annotations

import json
import re

from pydantic import JsonValue

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> tuple[JsonValue | None, str]:
    """Find the first JSON value in a reply.

    A reply can hold a code fence or words before and after the JSON.

    Args:
        text: The reply.

    Returns:
        The value and an empty string, or ``None`` and the parse problem.
    """
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    problem = "no JSON found"
    decoder = json.JSONDecoder()
    for candidate in candidates:
        for start, char in enumerate(candidate):
            if char in "{[":
                try:
                    value, _ = decoder.raw_decode(candidate[start:])
                except json.JSONDecodeError as exc:
                    problem = exc.msg
                    continue
                return value, ""
    return None, problem
