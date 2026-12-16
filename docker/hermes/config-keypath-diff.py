"""List the key paths that differ between two Hermes `config.yaml` files (FRE-1861). Read-only, no network.

A text `diff` is useless here: Hermes writes a save through its own YAML writer, which drops the comments and some
defaults, so almost every line differs from the file in git. This script compares the parsed values and prints one
line for each path that differs:

    ~ path: old -> new      the value changed
    + path: new             only the second file has it
    - path: old             only the first file has it

A value under a key whose name holds `key`, `token`, `secret` or `password` prints as `<hidden>`. Lists are one value.
Usage (from `docker/hermes`, README "Compaction window", deploy step 1 and step 4):

    uv run python config-keypath-diff.py <first.yaml> <second.yaml>
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import yaml

_HIDDEN = ("key", "token", "secret", "password")


def flatten(node: object, prefix: str = "") -> dict[str, object]:
    """Flatten nested mappings to `a.b.c` paths. A list or a scalar is a leaf."""
    if isinstance(node, Mapping) and node:
        out: dict[str, object] = {}
        for key, value in node.items():
            out.update(flatten(value, f"{prefix}.{key}" if prefix else str(key)))
        return out
    return {prefix: node}


def _show(path: str, value: object) -> str:
    leaf = path.rsplit(".", 1)[-1].lower()
    return "<hidden>" if any(word in leaf for word in _HIDDEN) else repr(value)


def diff(first: Mapping[str, object], second: Mapping[str, object]) -> list[str]:
    """Return the sorted difference lines of two parsed config files."""
    a, b = flatten(first), flatten(second)
    lines = []
    for path in sorted(a.keys() | b.keys()):
        if path in a and path in b:
            if a[path] != b[path]:
                lines.append(f"~ {path}: {_show(path, a[path])} -> {_show(path, b[path])}")
        elif path in b:
            lines.append(f"+ {path}: {_show(path, b[path])}")
        else:
            lines.append(f"- {path}: {_show(path, a[path])}")
    return lines


def main(argv: list[str]) -> int:
    """Print the difference of the two files in `argv` and return the exit status."""
    if len(argv) != 2:
        print(__doc__)
        return 2
    docs = [yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {} for p in argv]
    lines = diff(docs[0], docs[1])
    print("\n".join(lines) if lines else "no difference")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
