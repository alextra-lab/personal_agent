"""Primitive write tool — supersedes ``write_file``.

Writes content to a file (overwrite or append mode) with explicit path-governance
checks (allowed_paths / forbidden_paths / unattended_paths from
``config/governance/tools.yaml``).

FRE-261 Step 3. FRE-1575: one tool contract — a failure raises :class:`WriteError`.
"""

import os
from pathlib import Path
from typing import Any, Literal

import structlog

from personal_agent.config import load_governance_config
from personal_agent.telemetry import TraceContext
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives._child_workspace import give_to_child, missing_parts
from personal_agent.tools.primitives._governance import (
    PATH_CHANGED_ERRNOS,
    PathCode,
    _check_durability,
    _check_path_governance,
    _expand_path,
    _matches_any,
    open_file_no_symlinks,
)
from personal_agent.tools.primitives.session_workspace import (
    WorkspaceFullError,
    check_room,
    give_to_sandbox_user,
    growth_of_write,
    in_session_workspace,
    resolve_path,
    to_virtual,
)
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Failure codes (ADR-0156 D6.1)
# ---------------------------------------------------------------------------

WriteCode = Literal[
    PathCode, "invalid_mode", "permission_denied", "path_changed", "io_error", "workspace_full"
]


class WriteError(ToolError[WriteCode]):
    """A ``write`` failure."""


# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------

write_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="write",
    closed_to_other_users=True,  # FRE-2007: it reaches text of other users
    description=(
        "Write text to a file and create its parent directories. "
        "Mode 'overwrite' (the default) replaces the whole file; 'append' adds to its end. "
        "/workspace is the workspace folder of this chat session. Put code that you will run "
        "there: run_python sees the same files at /workspace and starts in that folder. Files in "
        "it stay for the next call and the next turn of the session, and no other session can "
        "see them (on a local gateway the bash tool shares the gateway account and can). "
        "It has a size limit and is removed some days after its last use. "
        "For a small build (a few files and their tests), write the files in /workspace and run "
        "the tests with run_python in the same turn; the development agent is for large builds. "
        "When the build is done, give it to the user with workspace_publish in the same turn, "
        "and do not ask first. "
        "Durable paths survive a restart: /workspace and /app/telemetry/**. "
        "A path under /app/agent_workspace/ outside /workspace is refused: use /workspace/... "
        "instead. Any other path under /app/ is refused, because a rebuild destroys it; use /tmp/ "
        "for scratch work that need not survive. "
        "To change part of an existing file, use edit. "
        "Do not use it to read a file (use read) or to run code (use run_python). "
        "A path outside the allowed paths is refused. "
        'Examples: write(path="/workspace/pkg/calc.py", content="def add(a, b):\\n    '
        'return a + b\\n"), write(path="/tmp/run-log.md", content="\\n## Step 2\\n...", '
        'mode="append").'
    ),
    category="system_write",
    parameters=[
        ToolParameter(
            name="path",
            type="string",
            description="Absolute or home-relative path to write",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="content",
            type="string",
            description="Text content to write",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="mode",
            type="string",
            description="'overwrite' (default) or 'append'",
            required=False,
            default="overwrite",
            json_schema=None,
        ),
    ],
    risk_level="high",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED", "RECOVERY"],
    requires_approval=False,  # approval is via governance YAML + executor.py
    requires_sandbox=False,
    timeout_seconds=10,
    error_codes=error_codes(WriteError),
    max_result_tokens=1_000,
)


# ---------------------------------------------------------------------------
# Write-specific governance helper
# ---------------------------------------------------------------------------


def _is_unattended_path(
    resolved: Path, tool_name: str = "write", *, trace_id: str | None = None
) -> bool:
    """Check whether *resolved* is under any ``unattended_paths`` for *tool_name*.

    Scratch/unattended paths (e.g. ``/tmp/**``) allow ``write`` to proceed
    without an additional approval flag in NORMAL mode.

    Args:
        resolved: Fully resolved absolute path.
        tool_name: Key to look up in ``governance_config.tools``.
        trace_id: Originating request trace_id, threaded onto the
            governance-load failure log for §I3 identity threading.

    Returns:
        True when the path is within an unattended scratch area.
    """
    try:
        governance = load_governance_config()
    except Exception as exc:  # noqa: BLE001
        log.warning("write_unattended_check_error", error=str(exc), trace_id=trace_id)
        return False

    policy = governance.tools.get(tool_name)
    if policy is None or not policy.unattended_paths:
        return False

    path_str = str(resolved)
    return _matches_any(path_str, policy.unattended_paths)


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def write_executor(
    path: str,
    content: str,
    mode: str = "overwrite",
    *,
    ctx: TraceContext,
) -> dict[str, Any]:
    """Execute the ``write`` primitive tool.

    Writes *content* to the file at *path*, after applying path-governance
    checks from ``config/governance/tools.yaml``.  Parent directories are
    created automatically.

    Args:
        path: Absolute or home-relative path to write.
        content: Text content to write.
        mode: ``'overwrite'`` (default) replaces the file; ``'append'`` adds
            to the end.
        ctx: Trace context for structured logging correlation.

    Returns:
        ``{"path": str, "bytes_written": int, "mode": str}``. When the path is outside all
        ``unattended_paths`` an extra advisory key ``requires_approval_in_normal_mode: True``
        is included.

    Raises:
        PathRefusalError: The path rules or the durability check refuse the path.
        WriteError: ``invalid_mode``, ``permission_denied`` or ``io_error``.
    """
    trace_id = ctx.trace_id

    # 1. Validate mode
    if mode not in ("overwrite", "append"):
        raise WriteError(
            "invalid_mode",
            f"mode must be 'overwrite' or 'append', got {mode!r}",
            retryable=True,
            next_action="Call write again with mode='overwrite' or mode='append'.",
        )

    # 2. Resolve path
    # A /workspace path names the folder of this session. A path in another session's folder is
    # refused here (FRE-1862).
    try:
        resolved = resolve_path(_expand_path(path), ctx.session_id)
    except ToolError as exc:
        log.warning("write_path_rejected", reason=exc.code, trace_id=trace_id)
        raise
    log.debug(
        "write_executor_called", path=path, resolved=str(resolved), mode=mode, trace_id=trace_id
    )

    # 3. Path governance
    try:
        _check_path_governance(resolved, tool_name="write", trace_id=trace_id)
    except ToolError as exc:
        log.warning(
            "write_path_rejected",
            reason=exc.code,
            path=str(resolved),
            trace_id=trace_id,
        )
        raise

    # 3b. Durability (FRE-1352) — refuse a write into the ephemeral container layer
    # under /app; only bind-mounted subdirectories survive a restart.
    _check_durability(resolved, tool_name="write", trace_id=trace_id)

    # 3c. Size and entry limits of the session workspace (FRE-1862)
    growth, new_file = growth_of_write(
        resolved,
        # errors="replace": the write itself reports a character that cannot encode
        new_bytes=len(content.encode("utf-8", errors="replace")),
        replaces=mode == "overwrite",
    )
    try:
        await check_room(resolved, ctx.session_id, growth=growth, new_file=new_file)
    except WorkspaceFullError as exc:
        log.warning("write_workspace_full", path=str(resolved), trace_id=trace_id)
        raise WriteError(
            "workspace_full",
            f"The session workspace is full. {exc}",
            retryable=False,
            next_action=(
                "Make files smaller or remove files you do not need (run_python can delete "
                "them in /workspace), then write again."
            ),
        ) from exc

    # 4. Scratch-dir / unattended detection
    unattended = _is_unattended_path(resolved, tool_name="write", trace_id=trace_id)

    # 5. Create parent directories, then write
    try:
        # The path can change to a link after the checks above, and this process is root.
        # An existing file opens with no O_CREAT: the kernel's fs.protected_regular refuses
        # O_CREAT, even for root, on a file that another user owns in a sticky directory (/tmp).
        created = missing_parts(resolved)
        flags = os.O_WRONLY | (os.O_TRUNC if mode == "overwrite" else os.O_APPEND)
        try:
            try:
                fd = open_file_no_symlinks(resolved, flags)
            except FileNotFoundError:
                fd = open_file_no_symlinks(
                    resolved, flags | os.O_CREAT | os.O_EXCL, make_parents=True
                )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
        finally:
            # Also after a failure: a retry finds these parts in place, and does not give them.
            # In the session folder the sandbox user runs the files, so it gets them, not nobody.
            if in_session_workspace(resolved, ctx.session_id):
                give_to_sandbox_user(created, session_id=ctx.session_id, trace_id=trace_id)
            else:
                give_to_child(created, trace_id=trace_id)
    except PermissionError as exc:
        log.warning(
            "write_permission_denied", path=str(resolved), error=str(exc), trace_id=trace_id
        )
        raise WriteError(
            "permission_denied",
            f"Cannot write {str(resolved)!r}: {exc}",
            retryable=False,
            next_action="Do not retry this path. Write under /workspace/ or /tmp/.",
        ) from exc
    except OSError as exc:
        if exc.errno in PATH_CHANGED_ERRNOS:
            log.warning("write_path_changed", path=str(resolved), trace_id=trace_id)
            raise WriteError(
                "path_changed",
                f"{str(resolved)!r} is not the plain file path that the checks saw: "
                "a part of it is a link or no directory, or the file has a second name.",
                retryable=False,
                next_action="Do not retry this path. Tell the user that the path changed.",
            ) from exc
        log.error("write_io_error", path=str(resolved), error=str(exc), trace_id=trace_id)
        raise WriteError(
            "io_error",
            f"Writing {str(resolved)!r} failed: {exc}",
            retryable=True,
            next_action="Call write once more; if it fails again, tell the user.",
        ) from exc

    bytes_written = len(content.encode("utf-8"))
    log.info(
        "write_executor_success",
        path=str(resolved),
        bytes_written=bytes_written,
        mode=mode,
        unattended=unattended,
        trace_id=trace_id,
    )

    result: dict[str, Any] = {
        "path": to_virtual(resolved, ctx.session_id),
        "bytes_written": bytes_written,
        "mode": mode,
    }

    if not unattended:
        result["requires_approval_in_normal_mode"] = True

    return result
