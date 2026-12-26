"""Primitive read tool — supersedes ``read_file``.

Reads a file's content from the filesystem with explicit path-governance checks
(allowed_paths / forbidden_paths from ``config/governance/tools.yaml``).

By default the tool returns a *truncated head* (first ``DEFAULT_LINE_LIMIT`` lines, capped at
``DEFAULT_HEAD_BYTES``) so a single read never floods the context window. Callers page through
larger files with ``offset``/``limit``, read the end of growing logs with ``tail_lines``, or opt
into a deliberate large read with an explicit ``max_bytes``.

Internal callers (orchestrator, brainstem, Captain's Log) that need a known slice should pass
explicit ``offset``/``limit`` rather than relying on the head default, and should prefer a grep
(via the ``bash`` primitive) to locate the relevant range before reading.

FRE-261 Step 3. FRE-355: tail_lines parameter for large log files.
FRE-410: per-read head cap + line-based offset/limit to stop whole-file context bloat.
FRE-1575: one tool contract — a failure raises :class:`ReadError`.
"""

import os
import shlex
from pathlib import Path
from typing import IO, Any, Literal

import structlog

from personal_agent.governance.worker_read_grant import GrantedFile, ReadGrant, ReadGrantRefused
from personal_agent.telemetry import TraceContext
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives._governance import (
    PATH_CHANGED_ERRNOS,
    PathCode,
    _check_path_governance,
    _expand_path,
    is_allowed_pattern_root,
    open_file_no_symlinks,
)
from personal_agent.tools.primitives.session_workspace import VIRTUAL_ROOT, resolve_path, to_virtual
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = structlog.get_logger(__name__)

# FRE-1779: a helper read the folder /app and got only "not in allowed paths". The refusal for
# a folder says what read does and where the readable code is.
_FOLDER_MESSAGE = (
    "Path {path!r} is a folder. `read` reads files only. Seshat's deployed code is readable "
    "as files under /app/src/..., for example /app/src/personal_agent/orchestrator/executor.py."
)
_FOLDER_NEXT = "Read one file by its full path, such as a .py file under /app/src/personal_agent/."

# ---------------------------------------------------------------------------
# Defaults (FRE-410)
# ---------------------------------------------------------------------------

DEFAULT_LINE_LIMIT = 200  # default head: first N lines
DEFAULT_HEAD_BYTES = 8_192  # default head byte cap (~2K tokens)
LEGACY_TAIL_CAP = 1_048_576  # tail mode keeps the old 1 MiB cap (no log regression)

# ---------------------------------------------------------------------------
# Failure codes (ADR-0156 D6.1)
# ---------------------------------------------------------------------------

ReadCode = Literal[
    PathCode,
    "not_a_file",
    "permission_denied",
    "io_error",
    # ADR-0156 D9.4: a worker read outside its task's file grant.
    "not_granted",
    "file_replaced",
    "grant_ended",
]


class ReadError(ToolError[ReadCode]):
    """A ``read`` failure."""


# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------

read_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="read",
    closed_to_other_users=True,  # FRE-2007: it reaches text of other users
    description=(
        "Read a text file and return its lines. By default it returns the first 200 lines "
        "(about 8 KB) with truncated=true and a marker that names the next call. "
        "For a large file, do not read the whole file and do not answer from the head alone: "
        'find the lines with bash grep -n "<keyword>" <path>, then read each range with '
        "offset=<line> limit=60, and repeat until you have every part. "
        "Use tail_lines for the end of a growing log, and max_bytes only for a deliberate "
        "large read. "
        "/workspace is the workspace folder of this chat session, shared with write, edit and "
        "run_python; read the files that you wrote there with this tool, and list the folder "
        "with run_python (os.listdir). "
        "Do not use it to list a directory (use bash find; in /workspace use run_python) or to "
        "change a file (use write). "
        "A path outside the allowed paths, or a directory, is refused. "
        'Examples: read(path="/app/config/governance/tools.yaml"), '
        'read(path="/app/src/personal_agent/service/app.py", offset=120, limit=60), '
        'read(path="/app/telemetry/logs/current.jsonl", tail_lines=200).'
    ),
    category="read_only",
    parameters=[
        ToolParameter(
            name="path",
            type="string",
            description="Absolute or home-relative path to the file",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="offset",
            type="integer",
            description=(
                "1-based line number to start reading from (default 1). "
                "Use the value from a previous read's marker to page through a large file."
            ),
            required=False,
            default=1,
            json_schema=None,
        ),
        ToolParameter(
            name="limit",
            type="integer",
            description=(
                "Number of lines to return (default 200). Combined with offset to read a range."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="max_bytes",
            type="integer",
            description=(
                "Explicit byte cap on returned content. Defaults to ~8 KB in normal (head/range) "
                "mode and 1 MiB in tail_lines mode. Set a larger value only for a deliberate "
                "large read."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="tail_lines",
            type="integer",
            description=(
                "When set, return the last N lines of the file instead of reading from the start. "
                "Bypasses the head cap so large log files (e.g. current.jsonl) are accessible. "
                "Output is still capped at max_bytes bytes of text (default 1 MiB in tail mode)."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED", "LOCKDOWN", "RECOVERY"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=10,
    error_codes=error_codes(ReadError),
    max_result_tokens=25_000,
    truncation_next_action="Read a smaller range with offset and limit, or a lower max_bytes.",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _read_tail(fh: IO[bytes], n: int, max_bytes: int) -> tuple[str, bool]:
    """Return (content, truncated) for the last *n* lines of an open binary file.

    Seeks backward in 4 KiB blocks until *n+1* newlines have been seen, then
    reconstructs the tail without loading the whole file into memory.
    """
    fh.seek(0, 2)  # seek to EOF
    remaining = fh.tell()

    chunks: list[bytes] = []
    newlines_seen = 0
    block_size = 4096

    while remaining > 0 and newlines_seen <= n:
        read_size = min(block_size, remaining)
        remaining -= read_size
        fh.seek(remaining)
        block = fh.read(read_size)
        chunks.append(block)
        newlines_seen += block.count(b"\n")

    content_bytes = b"".join(reversed(chunks))

    lines = content_bytes.split(b"\n")
    # Drop trailing empty element from a file that ends with a newline
    if lines and lines[-1] == b"":
        lines = lines[:-1]

    tail = lines[-n:] if len(lines) > n else lines
    tail_bytes = b"\n".join(tail)

    truncated = len(tail_bytes) > max_bytes
    if truncated:
        tail_bytes = tail_bytes[-max_bytes:]

    return tail_bytes.decode("utf-8", errors="replace"), truncated


def _read_line_window(
    fh: IO[bytes], offset: int, limit: int, byte_cap: int
) -> tuple[str, bool, int, int, bool]:
    """Return ``(content, truncated, lines_returned, total_lines, line_clipped)`` for a window.

    Reads the 1-based line window ``[offset, offset + limit)``. Streams the file counting every
    line so ``total_lines`` is exact, while retaining only the windowed lines. The byte cap is
    enforced on whole-line boundaries: a line that would push the output past ``byte_cap`` is
    excluded so the continuation offset can re-read it intact. The sole exception is a single
    line larger than ``byte_cap`` on its own, which is clipped mid-line to guarantee forward
    progress; ``line_clipped`` is then True so the caller can tell the reader the clipped line's
    remainder is only reachable with a larger ``max_bytes``.

    Args:
        fh: Open binary file handle positioned at the start.
        offset: 1-based line number to start from (clamped to >= 1).
        limit: Maximum number of lines to consider for the window (expected >= 1).
        byte_cap: Maximum number of bytes of decoded content to return.

    Returns:
        A tuple of the decoded content, whether the window was truncated (more lines follow or a
        byte clip occurred), the number of lines actually returned, the file's total line count,
        and whether a single oversized line was clipped mid-line.
    """
    start = max(offset, 1)
    end = start + limit  # exclusive, 1-based
    window: list[bytes] = []
    total = 0
    for i, raw_line in enumerate(fh, start=1):
        total = i
        if start <= i < end:
            window.append(raw_line)

    out: list[bytes] = []
    used = 0
    byte_clipped = False
    line_clipped = False
    for raw_line in window:
        if used + len(raw_line) <= byte_cap:
            out.append(raw_line)
            used += len(raw_line)
        else:
            if not out:  # single line larger than the cap: clip to make progress
                out.append(raw_line[:byte_cap])
                line_clipped = True
            byte_clipped = True
            break

    content_bytes = b"".join(out)
    lines_returned = len(out)
    more_lines = total > (start - 1) + lines_returned
    truncated = byte_clipped or more_lines
    return (
        content_bytes.decode("utf-8", errors="replace"),
        truncated,
        lines_returned,
        total,
        line_clipped,
    )


def _build_read_marker(
    start: int, lines_returned: int, total: int, line_clipped: bool, path: str
) -> str:
    """Build the directive marker shown when a head/range read is truncated.

    The marker is written in plain, imperative language so even a weak model follows the
    grep-first workflow: locate the relevant lines with grep, then read only those windows with
    ``offset``/``limit``, repeating until every needed part is gathered — instead of answering
    from the head alone or dumping the whole file. For a clean whole-line truncation the
    continuation offset is ``start + lines_returned``. When a single oversized line was clipped
    mid-line (``line_clipped``), that line cannot be completed by paging, so the marker tells the
    reader to raise ``max_bytes`` (or grep within the line).

    Args:
        start: 1-based line number the window started at.
        lines_returned: Number of lines actually returned in this window.
        total: Total number of lines in the file.
        line_clipped: Whether a single oversized line was clipped mid-line.
        path: Resolved file path, embedded into the grep example so it is copy-pasteable.

    Returns:
        A plain-language, imperative marker string instructing the grep-first gather workflow.
    """
    next_offset = start + (lines_returned if lines_returned else 1)
    last = next_offset - 1
    remaining = max(total - last, 0)
    path = shlex.quote(path)  # A file name can hold ``$NAME``, which bash must not expand.
    if line_clipped:
        return (
            f"Line {start} of {total} is too long to show in one read (it was cut off). "
            f"To see all of it: read again with a bigger max_bytes, or find what you need "
            f'inside it with grep -> bash: grep -n "<keyword>" {path}. '
            f"To skip past this line: read with offset={next_offset}."
        )
    return (
        f"You have seen lines {start}-{last} of {total}. {remaining} more line(s) are NOT shown. "
        f"Do NOT answer from only this part, and do NOT read the whole file. "
        f"To get what you need, do this: "
        f'1) FIND it -> bash: grep -n "<keyword>" {path} (gives you line numbers). '
        f"2) READ each line number it returns -> read with offset=<that line> limit=60. "
        f"3) REPEAT until you have every part you need, THEN answer. "
        f"(Or to just keep reading in order: read with offset={next_offset}.)"
    )


def _folder_error(resolved: Path) -> ReadError:
    """Build the refusal for a folder path (FRE-1779).

    Args:
        resolved: The resolved folder path.

    Returns:
        The ``not_a_file`` failure to raise.
    """
    return ReadError(
        "not_a_file",
        _FOLDER_MESSAGE.format(path=str(resolved)),
        retryable=False,
        next_action=_FOLDER_NEXT,
    )


def _grant_error(
    exc: ReadGrantRefused, resolved: Path, trace_id: str, session_id: str | None
) -> ReadError:
    """Log a read that the worker's file grant refuses, and build its failure (ADR-0156 D9.4).

    Args:
        exc: The grant's refusal.
        resolved: The resolved path that the read asked for.
        trace_id: Request trace identifier.
        session_id: Originating session id.

    Returns:
        The ``read`` failure to raise.
    """
    log.warning(
        "read_grant_refused",
        reason=exc.code,
        path=str(resolved),
        trace_id=trace_id,
        session_id=session_id,
    )
    return ReadError(
        exc.code,
        exc.message,
        retryable=False,
        next_action=(
            "Do not retry this path. Read only the files that the task names, or report "
            "that you could not read the file. An artifact has no file path. To read an "
            "artifact, call artifact_read with its artifact_id."
        ),
    )


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def read_executor(
    path: str,
    max_bytes: int | None = None,
    tail_lines: int | None = None,
    offset: int = 1,
    limit: int | None = None,
    *,
    ctx: TraceContext,
    read_grant: ReadGrant | None = None,
) -> dict[str, Any]:
    """Execute the ``read`` primitive tool.

    By default returns a *truncated head* of the file at *path* — the first
    ``DEFAULT_LINE_LIMIT`` lines, capped at ``DEFAULT_HEAD_BYTES`` bytes — after applying
    path-governance checks from ``config/governance/tools.yaml``. When the head is truncated the
    result carries ``truncated=True`` and a ``marker`` string explaining how to page further
    (via *offset*/*limit*) or grep first.

    *offset* (1-based line) and *limit* (line count) read a specific line range. *tail_lines*
    returns the last N lines of a growing log file and takes precedence over *offset*/*limit*.
    An explicit *max_bytes* overrides the default byte cap for a deliberate large read.

    Args:
        path: Absolute or home-relative path to the file.
        max_bytes: Explicit byte cap on returned content. Defaults to ``DEFAULT_HEAD_BYTES`` in
            head/range mode and ``LEGACY_TAIL_CAP`` (1 MiB) in tail mode.
        tail_lines: When set, return the last N lines of the file (takes precedence).
        offset: 1-based line number to start from in head/range mode (default 1).
        limit: Number of lines to return in head/range mode (default
            ``DEFAULT_LINE_LIMIT``).
        ctx: Trace context for structured logging correlation.
        read_grant: A worker task's file grant, injected by the execution layer (ADR-0156
            D9.4). When set, the resolved path must be a granted real path, and the opened
            file must have the device and inode recorded at grant time. ``None`` for the
            primary, whose reads the path rules alone bound.

    Returns:
        In head/range mode::

            {
                "path": str,
                "size_bytes": int,
                "content": str,
                "truncated": bool,
                "offset": int,
                "limit": int,
                "lines_returned": int,
                "total_lines": int,
                "marker": str | None,  # present (str) only when truncated
            }

        Tail mode additionally echoes ``"tail_lines"`` and omits the line-range fields.

    Raises:
        PathRefusalError: The path rules refuse the path.
        ReadError: ``not_a_file``, ``permission_denied`` or ``io_error``; with a grant, also
            ``not_granted``, ``file_replaced`` or ``grant_ended``.
    """
    trace_id = ctx.trace_id
    session_id = ctx.session_id

    # 1. Resolve path
    # A /workspace path names the folder of this session. A path in another session's folder is
    # refused here (FRE-1862).
    try:
        resolved = resolve_path(
            _expand_path(path), session_id, trace_id=trace_id, allow_own_scratch=True
        )
    except ToolError as exc:
        log.warning("read_path_rejected", reason=exc.code, trace_id=trace_id, session_id=session_id)
        raise
    shown = to_virtual(resolved, session_id)  # the name the model uses for this file
    log.debug(
        "read_executor_called",
        path=path,
        resolved=str(resolved),
        trace_id=trace_id,
        session_id=session_id,
    )

    # 2. Path governance
    try:
        _check_path_governance(resolved, tool_name="read", trace_id=trace_id)
    except ToolError as exc:
        log.warning(
            "read_path_rejected",
            reason=exc.code,
            path=str(resolved),
            trace_id=trace_id,
            session_id=session_id,
        )
        if exc.code == "path_not_allowed" and is_allowed_pattern_root(resolved, "read"):
            raise _folder_error(resolved) from exc
        raise

    # 2b. ADR-0156 D9.4, first check: the real path is a path the task named. This
    # refuses an unnamed file, a ../ or symlink path to another file, a hard link at
    # another path, and any read after the task ended. A real path under /app/src passes
    # with no entry (FRE-1778); the no-symlink open below still refuses a late link swap.
    granted: GrantedFile | None = None
    if read_grant is not None:
        try:
            granted = read_grant.check_path(resolved)
        except ReadGrantRefused as exc:
            raise _grant_error(exc, resolved, trace_id, session_id) from exc

    # 3. Must be a regular file. A folder gets the files-only refusal (FRE-1779).
    if resolved.is_dir():
        raise _folder_error(resolved)
    if not resolved.exists() or not resolved.is_file():
        # bash has no /workspace (FRE-1875): list that folder with run_python.
        in_workspace = shown == VIRTUAL_ROOT or shown.startswith(VIRTUAL_ROOT + "/")
        raise ReadError(
            "not_a_file",
            f"Path {shown!r} is not an existing regular file",
            retryable=False,
            next_action=(
                "List the folder with run_python (os.listdir on /workspace; bash has no "
                "/workspace), then read an existing file."
                if in_workspace
                else "Check the path with bash ls or find, then read an existing file."
            ),
        )

    tail_cap = max_bytes if max_bytes is not None else LEGACY_TAIL_CAP
    requested_limit = limit if limit is not None else DEFAULT_LINE_LIMIT
    effective_limit = max(requested_limit, 1)  # a non-positive limit would skip content
    byte_cap = max_bytes if max_bytes is not None else DEFAULT_HEAD_BYTES

    try:
        # The path can change to a link after the checks above, and this process is root.
        with os.fdopen(open_file_no_symlinks(resolved, os.O_RDONLY), "rb") as fh:
            actual_size = os.fstat(fh.fileno()).st_size
            # ADR-0156 D9.4, second check, before any byte is read: the opened file is
            # the file recorded at grant time. This refuses a rename-over and a symlink
            # swapped in after the grant, including between the first check and the open.
            if read_grant is not None and granted is not None:
                try:
                    read_grant.check_opened(granted, os.fstat(fh.fileno()))
                except ReadGrantRefused as exc:
                    raise _grant_error(exc, resolved, trace_id, session_id) from exc
            if tail_lines is not None:
                # 4a. Tail mode — read from EOF; keep the legacy 1 MiB cap unless overridden.
                content, truncated = _read_tail(fh, tail_lines, tail_cap)
            else:
                # 4b. Head/range mode — truncate to a line window, never error on size.
                content, truncated, lines_returned, total_lines, line_clipped = _read_line_window(
                    fh, offset, effective_limit, byte_cap
                )
    except PermissionError as exc:
        log.warning(
            "read_permission_denied",
            path=str(resolved),
            error=str(exc),
            trace_id=trace_id,
            session_id=session_id,
        )
        raise ReadError(
            "permission_denied",
            f"Cannot read {str(resolved)!r}: {exc}",
            retryable=False,
            next_action="Do not retry this file. Read another file or tell the user.",
        ) from exc
    except OSError as exc:
        if exc.errno in PATH_CHANGED_ERRNOS:
            log.warning(
                "read_path_changed",
                path=str(resolved),
                trace_id=trace_id,
                session_id=session_id,
            )
            raise ReadError(
                "file_replaced",
                f"{str(resolved)!r} changed after the path checks and is not the same file, "
                "or the file has a second name.",
                retryable=False,
                next_action="Do not retry this path. Tell the user that the path changed.",
            ) from exc
        log.error(
            "read_io_error",
            path=str(resolved),
            error=str(exc),
            trace_id=trace_id,
            session_id=session_id,
        )
        raise ReadError(
            "io_error",
            f"Reading {str(resolved)!r} failed: {exc}",
            retryable=True,
            next_action="Call read once more; if it fails again, tell the user.",
        ) from exc

    if tail_lines is not None:
        log.info(
            "read_executor_success",
            path=str(resolved),
            size_bytes=actual_size,
            tail_lines=tail_lines,
            truncated=truncated,
            trace_id=trace_id,
            session_id=session_id,
        )
        return {
            "path": shown,
            "size_bytes": actual_size,
            "content": content,
            "truncated": truncated,
            "tail_lines": tail_lines,
        }

    start = max(offset, 1)
    marker = (
        _build_read_marker(start, lines_returned, total_lines, line_clipped, shown)
        if truncated
        else None
    )

    log.info(
        "read_executor_success",
        path=str(resolved),
        size_bytes=actual_size,
        offset=start,
        limit=effective_limit,
        lines_returned=lines_returned,
        total_lines=total_lines,
        truncated=truncated,
        trace_id=trace_id,
        session_id=session_id,
    )
    return {
        "path": shown,
        "size_bytes": actual_size,
        "content": content,
        "truncated": truncated,
        "offset": start,
        "limit": effective_limit,
        "lines_returned": lines_returned,
        "total_lines": total_lines,
        "marker": marker,
    }
