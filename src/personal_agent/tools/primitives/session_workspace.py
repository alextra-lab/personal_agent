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
* The workspace directory (``/app/agent_workspace``) is root's and sticky at startup
  (``prepare_workspace``), so the child cannot rename or replace the sessions root. As a second
  barrier, and as the rule of FRE-1875, the tools refuse every absolute path below the workspace
  directory that is outside the caller's own folder. That covers another session, a folder that
  the ``bash`` child made (``/app/agent_workspace/click-counter``), the sessions root, a renamed
  sessions root and the workspace directory itself. The one exception is for ``read`` alone: the
  ``run_python`` scratch folder of the current trace (``<sandbox_scratch_root>/<trace-id>``),
  whose files ``scratch_files`` names by host path. A call with no session has no own folder, and
  a call with no trace id has no scratch folder. The refusal names ``/workspace``, where the files of a session belong.
* The workspace needs a process that can keep the folders private: root, or the ``local``
  profile, where the ``bash`` child shares the gateway's account. Otherwise there is none.
* The sessions root must be a direct child of the workspace directory. Another place gives none.

Size and retention
------------------
``session_workspace_max_mb`` and ``session_workspace_max_files`` limit a folder. ``write`` and
``edit`` refuse a change that grows it past a limit, and the check runs in a thread and stops its
walk at the limit. ``session_workspace_retention_days`` limits its age. Each use of a folder
renews a marker that root owns, outside the folder (the sandbox user owns the folder and can set
its times). :func:`run_session_workspace_reaper` removes the folders whose marker is old.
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
from dataclasses import dataclass
from pathlib import Path

import structlog

from personal_agent.config import settings
from personal_agent.tools.primitives._child_workspace import WORKSPACE_ROOT, path_for_root_open
from personal_agent.tools.primitives._governance import (
    PathRefusalError,
    make_directory_no_symlinks,
    open_no_symlinks,
)
from personal_agent.tools.primitives.sandbox import _SANDBOX_GID, _SANDBOX_UID

log = structlog.get_logger(__name__)

#: What the model calls the session folder, in every tool and inside the sandbox container.
VIRTUAL_ROOT = "/workspace"

#: The directory that holds the sessions root. A tool that is not the gateway cannot move it.
WORKSPACE_BASE = WORKSPACE_ROOT

_FOLDER_MODE = 0o700
_REAPER_INTERVAL_SECONDS = 3600.0
#: The last use of each session, one file per UUID, in the sessions root (root's and private).
_MARKER_DIRECTORY = ".used"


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


def workspace_available() -> bool:
    """Tell whether this process can keep session folders private and in place.

    The sessions root must be a direct child of the workspace directory, where the volume mount
    and the startup step cover it. The process must be root, or run on the ``local`` profile,
    where the ``bash`` child is the gateway's own account and no other account exists to keep out.

    Returns:
        True when session workspaces are given.
    """
    if sessions_root().parent != WORKSPACE_BASE:
        return False
    return os.geteuid() == 0 or settings.deployment_profile == "local"


def session_folder(session_id: str | None) -> Path | None:
    """Return the folder of a session, as the gateway sees it, without creating it.

    Args:
        session_id: The session id of the trace context.

    Returns:
        The folder, or ``None`` when the session id is no UUID or no workspace is available.
    """
    key = session_key(session_id)
    if key is None or not workspace_available():
        return None
    return sessions_root() / key


def limit_bytes() -> int:
    """Return the size limit of one session workspace, in bytes."""
    return int(settings.session_workspace_max_mb) * 1024 * 1024


def limit_entries() -> int:
    """Return the limit of files and folders in one session workspace."""
    return int(settings.session_workspace_max_files)


def _is_within(path: Path, folder: Path) -> bool:
    """Tell whether *path* is *folder* or lies below it, by the configured or the real form."""
    return any(path == base or path.is_relative_to(base) for base in {folder, folder.resolve()})


def _prepare_directory(path: Path, *, owner: tuple[int, int] | None) -> None:
    """Set the owner and the mode of one directory, through a no-link descriptor.

    Args:
        path: The directory, in the form that the no-link open needs.
        owner: The ids to give it. ``None`` leaves the owner alone. A process that is not root
            cannot give a file away, so it skips the owner. It can still make its own directory
            private.

    Raises:
        OSError: The directory cannot open or change.
    """
    fd = open_no_symlinks(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
    try:
        if owner is not None and os.geteuid() == 0:
            os.fchown(fd, *owner)
        os.fchmod(fd, _FOLDER_MODE)
    finally:
        os.close(fd)


def _touch_marker(root: Path, key: str) -> None:
    """Record the use of a session, in a file that root owns and the sandbox cannot reach.

    Args:
        root: The sessions root, in the form that the no-link open needs.
        key: The canonical session key.

    Raises:
        OSError: The marker cannot be written.
    """
    markers = root / _MARKER_DIRECTORY
    make_directory_no_symlinks(markers)
    fd = open_no_symlinks(markers / key, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.utime(fd)
    finally:
        os.close(fd)


def ensure_session_folder(session_id: str | None) -> Path | None:
    """Create the folder of a session, and make it the sandbox user's and private.

    It runs on every use, so a folder that exists is repaired, and its use is recorded in a marker
    outside the folder, for the retention sweep. The sessions root is root's and private, so the
    ``bash`` child cannot list the other sessions.

    Args:
        session_id: The session id of the trace context.

    Returns:
        The folder, or ``None`` when the session id is no UUID or no workspace is available.

    Raises:
        OSError: The folder cannot be created or given, or a part of its path is a link.
    """
    folder = session_folder(session_id)
    if folder is None:
        if session_key(session_id) is not None and not workspace_available():
            log.warning("session_workspace_not_available", session_id=session_id)
        return None
    root = path_for_root_open(sessions_root())
    make_directory_no_symlinks(root)
    _prepare_directory(root, owner=(0, 0))
    own = path_for_root_open(folder)
    make_directory_no_symlinks(own)
    _prepare_directory(own, owner=(_SANDBOX_UID, _SANDBOX_GID))
    _touch_marker(root, own.name)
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


def _in_own_scratch(resolved: Path, trace_id: str | None) -> bool:
    """Tell whether a resolved path lies in the ``run_python`` scratch folder of this trace.

    The folder is named as ``run_python`` names it: ``<sandbox_scratch_root>/<trace_id>``. A trace
    id that is not one plain path part (empty, ``.``, ``..``, or with a separator) has none.

    Args:
        resolved: The resolved path.
        trace_id: The trace id of the call, or ``None``.

    Returns:
        True when the path is the folder or lies below it.
    """
    if not trace_id or trace_id in {".", ".."} or Path(trace_id).name != trace_id:
        return False
    return _is_within(resolved, Path(settings.sandbox_scratch_root) / trace_id)


def resolve_path(
    raw_path: str,
    session_id: str | None,
    *,
    trace_id: str | None = None,
    allow_own_scratch: bool = False,
) -> Path:
    """Resolve a path from the model, and keep a session out of the folders of the others.

    A path that starts with ``/workspace`` names the session folder. The real path of the own
    folder works too. Any other path in the workspace volume (``/app/agent_workspace``) is refused
    (FRE-1875), except, for a read, a path in the ``run_python`` scratch folder of the current trace. The caller still applies the path rules to the result.

    Args:
        raw_path: The path argument of the tool, after ``_expand_path``.
        session_id: The session id of the trace context.
        trace_id: The trace id of the trace context. It names the own scratch folder.
        allow_own_scratch: True for ``read``: the scratch folder of ``trace_id`` is allowed. Writes
            never get it, and no other scratch folder, and not the scratch root.

    Returns:
        The resolved absolute path.

    Raises:
        PathRefusalError: ``/workspace`` is used without a session workspace, the path leaves the
            own folder, or it lies anywhere else in the workspace volume.
    """
    expanded = Path(raw_path).expanduser()
    text = str(expanded)
    if text == VIRTUAL_ROOT or text.startswith(VIRTUAL_ROOT + "/"):
        try:
            folder = ensure_session_folder(session_id)
        except OSError as exc:
            log.error(
                "session_workspace_prepare_failed",
                session_id=session_id,
                error=type(exc).__name__,
                trace_id=trace_id,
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
    if _is_within(resolved, WORKSPACE_BASE):
        # scratch_files names the files of this turn's run_python call by host path, and the model
        # reads one there. The path is resolved first, so a link in the folder that leads to
        # another folder of the volume fails this test.
        if allow_own_scratch and _in_own_scratch(resolved, trace_id):
            return resolved
        raise _refuse(
            f"The path {str(resolved)!r} is in the workspace volume, outside the folder of this "
            "session. Files of this session belong in /workspace (for example /workspace/app/x)."
        )
    return resolved


def in_workspace_volume(raw_path: str) -> bool:
    """Tell whether a path from the model is in the workspace volume, after links resolve.

    The policy check in front of the permission step uses it, so that a path that
    :func:`resolve_path` refuses gets no approval card (FRE-1875). A path that cannot resolve
    is not in the volume here: the policy check and the tool refuse it by their own rules.

    Args:
        raw_path: The path argument of the tool, after ``_expand_path``.

    Returns:
        True when the path is in ``/app/agent_workspace``, in its own folder or elsewhere.
    """
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError, RuntimeError, ValueError:
        return False
    return _is_within(resolved, WORKSPACE_BASE)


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


@dataclass(frozen=True)
class WorkspaceUsage:
    """What a bounded walk of a session folder found.

    Attributes:
        bytes: The sum of the sizes of the regular files seen. A lower bound when ``capped``.
        entries: The number of files and folders seen. A lower bound when ``capped``.
        capped: True when the walk stopped at a limit, so the folder counts as full.
    """

    bytes: int
    entries: int
    capped: bool


def measure(folder: Path) -> WorkspaceUsage:
    """Walk a folder, follow no link, and stop at the size or the entry limit.

    The walk is a blocking call. Run it with ``asyncio.to_thread``.

    Args:
        folder: The session folder.

    Returns:
        The usage. It stops as soon as a limit is passed, so a huge tree costs a bounded walk.
    """
    max_bytes = limit_bytes()
    max_entries = limit_entries()
    total = 0
    count = 0
    pending = [path_for_root_open(folder)]
    while pending:
        current = pending.pop()
        try:
            iterator = os.scandir(current)
        except OSError:
            continue
        with iterator:
            for entry in iterator:
                count += 1
                try:
                    status = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(status.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(status.st_mode):
                    total += status.st_size
                if total > max_bytes or count >= max_entries:
                    return WorkspaceUsage(total, count, True)
    return WorkspaceUsage(total, count, False)


def growth_of_write(resolved: Path, *, new_bytes: int, replaces: bool) -> tuple[int, bool]:
    """Work out how much a write adds to its folder.

    Args:
        resolved: The resolved path that the tool will write.
        new_bytes: The size of the data that the tool writes.
        replaces: Whether the write replaces the file (the old size then leaves the sum), or adds
            to it (append).

    Returns:
        The change in bytes, and whether the file is new.
    """
    try:
        status = os.lstat(resolved)
    except OSError:
        return new_bytes, True
    old_bytes = status.st_size if replaces and stat.S_ISREG(status.st_mode) else 0
    return new_bytes - old_bytes, False


async def check_room(
    resolved: Path, session_id: str | None, *, growth: int, new_file: bool
) -> None:
    """Refuse a change that would grow the session workspace past a limit.

    A path outside the session folder is not counted. A change that adds no bytes and no file
    passes, so the model can always shrink a full workspace. The walk runs in a thread and stops
    at the limit.

    Args:
        resolved: The resolved path that the tool will write.
        session_id: The session id of the trace context.
        growth: The change in bytes (see :func:`growth_of_write`).
        new_file: Whether the change creates a file.

    Raises:
        WorkspaceFullError: The folder would pass the size limit or the entry limit, or the walk
            stopped at a limit (the folder counts as full).
    """
    own = session_folder(session_id)
    if own is None or not _is_within(resolved, own) or (growth <= 0 and not new_file):
        return
    used = await asyncio.to_thread(measure, own)
    limit = limit_bytes()
    if used.capped:
        # The walk stopped early, so its byte count is a lower bound: the folder counts as full.
        raise WorkspaceFullError(
            f"The session workspace is full: it holds at least {used.entries} files and folders "
            f"and {used.bytes} bytes (limits {limit_entries()} and {limit})."
        )
    if used.bytes + max(growth, 0) > limit:
        raise WorkspaceFullError(
            f"The session workspace holds {used.bytes} bytes of its {limit} byte limit, "
            f"and this change adds {growth} bytes."
        )
    if new_file and used.entries + 1 > limit_entries():
        raise WorkspaceFullError(
            f"The session workspace holds {used.entries} files and folders, which is its limit "
            f"of {limit_entries()}."
        )


def over_limit(used: WorkspaceUsage) -> bool:
    """Tell whether a measured folder is past a limit."""
    return used.capped or used.bytes > limit_bytes()


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def _open_markers(root_fd: int) -> int | None:
    """Open the marker directory below an open sessions root, or return ``None``."""
    try:
        return os.open(
            _MARKER_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
        )
    except OSError:
        return None


def sweep_expired(*, now: float | None = None) -> int:
    """Remove the session folders that nobody used for longer than the retention period.

    The use is the time of the marker that root keeps outside the folder, because the sandbox
    user owns the folder and can set its times. A folder with no marker gets one now, so a
    missing marker delays the removal and does not hasten it. The sessions root opens with no
    symbolic link, and each folder goes through that descriptor, so a link in the place of the
    root, or of a folder, removes nothing outside the root.

    Args:
        now: The time to measure from, in epoch seconds. Defaults to the current time.

    Returns:
        The number of folders removed.
    """
    current = time.time() if now is None else now
    cutoff = current - int(settings.session_workspace_retention_days) * 86400
    try:
        root_fd = open_no_symlinks(sessions_root(), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return 0
    removed = 0
    markers_fd = _open_markers(root_fd)
    try:
        for name in os.listdir(root_fd):
            if session_key(name) != name:
                continue
            try:
                if not stat.S_ISDIR(os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode):
                    continue
                last_used = _marker_time(markers_fd, name)
                if last_used is None:
                    if markers_fd is None:
                        os.mkdir(_MARKER_DIRECTORY, 0o700, dir_fd=root_fd)
                        markers_fd = _open_markers(root_fd)
                    _mark(markers_fd, name)
                    continue
                if last_used >= cutoff:
                    continue
                shutil.rmtree(name, dir_fd=root_fd)
                with suppress(OSError):
                    if markers_fd is not None:
                        os.unlink(name, dir_fd=markers_fd)
                removed += 1
                log.info("session_workspace_expired", session_id=name)
            except OSError as exc:
                log.warning(
                    "session_workspace_expire_failed", session_id=name, error=type(exc).__name__
                )
        if markers_fd is not None:  # a marker whose folder is gone, and is old, goes too
            folders = set(os.listdir(root_fd))
            for name in os.listdir(markers_fd):
                last_used = _marker_time(markers_fd, name)
                if name not in folders and last_used is not None and last_used < cutoff:
                    with suppress(OSError):
                        os.unlink(name, dir_fd=markers_fd)
    finally:
        if markers_fd is not None:
            os.close(markers_fd)
        os.close(root_fd)
    return removed


def _marker_time(markers_fd: int | None, name: str) -> float | None:
    """Return the time of a session's marker, or ``None`` when it has none."""
    if markers_fd is None:
        return None
    try:
        return os.stat(name, dir_fd=markers_fd, follow_symlinks=False).st_mtime
    except OSError:
        return None


def _mark(markers_fd: int | None, name: str) -> None:
    """Write a marker of the current time for a session folder that has none."""
    if markers_fd is None:
        return
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=markers_fd)
    try:
        os.utime(fd)
    finally:
        os.close(fd)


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
