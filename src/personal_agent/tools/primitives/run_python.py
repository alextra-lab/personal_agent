"""Python sandbox executor primitive tool.

Runs arbitrary Python scripts inside a hardened Docker container.  The
container is non-root, read-only root filesystem, no network by default, and
limited to a scratch mount at ``/sandbox``.

See :mod:`sandbox` for the low-level Docker invocation and security model.

FRE-261 Step 5. FRE-1575: one tool contract — a failure raises :class:`RunPythonError`; a
non-zero exit is a normal result, because the script ran.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any, Literal

from personal_agent.config import settings
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives.bash import _truncate_to_bytes
from personal_agent.tools.primitives.sandbox import run_in_sandbox
from personal_agent.tools.primitives.session_workspace import (
    VIRTUAL_ROOT,
    ensure_session_folder,
    limit_bytes,
    measure,
    over_limit,
)
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_OUTPUT_BYTES = 51_200  # 50 KiB — same cap as bash tool
_DEFAULT_TIMEOUT = 60
_MAX_TIMEOUT = 300
_MIN_TIMEOUT = 5

# ---------------------------------------------------------------------------
# Failure codes (ADR-0156 D6.1)
# ---------------------------------------------------------------------------

RunPythonCode = Literal["sandbox_unavailable", "timeout", "out_of_memory"]


class RunPythonError(ToolError[RunPythonCode]):
    """A ``run_python`` failure: the script did not run to completion."""


_OUTPUT_TAIL_CHARS = 800

# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------

run_python_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="run_python",
    description=(
        "Run a Python script in an isolated Docker sandbox and return stdout, stderr and "
        "exit_code. "
        "Use it for computation, data analysis and parsing, with pandas, numpy, requests, "
        "httpx, pyyaml and psutil installed. "
        "Each call is a fresh container: no variable or import carries over, so put the whole "
        "script in one call. "
        "In a chat session the container starts in /workspace, the workspace folder of the "
        "session. It is the same folder that write, edit and read use, so a file that you wrote "
        "there is present, and a file that the script creates there stays for the next call and "
        "the next turn. No other session can see it (on a local gateway the bash tool shares the "
        "gateway account and can). It has a size limit and is removed some days "
        "after its last use. The size limit also caps every single file that the script writes, "
        "in /workspace and in /sandbox. A call with network=true gets no /workspace, because a "
        "module planted there would run with network access: such a call starts in /sandbox, as "
        "before. The working directory is not on sys.path, so a script that imports a module "
        "from /workspace starts with sys.path.insert(0, '/workspace'). "
        "To run tests that you wrote with write, start the runner as a child process in "
        '/workspace: run_python(script="import subprocess, sys; '
        "subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-v'], cwd='/workspace')\"); "
        "for pytest (version 9.2.0 is installed) use '-m', 'pytest', '-v' in place of "
        "'-m', 'unittest', 'discover', '-v'. The network is off, so pip cannot install more. "
        "The sandbox holds Python and Node.js (node, no npm). To test JavaScript, write the files "
        "to /workspace and run node with subprocess from run_python: "
        'run_python(script="import subprocess; '
        "subprocess.run(['node', 'test.js'], cwd='/workspace')\"). "
        "The app source is not importable (from personal_agent fails), and /proc shows the "
        "sandbox, not the host: use bash free or ps for host metrics. "
        "Files written to /sandbox come back in scratch_files, but they do not persist, and "
        "read opens them only in the same turn; files that you need later belong in "
        "/workspace, where they persist, and a relative path lands there, not in scratch_files. "
        "The host filesystem is out of reach. "
        "Network is off by default, and network=true always asks the user. "
        "Output is capped at 50 KiB. A non-zero exit_code is a normal result; a timeout "
        "(default 60 s, at most 300 s) or an out-of-memory kill is an error. "
        "Running node, a test runner or another program on files in /workspace through "
        "subprocess is in scope. Do not use it for shell commands that need the gateway itself "
        "(logs, services, /app/telemetry: use bash) or to read a file (use read). "
        'Examples: run_python(script="print(2 ** 10)"), '
        "run_python(script=\"import pandas as pd\\nprint(pd.DataFrame({'x': [1, 2]})"
        '.describe())").'
    ),
    category="system_dangerous",
    parameters=[
        ToolParameter(
            name="script",
            type="string",
            description="Python script to execute inside the sandbox",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="timeout_seconds",
            type="integer",
            description=(
                f"Timeout in seconds (default {_DEFAULT_TIMEOUT}, "
                f"min {_MIN_TIMEOUT}, max {_MAX_TIMEOUT})"
            ),
            required=False,
            default=_DEFAULT_TIMEOUT,
            json_schema=None,
        ),
        ToolParameter(
            name="network",
            type="boolean",
            description=(
                "Enable outbound network access (attaches to the configured sandbox network). "
                "Disabled by default. Always asks the user (ADR-0156 D8.6)."
            ),
            required=False,
            default=False,
            json_schema=None,
        ),
    ],
    risk_level="high",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=True,
    timeout_seconds=_DEFAULT_TIMEOUT,
    error_codes=error_codes(RunPythonError),
    max_result_tokens=16_000,
    truncation_next_action=(
        "Print less (a summary or the first rows), or write the full output to /sandbox and "
        "print its path."
    ),
)

# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def run_python_executor(
    script: str,
    timeout_seconds: int = _DEFAULT_TIMEOUT,
    network: bool = False,
    *,
    ctx: TraceContext,
) -> dict[str, Any]:
    """Execute *script* in the Python Docker sandbox.

    Security guards fire in this order:
    1. ``docker`` binary availability check.
    2. Timeout clamped to [5, 300].
    3. Per-trace scratch directory created under ``settings.sandbox_scratch_root``.
    4. Sandbox invoked via :func:`run_in_sandbox`.
    5. Output capped at 50 KiB (combined); overflow truncated with a note.

    Args:
        script: Python source code to run inside the container.
        timeout_seconds: Execution timeout.  Clamped to [5, 300]; defaults to 60.
        network: When True the container is attached to the ``cloud-sim`` Docker
            network (outbound access).  When False ``--network=none`` is used.
        ctx: Trace context used for structured logging and scratch-dir
            scoping.

    Returns:
        Dict with keys:
        - ``exit_code`` (int): Container exit code. A non-zero exit is a normal result.
        - ``stdout`` (str): Captured stdout (possibly truncated to 25 KiB).
        - ``stderr`` (str): Captured stderr (possibly truncated to 25 KiB).
        - ``scratch_files`` (list[str]): Paths of files in scratch dir, as the gateway sees them.
        - ``truncated`` (bool): True when output was truncated.
        - ``workspace``, ``workspace_bytes``, ``workspace_limit_bytes`` (FRE-1862): only with a
          session workspace. ``workspace_over_limit`` is added when the folder passed its limit.
        - ``original_bytes`` (int): Only when ``truncated``. The UTF-8 size of stdout and
          stderr together before the cut (FRE-1419).

    Raises:
        RunPythonError: ``sandbox_unavailable`` (no docker), ``timeout``, or
            ``out_of_memory`` (exit 137). The message carries the output tail.
    """
    trace_id = ctx.trace_id

    # ------------------------------------------------------------------
    # 1. Docker binary check
    # ------------------------------------------------------------------
    if shutil.which("docker") is None:
        log.warning("run_python_sandbox_unavailable", trace_id=trace_id)
        raise RunPythonError(
            "sandbox_unavailable",
            "docker binary not found — run_python requires Docker",
            retryable=False,
            next_action="run_python cannot run here. Do the work another way or tell the user.",
        )

    # ------------------------------------------------------------------
    # 2. Clamp timeout
    # ------------------------------------------------------------------
    timeout_seconds = min(max(int(timeout_seconds), _MIN_TIMEOUT), _MAX_TIMEOUT)

    # ------------------------------------------------------------------
    # 3. Per-trace scratch directory
    # ------------------------------------------------------------------
    scratch_dir = Path(settings.sandbox_scratch_root) / trace_id
    # mkdir is handled inside run_in_sandbox; we just pass the path.

    # The session workspace (FRE-1862), mounted as /workspace. A call with no session (a CLI turn,
    # a background task) has none, and runs as it did before. A run with network=true gets none
    # either: Python puts the working directory first on sys.path, so a module that write planted
    # in /workspace would run on the compose network under a card that shows another script.
    workspace: Path | None = None
    workspace_failed = False
    try:
        workspace = None if network else ensure_session_folder(ctx.session_id)
    except OSError as exc:
        log.warning(
            "run_python_workspace_unavailable",
            trace_id=trace_id,
            session_id=ctx.session_id,
            error=type(exc).__name__,
        )
        workspace_failed = True

    log.info(
        "run_python_started",
        trace_id=trace_id,
        timeout_seconds=timeout_seconds,
        network=network,
        scratch_dir=str(scratch_dir),
        image=settings.sandbox_image,
    )

    # ------------------------------------------------------------------
    # 4. Execute in sandbox
    # ------------------------------------------------------------------
    result = await run_in_sandbox(
        image=settings.sandbox_image,
        script=script,
        timeout_seconds=timeout_seconds,
        network=network,
        scratch_host_path=scratch_dir,
        workspace_host_path=workspace,
        workspace_limit_bytes=limit_bytes() if workspace is not None else None,
        trace_id=trace_id,
        tool="run_python",
    )

    if not result.started:
        # FRE-1419: the exit code of a container that never started is docker's or ours, not
        # the script's. The tool contract says that a failure raises.
        log.warning("run_python_sandbox_not_started", trace_id=trace_id)
        raise RunPythonError(
            "sandbox_unavailable",
            f"The sandbox could not start the script. Detail: {result.stderr[-_OUTPUT_TAIL_CHARS:]}",
            retryable=False,
            next_action=(
                "run_python could not start the sandbox. If the call used network=true, try it "
                "once without network. Otherwise do the work another way or tell the user."
            ),
        )

    # The state of the workspace is read before any outcome is raised, so a timeout or an
    # out-of-memory error carries the note too.
    used = await asyncio.to_thread(measure, workspace) if workspace is not None else None
    workspace_note = ""
    if used is not None and over_limit(used):
        log.warning(
            "run_python_workspace_over_limit",
            trace_id=trace_id,
            bytes=used.bytes,
            entries=used.entries,
        )
        workspace_note = (
            " The workspace is over its size or file limit, so write and edit refuse to grow "
            "it. Delete files in /workspace with run_python."
        )

    if result.timed_out:
        # Durable, tool-named, turn-named, limit-named record (FRE-1462 AC-4)
        # distinct from the generic per-call info log below.
        log.warning(
            "run_python_terminated",
            trace_id=trace_id,
            timeout_seconds=timeout_seconds,
            tool="run_python",
        )

    # ------------------------------------------------------------------
    # 5. Output cap (50 KiB combined; 25 KiB per stream)
    # ------------------------------------------------------------------
    half = MAX_OUTPUT_BYTES // 2
    stdout_str = result.stdout
    stderr_str = result.stderr
    truncated = False

    combined_len = len((stdout_str + stderr_str).encode("utf-8"))
    if combined_len > MAX_OUTPUT_BYTES:
        stdout_str = _truncate_to_bytes(stdout_str, half)
        stderr_str = _truncate_to_bytes(stderr_str, half)
        truncated = True
        log.info(
            "run_python_output_truncated",
            trace_id=trace_id,
            original_bytes=combined_len,
            cap_bytes=MAX_OUTPUT_BYTES,
        )

    log.info(
        "run_python_finished",
        trace_id=trace_id,
        exit_code=result.exit_code,
        timed_out=result.timed_out,
        oom=result.oom,
        truncated=truncated,
        scratch_files_count=len(result.scratch_files),
    )

    output_tail = (stdout_str + stderr_str)[-_OUTPUT_TAIL_CHARS:]
    if result.timed_out:
        raise RunPythonError(
            "timeout",
            f"The script did not finish within {timeout_seconds} seconds and was stopped. "
            f"Output tail: {output_tail}{workspace_note}",
            retryable=True,
            next_action=(
                f"Make the script faster or smaller, or raise timeout_seconds (at most "
                f"{_MAX_TIMEOUT})."
            ),
        )
    if result.oom:
        raise RunPythonError(
            "out_of_memory",
            "The sandbox killed the script for using too much memory. "
            f"Output tail: {output_tail}{workspace_note}",
            retryable=False,
            next_action="Process the data in smaller pieces, then call run_python again.",
        )

    output: dict[str, Any] = {
        "exit_code": result.exit_code,
        "stdout": stdout_str,
        "stderr": stderr_str,
        "scratch_files": result.scratch_files,
        "truncated": truncated,
    }
    if truncated:
        # FRE-1419: the helper's audit record keeps the true size of a cut output.
        output["original_bytes"] = combined_len
    if workspace_failed:
        output["workspace_error"] = (
            "The session workspace could not be prepared, so /workspace is not mounted in this run."
        )
    if workspace is not None and used is not None:
        output["workspace"] = VIRTUAL_ROOT
        output["workspace_bytes"] = used.bytes
        output["workspace_limit_bytes"] = limit_bytes()
        if workspace_note:
            output["workspace_over_limit"] = workspace_note.strip()
    return output
