"""Old argument names of tools, mapped to the current ones (FRE-1969).

A tool definition shows the model one name for each parameter. A call can still carry an old
name: a stored history, a skill or a test written before a rename. This module holds the one
table of those names and the one function that applies it.

The function runs where a call enters, before the permission rules, the loop gate, the logs and
the schema check read the arguments. Each of them then sees one form. The old name is not in the
definition, so the prompt does not mention it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

#: ``tool name -> {old parameter name: current parameter name}``.
LEGACY_ARGUMENT_NAMES: Final[Mapping[str, Mapping[str, str]]] = {
    # FRE-1969: web_search, notes_search and find_linear_issues already say ``query``.
    "search_memory": {"query_text": "query"},
}


def canonical_arguments(tool_name: str, arguments: Any) -> Any:
    """Return the arguments of a call with each old parameter name replaced by the current one.

    When a call holds both names, the current name wins and the old one is dropped. The input is
    not changed. A value that is not an object (a model can send a JSON list) passes through, and
    the schema check refuses it as before.

    Args:
        tool_name: The tool the call names.
        arguments: The parsed arguments of the call.

    Returns:
        The same object when nothing is renamed, else a new dict.
    """
    renames = LEGACY_ARGUMENT_NAMES.get(tool_name)
    if not renames or not isinstance(arguments, dict):
        return arguments
    if not any(old in arguments for old in renames):
        return arguments
    mapped = {key: value for key, value in arguments.items() if key not in renames}
    for old, new in renames.items():
        if old in arguments and new not in arguments:
            mapped[new] = arguments[old]
    return mapped
