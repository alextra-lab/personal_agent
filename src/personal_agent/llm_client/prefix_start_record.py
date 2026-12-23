"""The last prompt start that the local model server is known to hold (FRE-1955).

The prefix warm-up at gateway start (``orchestrator.prefix_warmup``) must tell a start that
changed from a start that did not. This record keeps, for each deployment and catalog mode, the
``wire_start_hash`` that was last confirmed: a start-up warm-up that completed, or an owner's real
call that sent the very start that the gateway computed at its start.

Where it lives. One small JSON file under ``telemetry/``. The production gateway mounts a named
volume over ``/app/telemetry`` (FRE-910), so the file survives a rebuild of the container. A table
would need a migration and a repository for one line of state per level. Redis would need the
event bus to be up, and the bus is optional. The path resolves from the package root, as the other
state files of ``telemetry/`` do.

The record is confirm-only. A hash is written only when it is the one that the start-up check
computed for the owner's own form of the prompt. A probe turn, a turn that revealed a tool and the
turn of another user send other starts, so they never reach the file. Else the next restart, with
no change of the prompt, would see a changed start, send a warm-up that matches the owner's live
slot, and cut the history from it.
"""

from __future__ import annotations

import json
import os
import pathlib

from personal_agent.telemetry import get_logger

log = get_logger(__name__)

_FILE_NAME = "prefix_start_record.json"


def prefix_start_record_path() -> pathlib.Path:
    """Return the path of the record file. It does not create the file or its folder.

    Returns:
        ``telemetry/prefix_start_record.json`` under the project root.
    """
    root = pathlib.Path(__file__).resolve().parent.parent.parent.parent
    return root / "telemetry" / _FILE_NAME


def _entry(deployment_key: str, mode: str | None) -> str:
    return f"{deployment_key}|{mode or ''}"


class PrefixStartRecord:
    """Durable map from (deployment, mode) to the last confirmed ``wire_start_hash``."""

    def __init__(self, path: pathlib.Path | None = None) -> None:
        """Open the record lazily.

        Args:
            path: The file. ``None`` uses :func:`prefix_start_record_path` at each use, so a
                test can patch the function.
        """
        self._path = path
        self._cache: dict[str, str] | None = None

    def _file(self) -> pathlib.Path:
        return self._path if self._path is not None else prefix_start_record_path()

    def _load(self) -> dict[str, str]:
        if self._cache is None:
            data: dict[str, str] = {}
            try:
                raw = json.loads(self._file().read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = {str(k): str(v) for k, v in raw.items()}
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                # An unreadable file counts as no record: the start-up check then seeds it.
                log.warning("prefix_start_record_unreadable", error_type=type(exc).__name__)
            self._cache = data
        return self._cache

    def get(self, deployment_key: str, mode: str | None) -> str | None:
        """Return the last confirmed hash, or ``None`` when there is none.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.

        Returns:
            The hash, or ``None``.
        """
        return self._load().get(_entry(deployment_key, mode))

    def put(self, deployment_key: str, mode: str | None, start_hash: str) -> bool:
        """Confirm a hash. Writes the file only when the value changes.

        Synchronous: it reads and writes one small file. Callers on the event loop run it with
        ``asyncio.to_thread``. A failed write is logged and not raised: the record is a hint.

        Args:
            deployment_key: The deployment.
            mode: The catalog mode.
            start_hash: The ``wire_start_hash`` to record.

        Returns:
            True when the file was written, False when the value was already there or the write
            failed.
        """
        data = self._load()
        entry = _entry(deployment_key, mode)
        if data.get(entry) == start_hash:
            return False
        updated = {**data, entry: start_hash}
        path = self._file()
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(updated, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("prefix_start_record_write_failed", error_type=type(exc).__name__)
            return False
        self._cache = updated
        return True


_record: PrefixStartRecord | None = None


def get_prefix_start_record() -> PrefixStartRecord:
    """Return the process-wide record.

    Returns:
        The one :class:`PrefixStartRecord` of this process.
    """
    global _record
    if _record is None:
        _record = PrefixStartRecord()
    return _record


def reset_prefix_start_record() -> None:
    """Drop the process-wide record. For tests."""
    global _record
    _record = None
