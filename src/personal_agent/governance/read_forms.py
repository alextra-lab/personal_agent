"""The two prefix forms of a program-running word that may run without a card (FRE-1957).

ADR-0156 D8.2 refuses an allow rule ``bash(<word> *)`` when ``<word>`` can run another program.
Two such words have one form that only reads, and each form is checked here, word by word:

- ``command -v NAME...`` looks up names. It runs nothing. A name is a plain command name: no
  path, no option, no expansion.
- ``sed -n <line>p FILE...`` or ``sed -n <first>,<last>p FILE...`` prints a range of lines. sed
  also writes files and runs programs (``w``, ``e``, ``r``, ``-i``, ``-s``, ``-f``, ``-e``, ``--``).
  The script is one word of digits, a comma and ``p``. GNU getopt permutes the arguments, so
  ``sed -n 12p f -i`` edits ``f`` in place (measured with sed 4.9): no file word may start with
  ``-``.

Both are loaded as prefix rules only when their words are exactly ``command -v`` and ``sed -n``
(:data:`CHECKED_PREFIX_FORMS`). A rule with other words, or with any other prefix, stays refused.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

_LINE_RANGE = re.compile(r"[1-9][0-9]{0,8}(?:,[1-9][0-9]{0,8})?p")
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def sed_print_form(args: Sequence[str]) -> bool:
    """Report whether the words after ``sed -n`` are a pure line-range print and files.

    Args:
        args: The words after ``sed -n``.

    Returns:
        ``True`` for a script such as ``57,66p`` or ``12p`` followed by file words that do not
        start with ``-``. No file word is allowed to be empty.
    """
    if not args or _LINE_RANGE.fullmatch(args[0]) is None:
        return False
    return all(word and not word.startswith("-") for word in args[1:])


def command_lookup_form(args: Sequence[str]) -> bool:
    """Report whether the words after ``command -v`` are plain command names.

    Args:
        args: The words after ``command -v``.

    Returns:
        ``True`` when there is at least one name and each is a plain name.
    """
    return bool(args) and all(_COMMAND_NAME.fullmatch(word) is not None for word in args)


#: The prefix words of each checked form, and the check of the words that follow.
CHECKED_PREFIX_FORMS: dict[tuple[str, ...], Callable[[Sequence[str]], bool]] = {
    ("command", "-v"): command_lookup_form,
    ("sed", "-n"): sed_print_form,
}
