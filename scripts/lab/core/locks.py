"""File locks for the lab (FRE-2040): one writer for each run, one test at a time on the Mac."""

from __future__ import annotations

import fcntl
from pathlib import Path
from types import TracebackType
from typing import IO


class LockBusy(RuntimeError):
    """Another process holds the lock."""


class FileLock:
    """An exclusive, non-blocking ``flock`` on a file, held until ``release``.

    Args:
        path: The lock file. It is created when it is missing.
        what: A short name for the error message.
    """

    def __init__(self, path: Path, what: str) -> None:
        """Take the lock or raise.

        Raises:
            LockBusy: Another process holds the lock.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle: IO[str] | None = path.open("a")
        try:
            fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._handle.close()
            self._handle = None
            raise LockBusy(f"{what}: another process holds {path.name}") from exc

    def release(self) -> None:
        """Give the lock back. A second call does nothing."""
        if self._handle is not None:
            fcntl.flock(self._handle, fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None

    def __enter__(self) -> FileLock:
        """Return the held lock."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Release the lock."""
        self.release()
