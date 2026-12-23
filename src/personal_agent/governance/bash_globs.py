"""File patterns in the arguments of a bash command that only reads (FRE-1957).

ADR-0156 D8.2 refuses every glob: a subcommand can match an allow rule only when each word is a
literal. A real turn asked for ``grep -rn text /app/src/pkg/*.py``, which only reads. This module
decides which patterns may stay in a command that runs without a card. The decision is static: it
reads the pattern text and nothing else. It never expands the pattern against the file system.

Why static. The shell expands the pattern after the permission check, in a different process.
A check that expanded the pattern first (``glob.glob``) would see the directory at one moment and
the shell would see it at another, so a file or a link created in between would pass unseen. A
check that reads only the text cannot disagree with the shell about the text. What the shell can
produce from an accepted pattern is bounded by the pattern itself:

- the word starts with ``/`` or ``./``, so no expansion is an option (``-x``);
- the directory part holds no wildcard, no ``.`` or ``..`` segment and no hidden segment, and it
  lies under one of :data:`ALLOWED_ROOTS`, the code and configuration of the image;
- the last segment holds ``*`` and ends with one of :data:`ALLOWED_EXTENSIONS`. A shell glob never
  crosses ``/`` and never matches a leading dot, so every expansion is one name in that directory
  that ends with the extension: not ``.env``, not a key file, not ``/proc/…`` and not a file of
  another directory;
- no part of the pattern text below the root names a secret (:data:`SECRET_TOKENS`). This checks
  the text only: ``*.py`` can reach a source file with such a word in its name.

The residual risk is a file or a symbolic link inside an allowed directory that is not in the
repository (the image builds from the build context, so an untracked file can be there). A literal
path (``cat /app/src/link.py``) reaches both today, and no command that runs without a card
creates a link. The bash child also runs without the privilege to read the secret files of the
host (``tools/primitives/bash.py``). The same holds for a link that appears between the check and
the expansion: the verdict does not depend on the directory, so the race changes nothing.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from pathlib import Path

#: Commands whose every positional argument is a file that they read. A command with an output
#: file as an argument (``uniq IN OUT``, ``sort -o``) is not here, nor is one that runs a program.
GLOB_COMMANDS: frozenset[str] = frozenset({"grep", "cat", "ls", "head", "tail", "wc"})

#: The directories of the gateway image that a pattern may name: the code, the configuration and
#: the skills. The image builds them from the repository, which is public. The compose file mounts
#: no volume at or under them. The name rules below still apply to every file.
ALLOWED_ROOTS: tuple[str, ...] = ("/app/src", "/app/config", "/app/skills")

#: The fixed endings of the last segment. A key file, a certificate and a log are not here.
ALLOWED_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".md",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".txt",
    ".sh",
)

#: Names that a pattern may not hold below its root, in any case.
SECRET_TOKENS: tuple[str, ...] = (
    "secret",
    "credential",
    "passw",
    "token",
    "private",
    "key",
    "cert",
    "shadow",
    ".env",
    ".ssh",
    ".aws",
    ".gnupg",
    "netrc",
    "pgpass",
    "kube",
)

_PATTERN_CHARS = re.compile(r"[A-Za-z0-9_./*-]+")


def pattern_refusal(word: str, workdir: Path, roots: Sequence[str] = ALLOWED_ROOTS) -> str | None:
    """Return why an unquoted word with a ``*`` may not stay in a plain command, or ``None``.

    Args:
        word: The word as typed, after quote removal. It holds an unquoted ``*``.
        workdir: The directory where the bash tool starts, for a word that starts with ``./``.
        roots: The directories that a pattern may name. Tests pass their own.

    Returns:
        A short reason, or ``None`` when the pattern is accepted.
    """
    relative = word.startswith("./")
    if not (word.startswith("/") or relative):
        return "pattern does not start with / or ./"
    if _PATTERN_CHARS.fullmatch(word) is None:
        return "pattern holds a character other than letters, digits and _ . / * -"
    if "**" in word:
        return "pattern holds **"
    parts = word[2:].split("/") if relative else word[1:].split("/")
    if any(part == "" for part in parts):
        return "pattern holds an empty segment"
    if any(part in (".", "..") or part.startswith(".") for part in parts):
        return "pattern holds a dot or hidden segment"
    *directories, last = parts
    if any("*" in part for part in directories):
        return "pattern has a wildcard before its last segment"
    if "*" not in last:
        return "pattern has no wildcard"
    if not last.endswith(ALLOWED_EXTENSIONS):
        return "pattern does not end with a listed extension"
    base = posixpath.normpath(str(workdir)) if relative else "/"
    directory = posixpath.normpath(posixpath.join(base, *directories)) if directories else base
    root = next((r for r in roots if directory == r or directory.startswith(r + "/")), None)
    if root is None:
        return "pattern is outside the listed directories"
    below = f"{directory[len(root) :]}/{last}".lower()
    if any(token in below for token in SECRET_TOKENS):
        return "pattern names a secret"
    return None
