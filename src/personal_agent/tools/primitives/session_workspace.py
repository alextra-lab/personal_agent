"""One workspace folder per chat session, shared by ``read``, ``write``, ``edit`` and ``run_python``.

FRE-1862. The model sees the folder as ``/workspace``. In the gateway it is
``<session_workspace_root>/<session-uuid>`` (``/app/agent_workspace/sessions/<uuid>`` on a deployed
gateway), on the workspace volume that also holds the ``run_python`` scratch folders. ``run_python``
mounts the same folder as ``/workspace`` in its container, so a file that ``write`` made is there
for the script, and a file that the script made is there for ``read``.

Isolation
---------
* The folder name comes from the trusted session id, parsed as a UUID and written back in its
  canonical form. Only hex digits and dashes can reach a path. An id that does not parse gives no
  workspace.
* A path that resolves (after links) into the sessions root must lie inside the caller's own
  folder, or the tool refuses it. This covers ``..``, a link to another session and another
  session's real path. A ``/workspace`` path that resolves outside the own folder is refused too.
* The sessions root and each session folder are mode 0700. The root is root's. A session folder
  is the sandbox user's. The ``bash`` child (``nobody``) cannot list or enter either.

Size and retention
------------------
``session_workspace_max_mb`` limits a folder. ``write`` and ``edit`` refuse a change that grows it
past the limit. ``session_workspace_retention_days`` limits its age: each use renews the folder,
and :func:`run_session_workspace_reaper` removes the folders that nobody used for longer.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import time
import uuid
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

import structlog

from personal_agent.config import settings
from personal_agent.tools.primitives._child_workspace import path_for_root_open
from personal_agent.tools.primitives._governance import (
    PathRefusalError,
    make_directory_no_symlinks,
    open_no_symlinks,
)
from personal_agent.tools.primitives.sandbox import _SANDBOX_GID, _SANDBOX_UID

log = structlog.get_logger(__name__)

#: What the model calls the session folder, in every tool and inside the sandbox container.
VIRTUAL_ROOT = "/workspace"

_FOLDER_MODE = 0o700
_REAPER_INTERVAL_SECONDS = 3600.0


class WorkspaceFullError(Exception):
    """A change would grow the session workspace past ``session_workspace_max_mb``."""


# ---------------------------------------------------------------------------
# The folder of one session
# ---------------------------------------------------------------------------


def session_key(session_id: str | None) -> str | None:
    """Return the canonical form of a session id, or ``None`` when it is no UUID.

    Every spelling of one UUID (case, braces, no dashes) gives one key. The key holds hex digits
    and dashes only, so it can never carry a path separator or ``..``.

    Args:
        session_id: The session id of the trace context.

    Returns:
        The canonical lower-case UUID string, or ``None``.
    """
    if not session_id:
        return None
    try:
        return str(uuid.UUID(session_id))
    except ValueError:
        return None


def sessions_root() -> Path:
    """Return the configured root of all session workspaces."""
    return Path(settings.session_workspace_root)


def session_folder(session_id: str | None) -> Path | None:
    """Return the folder of a session, as the gateway sees it, without creating it.

    Args:
        session_id: The session id of the trace context.

    Returns:
        The folder, or ``None`` when the session id is no UUID.
    """
    key = session_key(session_id)
    return None if key is None else sessions_root() / key


def limit_bytes() -> int:
    """Return the size limit of one session workspace, in bytes."""
    return int(settings.session_workspace_max_mb) * 1024 * 1024


def _is_within(path: Path, folder: Path) -> bool:
    """Tell whether *path* is *folder* or lies below it, by the configured or the real form."""
    return any(path == base or path.is_relative_to(base) for base in {folder, folder.resolve()})


def _prepare_directory(path: Path, *, owner: tuple[int, int] | None) -> None:
    """Set the owner, the mode and the use time of one directory, through a no-link descriptor.

    Args:
        path: The directory, in the form that the no-link open needs.
        owner: The ids to give it. ``None`` leaves the owner alone. A process that is not root
            cannot give a file away, so it skips the owner and the mode.

    Raises:
        OSError: The directory cannot open or change.
    """
    fd = open_no_symlinks(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
    try:
        if os.geteuid() == 0:
            if owner is not None:
                os.fchown(fd, *owner)
            os.fchmod(fd, _FOLDER_MODE)
        with suppress(OSError):
            os.utime(fd)  # the use renews the retention period
    finally:
        os.close(fd)


def ensure_session_folder(session_id: str | None) -> Path | None:
    """Create the folder of a session, and make it the sandbox user's and private.

    It runs on every use, so a folder that exists is renewed and repaired. The sessions root is
    root's and private, so the ``bash`` child cannot list the other sessions.

    Args:
        session_id: The session id of the trace context.

    Returns:
        The folder, or ``None`` when the session id is no UUID.

    Raises:
        OSError: The folder cannot be created or given, or a part of its path is a link.
    """
    folder = session_folder(session_id)
    if folder is None:
        return None
    root = path_for_root_open(sessions_root())
    make_directory_no_symlinks(root)
    _prepare_directory(root, owner=(0, 0))
    own = path_for_root_open(folder)
    make_directory_no_symlinks(own)
    _prepare_directory(own, owner=(_SANDBOX_UID, _SANDBOX_GID))
    return folder


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _refuse(message: str, code: str = "forbidden_path") -> PathRefusalError:
    return PathRefusalError(
        code,  # type: ignore[arg-type]  # one of the PathCode values
        message,
        retryable=False,
        next_action=(
            "Use a path inside /workspace, which is the workspace of this session, "
            "or another allowed path."
        ),
    )


def resolve_path(raw_path: str, session_id: str | None) -> Path:
    """Resolve a path from the model, and keep a session out of the folders of the others.

    A path that starts with ``/workspace`` names the session folder. The real path of the own
    folder works too. The caller still applies the path rules to the result.

    Args:
        raw_path: The path argument of the tool, after ``_expand_path``.
        session_id: The session id of the trace context.

    Returns:
        The resolved absolute path.

    Raises:
        PathRefusalError: ``/workspace`` is used without a session workspace, the path leaves the
            own folder, or it lies in the folder of another session.
    """
    expanded = Path(raw_path).expanduser()
    text = str(expanded)
    if text == VIRTUAL_ROOT or text.startswith(VIRTUAL_ROOT + "/"):
        try:
            folder = ensure_session_folder(session_id)
        except OSError as exc:
            log.error(
                "session_workspace_prepare_failed", session_id=session_id, error=type(exc).__name__
            )
            raise _refuse(
                "The session workspace could not be prepared.", "path_not_allowed"
            ) from exc
        if folder is None:
            raise _refuse(
                "/workspace exists only in a chat session. This call has no session.",
                "path_not_allowed",
            )
        resolved = (folder / text[len(VIRTUAL_ROOT) :].lstrip("/")).resolve()
        if not _is_within(resolved, folder):
            raise _refuse(f"The path {text!r} leaves /workspace.")
        return resolved

    resolved = expanded.resolve()
    own = session_folder(session_id)
    if own is not None and _is_within(resolved, own):
        with suppress(OSError):
            ensure_session_folder(session_id)  # an own real path: the same owner and mode
        return resolved
    if _is_within(resolved, sessions_root()):
        raise _refuse(f"The path {str(resolved)!r} is in the workspace of another session.")
    return resolved


def to_virtual(resolved: Path, session_id: str | None) -> str:
    """Return the path as the model names it: ``/workspace/...`` inside its own folder.

    Args:
        resolved: A resolved absolute path.
        session_id: The session id of the trace context.

    Returns:
        The ``/workspace`` form inside the own folder, else the path unchanged.
    """
    own = session_folder(session_id)
    if own is None:
        return str(resolved)
    for base in (own, own.resolve()):
        if resolved == base or resolved.is_relative_to(base):
            return str(Path(VIRTUAL_ROOT) / resolved.relative_to(base))
    return str(resolved)


def in_session_workspace(resolved: Path, session_id: str | None) -> bool:
    """Tell whether a resolved path lies inside the own session folder."""
    own = session_folder(session_id)
    return own is not None and _is_within(resolved, own)


# ---------------------------------------------------------------------------
# Owner of what a root tool creates
# ---------------------------------------------------------------------------


def give_to_sandbox_user(
    created: Sequence[Path], *, session_id: str | None, trace_id: str | None = None
) -> None:
    """Give what a root tool just created inside the session folder to the sandbox user.

    The sandbox user runs the code. A file given to ``nobody`` here, as ``give_to_child`` would
    do, stops the sandbox from adding files next to it. A failure does not undo the tool's work,
    so it only logs. A process that is not root gives nothing.

    Args:
        created: The path parts that the tool created, from ``missing_parts``.
        session_id: The session id of the trace context.
        trace_id: The request's trace id.
    """
    own = session_folder(session_id)
    if own is None or os.geteuid() != 0:
        return
    for path in created:
        if path in (own, own.resolve()):
            continue
        try:
            fd = open_no_symlinks(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                status = os.fstat(fd)
                if not (stat.S_ISREG(status.st_mode) and status.st_nlink > 1):
                    os.fchown(fd, _SANDBOX_UID, _SANDBOX_GID)
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning(
                "session_workspace_give_failed",
                path=str(path),
                error=type(exc).__name__,
                trace_id=trace_id,
            )


# ---------------------------------------------------------------------------
# Size
# ---------------------------------------------------------------------------


def usage_bytes(folder: Path, *, stop_above: int | None = None) -> int:
    """Add up the sizes of the regular files below a folder, and follow no link.

    Args:
        folder: The session folder.
        stop_above: Stop when the sum passes this many bytes. The caller needs only to know that
            the limit is passed, and a large tree then costs no full walk.

    Returns:
        The sum in bytes. It is at least ``stop_above`` when it stopped early.
    """
    total = 0
    pending = [path_for_root_open(folder)]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                status = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(status.st_mode):
                pending.append(Path(entry.path))
            elif stat.S_ISREG(status.st_mode):
                total += status.st_size
                if stop_above is not None and total > stop_above:
                    return total
    return total


def check_room(resolved: Path, session_id: str | None, *, new_bytes: int, replaces: bool) -> None:
    """Refuse a change that would grow the session workspace past its limit.

    A path outside the session folder is not counted. A change that does not grow the folder
    passes, so the model can always shrink a full workspace.

    Args:
        resolved: The resolved path that the tool will write.
        session_id: The session id of the trace context.
        new_bytes: The size of the data that the tool writes.
        replaces: Whether the write replaces the file (the old size then leaves the sum), or adds
            to it (append).

    Raises:
        WorkspaceFullError: The folder would pass the limit.
    """
    own = session_folder(session_id)
    if own is None or not _is_within(resolved, own):
        return
    old_bytes = 0
    if replaces:
        with suppress(OSError):
            status = os.lstat(resolved)
            if stat.S_ISREG(status.st_mode):
                old_bytes = status.st_size
    growth = new_bytes - old_bytes
    if growth <= 0:
        return
    limit = limit_bytes()
    used = usage_bytes(own, stop_above=limit)
    if used + growth > limit:
        raise WorkspaceFullError(
            f"The session workspace holds {used} bytes of its {limit} byte limit, "
            f"and this change adds {growth} bytes."
        )


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def sweep_expired(*, now: float | None = None) -> int:
    """Remove the session folders that nobody used for longer than the retention period.

    A link is never followed: an entry that is no plain directory with a UUID name stays. Each
    use of a folder renews its modification time (:func:`ensure_session_folder`).

    Args:
        now: The time to measure from, in epoch seconds. Defaults to the current time.

    Returns:
        The number of folders removed.
    """
    current = time.time() if now is None else now
    cutoff = current - int(settings.session_workspace_retention_days) * 86400
    root = path_for_root_open(sessions_root())
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        try:
            status = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(status.st_mode) or session_key(entry.name) != entry.name:
                continue
            if status.st_mtime >= cutoff:
                continue
            shutil.rmtree(entry.path)
            removed += 1
            log.info("session_workspace_expired", session_id=entry.name)
        except OSError as exc:
            log.warning(
                "session_workspace_expire_failed", session_id=entry.name, error=type(exc).__name__
            )
    return removed


async def run_session_workspace_reaper(
    *, interval_seconds: float = _REAPER_INTERVAL_SECONDS
) -> None:
    """Sweep the expired session folders on a fixed cadence until cancelled.

    Args:
        interval_seconds: Seconds between sweeps.

    Cancellation:
        Cancel the task at shutdown. The function exits cleanly on ``asyncio.CancelledError``.
    """
    log.info("session_workspace_reaper_started", interval_seconds=interval_seconds)
    try:
        while True:
            try:
                await asyncio.to_thread(sweep_expired)
            except Exception as exc:  # noqa: BLE001 — log and keep sweeping
                log.error("session_workspace_reaper_sweep_failed", error=str(exc), exc_info=True)
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        log.info("session_workspace_reaper_stopped")
        with suppress(asyncio.CancelledError):
            raise
