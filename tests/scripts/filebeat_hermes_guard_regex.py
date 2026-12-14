"""Build the secret patterns of the Filebeat guard that skip the safe values of the script (FRE-1854).

The script `hermes-redact.js` keeps a value that `isSafeValue` calls safe: a word such as `None` or
`true`, an environment lookup, a placeholder. The guard must not drop a line for such a value, or it
would drop more than the script failed to redact. The guard uses RE2 (the `regexp` condition), and RE2
has no look-ahead and no negation. So the pattern lists the values that are NOT safe, as a tree of
"the value leaves the safe text at this character".

The config holds the generated text. `tests/scripts/test_filebeat_hermes_filter.py` compares the
config with the output of this module and tests the patterns against `isSafeValue` itself. After a
change of a safe list in the script, run `uv run python -m tests.scripts.filebeat_hermes_guard_regex`
and paste the three patterns into `filebeat-hermes.yml`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from personal_agent.config.config_guard import repo_root

REDACT_SCRIPT = "config/filebeat/hermes-redact.js"

QUOTES = "'" + '"'
KEYWORDS = r"password|passwd|pwd|secret|api[_-]?key|apikey|token|access[_-]?key"


@dataclass
class _Node:
    children: dict[str, _Node] = field(default_factory=dict)
    word: bool = False  # a complete safe word ends here
    prefix: bool = False  # a safe prefix ends here: everything below is safe


def _js_block(source: str, name: str) -> str:
    match = re.search(rf"var {name} = [\[{{](.*?)[\]}}];", source, flags=re.DOTALL)
    assert match is not None, f"hermes-redact.js has no {name}"
    return match.group(1)


def safe_lists(script: str | None = None) -> tuple[list[str], list[str]]:
    """Read the safe words and the safe prefixes from the script.

    Args:
        script: Text of the script. None reads the file of the repository.

    Returns:
        The lowercase safe words and the lowercase safe prefixes (the example prefixes included).
    """
    source = script or (repo_root() / REDACT_SCRIPT).read_text(encoding="utf-8")
    words = [
        quoted or bare
        for quoted, bare in re.findall(
            r'(?:"([^"]+)"|([A-Za-z_]+)):\s*1', _js_block(source, "SAFE_WORDS")
        )
    ]
    prefixes = re.findall(r'"((?:[^"\\]|\\.)*)"', _js_block(source, "SAFE_PREFIXES"))
    prefixes += re.findall(r'"([^"]+)"', _js_block(source, "SAFE_EXAMPLE_PREFIXES"))
    return [w.lower() for w in words], [p.lower() for p in prefixes]


def _escape(char: str) -> str:
    return "\\" + char if char in "\\^$.|?*+()[]{}-" else char


def _trie(words: list[str], prefixes: list[str]) -> _Node:
    root = _Node()
    for text, is_prefix in [(w, False) for w in words] + [(p, True) for p in prefixes]:
        node = root
        for char in text:
            node = node.children.setdefault(char, _Node())
        if is_prefix:
            node.prefix = True
        else:
            node.word = True
    return root


def _unsafe(node: _Node, depth: int, stop: str, min_len: int, end: str) -> list[str]:
    """Alternatives that match the rest of a run that leaves the safe text below `node`."""
    if node.prefix:
        return []
    items: list[str] = []
    kids = "".join(_escape(c) for c in sorted(node.children))
    more = max(0, min_len - depth - 1)
    items.append(f"[^{stop}{kids}]" + (f"[^{stop}]{{{more}}}" if more else "") + f"[^{stop}]*{end}")
    for char in sorted(node.children):
        below = _unsafe(node.children[char], depth + 1, stop, min_len, end)
        if below:
            items.append(_escape(char) + "(?:" + "|".join(below) + ")")
    if depth >= min_len and not node.word:
        items.append(end)  # the run ends here, and it is not a safe word
    return items


def unsafe_value(stop: str, min_len: int, end: str, script: str | None = None) -> str:
    """Return the RE2 text of a value that `isSafeValue` does not call safe.

    Args:
        stop: The body of the character class of the value terminators (white space and quotes).
        min_len: The shortest value that the detector reads.
        end: The text that closes the match after the run of value characters.
        script: Text of the script (None: the file of the repository).

    Returns:
        A pattern that starts at the first character of the value.
    """
    words, prefixes = safe_lists(script)
    alternatives = _unsafe(_trie(words, prefixes), 0, stop, min_len, end)
    return "(?:" + "|".join(alternatives) + ")"


def assignment_pattern(script: str | None = None) -> str:
    """The guard pattern of `key=value` and `key: value` (the credential_assignment detector)."""
    stop = "\\s" + QUOTES + ",;)}\\]"
    value = unsafe_value(stop, 4, f"(?:[{stop}]|$)", script)
    return f"(?i)({KEYWORDS})\\s*[:=]\\s*[{QUOTES}]?{value}"


def flag_pattern(script: str | None = None) -> str:
    """The guard pattern of `--password value` (the credential_flag detector)."""
    stop = "\\s" + QUOTES
    value = unsafe_value(stop, 4, f"(?:[{stop}]|$)", script)
    return (
        "(?i)--[a-z-]{0,40}(password|passwd|secret|api-?key|token|access-?key)"
        f"[=\\s]+[{QUOTES}]?{value}"
    )


def pair_pattern(script: str | None = None) -> str:
    """The guard pattern of a quoted pair (the credential_pair detector), a value of 8 or more.

    The `token` keyword has its own pattern: the script reads a `token` value only with 16 or more
    characters and a digit (`pairValueIsSecret`).
    """
    stop = QUOTES + "\\\\"
    value = unsafe_value(stop, 8, f"[{QUOTES}]", script)
    return (
        "(?i)(password|passwd|pwd|secret_?key|secret|api[_-]?key|apikey|access[_-]?key)"
        f"([{QUOTES}]\\]?)?\\s*[:=]\\s*\\\\?[{QUOTES}]{value}"
    )


def _sixteen_with_digit(stop: str, tail: str) -> str:
    """RE2 text of a run of 16 or more characters that holds a digit and does not start with `<${`."""
    first = f"[^{stop}{{$<]"  # `{$`: the pair `${` would be a Filebeat variable
    rest = f"[^{stop}]"
    alternatives = [
        f"{first}{rest}{{{max(i - 1, 0)}}}[0-9]{rest}{{{15 - i}}}" for i in range(1, 16)
    ]
    alternatives.insert(0, f"[0-9]{rest}{{15}}")
    alternatives.append(f"{first}{rest}{{15}}{rest}*[0-9]")
    return "(?:" + "|".join(f"{alternative}{tail}" for alternative in alternatives) + ")"


def token_pair_pattern() -> str:
    """The guard pattern of a quoted `token` pair: 16 or more characters and a digit (as the script)."""
    stop = QUOTES + "\\\\"
    value = _sixteen_with_digit(stop, f"[^{stop}]*[{QUOTES}]")
    return f"(?i)(token)([{QUOTES}]\\]?)?\\s*[:=]\\s*\\\\?[{QUOTES}]{value}"


def bearer_pattern() -> str:
    """The guard pattern of `Bearer <value>`: 16 or more characters and a digit (as the script).

    The value must not start with `<`, `$` or `{` (safe prefixes of the script).
    """
    stop = "\\s" + QUOTES + ",;)}\\[\\]"
    return "(?i)\\bbearer\\s+" + _sixteen_with_digit(stop, "")


def main() -> None:
    """Print the four patterns, for the config."""
    for name, text in (
        ("assignment", assignment_pattern()),
        ("flag", flag_pattern()),
        ("pair", pair_pattern()),
        ("token pair", token_pair_pattern()),
        ("bearer", bearer_pattern()),
    ):
        print(f"{name}: {text}\n")


if __name__ == "__main__":
    main()


__all__ = [
    "assignment_pattern",
    "bearer_pattern",
    "flag_pattern",
    "main",
    "pair_pattern",
    "token_pair_pattern",
    "safe_lists",
    "unsafe_value",
]
