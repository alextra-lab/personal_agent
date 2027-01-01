"""The file folder of one model (FRE-2040).

A model may write and read files only inside its own folder, ``<run>/models/<name>/``. The
event log, the tasks, the keys, the notes, the control files and the folder of the other model
stand beside it, outside. A path is refused when it is absolute, holds a NUL byte, leaves the
folder after ``..`` is resolved, or passes through a link.
"""

from __future__ import annotations

import os
from pathlib import Path

MAX_FILE_CHARS = 200_000
MAX_FILES = 200


class FileRefused(ValueError):
    """A file operation is outside the rules. The message says which rule, in neutral words."""


class FileBox:
    """One model's folder.

    Args:
        root: The folder. It is created when it is missing.
    """

    def __init__(self, root: Path) -> None:
        """Create the folder."""
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()

    def resolve(self, relative: str) -> Path:
        """Return the absolute path for a relative path, or refuse it.

        Args:
            relative: The path that the model gave.

        Returns:
            A path inside the folder, with no link on the way.

        Raises:
            FileRefused: The path breaks a rule.
        """
        if not relative or "\x00" in relative:
            raise FileRefused("the path is empty or holds a NUL byte")
        if Path(relative).is_absolute() or relative.startswith(("~", "\\")):
            raise FileRefused("the path is not relative to your folder")
        try:
            target = (self.root / relative).resolve()
            if not target.is_relative_to(self.root):
                raise FileRefused("the path leaves your folder")
            walk = self.root
            for part in target.relative_to(self.root).parts:
                walk = walk / part
                if walk.is_symlink():
                    raise FileRefused("the path passes through a link")
        except (OSError, ValueError, UnicodeError) as exc:
            if isinstance(exc, FileRefused):
                raise
            raise FileRefused("the path cannot be used") from exc
        return target

    def write(self, relative: str, text: str) -> int:
        """Write a text file and return its size in characters.

        Raises:
            FileRefused: The path breaks a rule, the text is too long or cannot be written, or
                the folder is full.
        """
        target = self.resolve(relative)
        if len(text) > MAX_FILE_CHARS:
            raise FileRefused(f"the file is longer than {MAX_FILE_CHARS} characters")
        try:
            data = text.encode("utf-8")
            if not target.exists() and _count_files(self.root) >= MAX_FILES:
                raise FileRefused(f"your folder holds {MAX_FILES} files already")
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except FileRefused:
            raise
        except UnicodeError as exc:
            raise FileRefused("the text cannot be written as UTF-8") from exc
        except OSError as exc:
            raise FileRefused("the file cannot be written at this path") from exc
        return len(text)

    def read(self, relative: str) -> str:
        """Read a text file.

        Raises:
            FileRefused: The path breaks a rule, the file does not exist or it cannot be read.
        """
        target = self.resolve(relative)
        try:
            if not target.is_file():
                raise FileRefused("no such file in your folder")
            return target.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_CHARS]
        except FileRefused:
            raise
        except (OSError, ValueError) as exc:
            raise FileRefused("the file cannot be read") from exc


def _count_files(root: Path) -> int:
    return sum(1 for path in root.rglob("*") if path.is_file())
