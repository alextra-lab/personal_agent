"""Sandboxed bash command executor primitive tool.

Provides a ``bash`` tool that executes shell commands in the agent's container.

Security model
--------------
* Whether a command runs, asks or is refused is decided before this executor is
  called, by the permission rules (``config/governance/permissions.yaml``, ADR-0156
  D8) in ``ToolExecutionLayer._check_permissions``. The command is parsed with a
  shell parser, and each subcommand must match an allow rule as a plain command; any
  other command asks the user. The former ``hard_deny_patterns`` are deny rules there
  (FRE-1574).
* Commands run via ``/bin/bash -o pipefail -c <command>`` — shell semantics are
  fully supported: pipes (``|``), logical operators (``&&``, ``||``), command
  separators (``;``), redirects, glob expansion, and env substitution all work.
  This is safe because no user-visible string is interpolated into the shell
  invocation itself; the command is passed as a single ``-c`` argument.
* Timeout is clamped to [1, 120] seconds.
* Output is capped at 50 KiB (combined stdout + stderr); overflow is written to
  a scratch file and the path is returned.
* On a deployed gateway (``deployment_profile`` ``cloud`` or ``eval``) the child runs as the
  unprivileged ``nobody`` account with an allowlisted environment (FRE-1505, FRE-1732). The
  output goes back to the model, so the child must not read a credential: a non-root process
  cannot open ``/proc/<pid>/environ`` of any root process (the gateway, PID 1, health checks,
  sibling children), and the kernel clears capabilities on the uid change. If the gateway is
  not root it cannot drop privileges, so bash refuses and spawns nothing. The identity change
  runs through ``setpriv`` because the served event loop (uvloop) rejects the
  ``user``/``group``/``extra_groups`` spawn kwargs (FRE-1518). On ``cloud`` the child owns
  ``/app/agent_workspace`` (:mod:`._child_workspace`).
* Two reviewed skill scripts need a credential (FRE-1732). On ``cloud``, when the whole command
  is one plain call of such a script, the script runs with no shell, from a fixed interpreter and
  path, and with only the names that it reads. It runs as a second unprivileged account,
  ``seshat-scripts``: ``nobody`` cannot read its environment, and it has no root, no capabilities
  and no Docker socket. Any other form, such as a pipe, runs as ``nobody`` with no credential.

FRE-261 Step 4 · FRE-283 (real shell contract) · FRE-1505 (eval credential isolation) ·
FRE-1518 (isolation on the served event loop) · FRE-1732 (isolation on every deployment) · FRE-1574 (one permission model) ·
FRE-1575 (one tool contract: a guard failure raises :class:`BashError`; a non-zero exit is a
normal result, because the tool ran the command).
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from personal_agent.config import settings
from personal_agent.governance.bash_matcher import parse_bash
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives._child_workspace import (
    CHILD_GID,
    CHILD_UID,
    give_to_child,
    missing_parts,
    path_for_root_open,
)
from personal_agent.tools.primitives._governance import open_file_no_symlinks
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_OUTPUT_BYTES = 51_200  # 50 KiB
_DEFAULT_TIMEOUT = 30
_MAX_TIMEOUT = 120

# Exit code for a process terminated by SIGPIPE (signal 13): 128 + 13 = 141.
# Under ``-o pipefail`` this surfaces when a downstream pipeline consumer
# (``head``, ``grep -q``, …) closes the pipe early and the upstream producer
# is killed.  That is benign early-exit behavior, not a command failure. FRE-470.
_SIGPIPE_EXIT_CODE = 141

# FRE-1505, FRE-1732: the environment of the bash child on a deployed gateway.
# An allowlist, not a denylist: AGENT_DATABASE_URL carries a password under a name no
# suffix pattern matches. TMPDIR is /tmp, which ``nobody`` can write. HOME must be out of reach of
# the ``write`` tool: curl, jq, git and psql read start-up files from it, and ``write`` runs with no
# approval card, so a planted ~/.curlrc would change what an allowed curl sends. The image creates
# this directory for ``nobody``, because mmdc's browser needs a writable one (FRE-1732).
# PUPPETEER_EXECUTABLE_PATH names the browser in the image, and mmdc cannot start without it.
CHILD_ENV_NAMES: frozenset[str] = frozenset(
    {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "VIRTUAL_ENV", "PUPPETEER_EXECUTABLE_PATH"}
)
_CHILD_HOME = "/var/lib/seshat-bash-home"
_CHILD_TMPDIR = "/tmp"


# setpriv (util-linux) changes identity and then execs the program, so the spawned PID is it.
# All capability sets are cleared, and no_new_privs stops a setuid binary regaining root.
def _setpriv_argv(uid: int, gid: int) -> tuple[str, ...]:
    return (
        "/usr/bin/setpriv",
        f"--reuid={uid}",
        f"--regid={gid}",
        "--clear-groups",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
        "--",
    )


CHILD_SETPRIV_ARGV = _setpriv_argv(CHILD_UID, CHILD_GID)
# The account in Dockerfile.gateway for a script that holds a credential. It is not ``nobody``, so
# a ``nobody`` child cannot read /proc/<pid>/environ of the script.
SCRIPT_CHILD_UID = 65533
SCRIPT_CHILD_GID = 65533
SCRIPT_SETPRIV_ARGV = _setpriv_argv(SCRIPT_CHILD_UID, SCRIPT_CHILD_GID)

# FRE-1732: the reviewed skill scripts that need a credential, and the names that each one reads.
# probe_services.py reads no Elasticsearch name (FRE-361): it probes `es-read:9200`, whose proxy adds
# the read-only credential, so the script holds none.
# The process that runs one takes the interpreter, the script and PATH from here, not from the
# command. It gets no HOME or TMPDIR, because ``nobody`` can write /tmp, and tools read start-up
# files from those places. A new entry needs a review of the script's arguments.
_APP_DIR = "/app"
_OVERFLOW_ROOT = Path("/tmp/agent_scratch")
_SPACES = re.compile(r"\s+")
_OVERFLOW_NAME = re.compile(r"bash_output_([0-9]{1,9})\.txt")
_SCRIPT_CHILD_PATH = "/app/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_SCRIPT_CHILD_ENV_NAMES = frozenset({"LANG", "LC_ALL", "LC_CTYPE", "TZ"})
_SCRIPT_CREDENTIAL_NAMES: Mapping[str, frozenset[str]] = {
    "skills/graph-inspection/scripts/cypher.py": frozenset(
        {"AGENT_NEO4J_URI", "AGENT_NEO4J_USER", "AGENT_NEO4J_PASSWORD"}
    ),
    "skills/service-health/scripts/probe_services.py": frozenset(
        {
            "AGENT_DATABASE_URL",
            "AGENT_NEO4J_URI",
            "AGENT_EVENT_BUS_REDIS_URL",
            "AGENT_EVENT_BUS_REDIS_PASSWORD",
        }
    ),
}

# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------

BashCode = Literal["empty_command", "timeout", "os_error", "credential_isolation_unavailable"]


class BashError(ToolError[BashCode]):
    """A ``bash`` failure: the command did not run to completion."""


bash_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="bash",
    closed_to_other_users=True,  # FRE-2007: it reaches text of other users
    description=(
        "Run a shell command in the agent's container with /bin/bash -o pipefail -c; pipes, "
        "&&, ||, ;, redirects and globs work. "
        "Commands start in /app; use absolute paths (for example /app/src, /app/config, "
        "/app/telemetry). "
        "A command runs without asking only when every subcommand is a plain command that an "
        "allow rule covers, such as ls, cat, grep, find, head, tail, wc, sort, jq, ps, df or "
        "free. "
        "curl runs without asking only for a read of internal telemetry (Elasticsearch reads at "
        "es-read:9200, Tempo reads, and the health endpoints) at one plain http://host:port/path "
        "URL; "
        "every other curl asks. "
        "A plain command has literal words only: no $VAR or $(...), no unquoted glob such as "
        "*.py (quote it: '*.py'), no ~, no VAR=x in front, no here-doc, and no redirection "
        "except > /dev/null, 2> /dev/null and 2>&1. "
        "Any other command asks the user on an approval card; python3, awk, sed, env, psql "
        "and redis-cli always ask, and rm -rf, sudo, wget, ssh and dd are always refused. "
        "A refusal names the subcommand and the rule: do not retry it, use a covered command. "
        "To count files use find <dir> -name '*.yaml' -type f | wc -l, not ls -R. "
        "Output is capped at 50 KiB (the full text goes to truncated_path). A non-zero "
        "exit_code is a normal result; exit 141 in a pipeline (head closed the pipe) counts "
        "as success. "
        "Do not use it to read a file that read can open, or to fetch a web page (use "
        "fetch_url). "
        "On a deployed gateway the command runs as the unprivileged nobody account, with no "
        "secret in its environment, so $AGENT_ variables are empty and docker fails. Writes "
        "work in /tmp. It runs in the gateway, not in the sandbox: it has no /workspace, so it "
        "cannot see the files that write made there, and it is not for build or test work (use "
        "run_python, which holds Python and Node.js). "
        "Do not look for a way around this. "
        "Examples: bash(command=\"grep -rn 'def bash_executor' /app/src/\"), "
        "bash(command=\"find /app/config -name '*.yaml' -type f | wc -l\"), "
        'bash(command="curl -s http://es-read:9200/_cluster/health | jq .status").'
    ),
    category="system_dangerous",
    parameters=[
        ToolParameter(
            name="command",
            type="string",
            description="Shell command to run via /bin/bash (pipes and composition operators work)",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="timeout_seconds",
            type="integer",
            description=(
                f"Execution timeout in seconds (default {_DEFAULT_TIMEOUT}, max {_MAX_TIMEOUT})"
            ),
            required=False,
            default=_DEFAULT_TIMEOUT,
            json_schema=None,
        ),
    ],
    risk_level="high",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=True,
    requires_sandbox=False,
    timeout_seconds=_DEFAULT_TIMEOUT,
    error_codes=error_codes(BashError),
    max_result_tokens=16_000,
    truncation_next_action=(
        "Narrow the command (grep, head, a smaller path) and run it again. If truncated_path "
        "is a path, read the full output there with offset and limit."
    ),
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _has_top_level_pipe(command: str) -> bool:
    """Return True if the command contains a top-level pipe (``|``, not ``||``).

    Quote- and escape-aware: a ``|`` inside single quotes, double quotes, or
    preceded by a backslash is not a pipeline operator.  A ``||`` (logical OR)
    is not a pipe.  Mirrors the quote handling of the old segment splitter.

    Used to gate SIGPIPE (exit 141) leniency: exit 141 is only treated as benign
    when the command actually pipes, so a standalone ``exit 141`` or a
    non-pipeline command killed by SIGPIPE still reports failure (FRE-470).

    Args:
        command: Raw shell command string.

    Returns:
        True if a top-level single ``|`` appears outside quotes, else False.
    """
    in_single = False
    in_double = False
    i = 0
    n = len(command)

    while i < n:
        c = command[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
        elif in_double:
            if c == "\\" and i + 1 < n:
                i += 2
            else:
                if c == '"':
                    in_double = False
                i += 1
        elif c == "\\" and i + 1 < n:
            i += 2
        elif c == "'":
            in_single = True
            i += 1
        elif c == '"':
            in_double = True
            i += 1
        elif c == "|":
            if i + 1 < n and command[i + 1] == "|":
                # Logical OR, not a pipe.
                i += 2
            else:
                return True
        else:
            i += 1

    return False


def child_env() -> dict[str, str]:
    """Build the bash child's environment for a deployed gateway.

    Returns:
        Only the allowlisted variables from this process's environment, plus a ``HOME`` that the
        ``write`` tool cannot reach, and ``TMPDIR`` set to ``/tmp``.
    """
    env = {name: value for name, value in os.environ.items() if name in CHILD_ENV_NAMES}
    env["HOME"] = _CHILD_HOME
    env["TMPDIR"] = _CHILD_TMPDIR
    return env


def _credential_script_call(command: str) -> tuple[list[str], dict[str, str]] | None:
    """Return the argv and environment when ``command`` is one call of a reviewed script.

    The argv comes from the parsed words, so no shell reads the command. A pipe, a list, an
    assignment, an expansion or a redirection to a file gives ``None``. A plain command can also
    hold ``2>&1`` or a redirection to ``/dev/null``, and these have no effect here: the tool
    returns the output of both streams.

    Args:
        command: The raw command string.

    Returns:
        The argv and environment for the script's own account, or ``None``.
    """
    parsed = parse_bash(command)
    if parsed.refusal is not None or len(parsed.top_level) != 1:
        return None
    subcommand = parsed.top_level[0]
    words = subcommand.words
    if subcommand.refusal is not None or words is None or len(words) < 2 or words[0] != "python3":
        return None
    if _SPACES.sub(" ", subcommand.text) != _SPACES.sub(" ", command.strip()):
        return None  # a trailing ``&`` or ``;``, or a comment: not one plain call
    script = words[1].removeprefix(f"{_APP_DIR}/")
    return credential_script_spawn(script, words[2:])


def credential_script_env(script: str) -> dict[str, str] | None:
    """Return the environment of a reviewed credential script, or ``None`` for any other script.

    Only the names that the script reads, the locale names and a fixed ``PATH`` are taken from
    this process. Nothing else of the gateway's environment reaches the child.

    Args:
        script: The script path relative to the app directory, as a key of
            ``_SCRIPT_CREDENTIAL_NAMES``.

    Returns:
        The child environment, or ``None`` when the script is not a reviewed one.
    """
    names = _SCRIPT_CREDENTIAL_NAMES.get(script)
    if names is None:
        return None
    env = {
        name: value
        for name, value in os.environ.items()
        if name in names or name in _SCRIPT_CHILD_ENV_NAMES
    }
    env["PATH"] = _SCRIPT_CHILD_PATH
    return env


def credential_script_spawn(
    script: str, args: Sequence[str]
) -> tuple[list[str], dict[str, str]] | None:
    """Return the argv and environment that run a reviewed credential script as its own account.

    Args:
        script: The script path relative to the app directory.
        args: The arguments for the script. The caller has checked them.

    Returns:
        The argv (``setpriv`` to the script account, the interpreter, the script) and the
        environment, or ``None`` when the script is not a reviewed one.
    """
    env = credential_script_env(script)
    if env is None:
        return None
    # -I: no PYTHON* variable, and neither the script's directory nor the user's is on sys.path.
    return [*SCRIPT_SETPRIV_ARGV, sys.executable, "-I", f"{_APP_DIR}/{script}", *args], env


def _truncate_to_bytes(s: str, max_bytes: int) -> str:
    """Truncate a string to at most max_bytes when UTF-8 encoded.

    Args:
        s: Input string.
        max_bytes: Maximum byte length of the returned UTF-8 encoding.

    Returns:
        Possibly-shorter string that encodes to at most max_bytes bytes.
        If truncation splits a multi-byte character, the replacement character
        U+FFFD is used (via ``errors='replace'`` on decode).
    """
    encoded = s.encode("utf-8")
    if len(encoded) <= max_bytes:
        return s
    return encoded[:max_bytes].decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def bash_executor(
    command: str,
    timeout_seconds: int = _DEFAULT_TIMEOUT,
    *,
    ctx: TraceContext,
) -> dict[str, Any]:
    """Execute a shell command via ``/bin/bash`` with output capping.

    Guards fire in this order:
    1. Empty-command guard.
    2. Subprocess via ``/bin/bash -o pipefail -c <command>`` with timeout.
    3. Output cap (50 KiB; overflow written to scratch).

    Pipes (``|``), logical operators (``&&``, ``||``), separators (``;``),
    redirects, glob expansion, and env substitution all work because the
    command is passed to a real ``/bin/bash`` process as a single ``-c``
    argument — nothing is interpolated into the invocation string itself.

    The permission rules run in ``ToolExecutionLayer._check_permissions`` before this is
    called (ADR-0156 D8).

    Args:
        command: Shell command string to execute via ``/bin/bash -c``.
        timeout_seconds: Max seconds to wait for the process. Clamped to
            [1, 120]; defaults to 30.
        ctx: Trace context for structured logging.

    Returns:
        Dict with keys:
        - ``exit_code`` (int): Process return code (reflects ``pipefail`` semantics).
          A non-zero exit is a normal result: the tool ran the command.
        - ``stdout`` (str): Captured stdout (possibly truncated).
        - ``stderr`` (str): Captured stderr (possibly truncated).
        - ``command`` (str): Original command string.
        - ``truncated_path`` (str | None): Path to overflow file if output
          exceeded 50 KiB, else None.
        - ``note`` (str | None): Explanatory note when a benign SIGPIPE exit (141 in a
          pipeline, FRE-470) was reinterpreted as success, else None.

    Raises:
        BashError: ``empty_command``, ``timeout``, ``os_error``, or
            ``credential_isolation_unavailable`` (deployed gateway, not root).
    """
    trace_id = ctx.trace_id

    # ------------------------------------------------------------------
    # 2. Empty-command guard
    # ------------------------------------------------------------------
    if not command.strip():
        raise BashError(
            "empty_command",
            "The command is empty.",
            retryable=True,
            next_action="Call bash again with a command.",
        )

    # ------------------------------------------------------------------
    # 3. Clamp timeout
    # ------------------------------------------------------------------
    timeout_seconds = min(max(int(timeout_seconds), 1), _MAX_TIMEOUT)

    # ------------------------------------------------------------------
    # 3a. Credential isolation (FRE-1505, FRE-1732) — fail closed.
    # ------------------------------------------------------------------
    isolated = settings.deployment_profile != "local"
    if isolated and os.geteuid() != 0:
        log.error(
            "bash_credential_isolation_unavailable",
            trace_id=trace_id,
            euid=os.geteuid(),
        )
        raise BashError(
            "credential_isolation_unavailable",
            "bash on a deployed gateway must drop to an unprivileged account, "
            "which needs a root gateway; no command was run.",
            retryable=False,
            next_action="bash cannot run on this deployment. Use another tool.",
        )
    script_call = (
        _credential_script_call(command) if settings.deployment_profile == "cloud" else None
    )
    spawn_env = child_env() if isolated else None
    # setpriv, not the user/group/extra_groups kwargs: uvloop (the served loop)
    # rejects those kwargs even when they are None (FRE-1518).
    child_prefix = CHILD_SETPRIV_ARGV if isolated else ()
    # -o pipefail: exit code reflects the worst-failing pipe segment. The command string is
    # the sole -c argument, so it is never interpolated into the invocation.
    argv: Sequence[str] = (*child_prefix, "/bin/bash", "-o", "pipefail", "-c", command)
    cwd: str | None = None
    if script_call is not None:
        argv, spawn_env = script_call
        cwd = _APP_DIR

    log.info(
        "bash_started",
        trace_id=trace_id,
        command=command,
        timeout_seconds=timeout_seconds,
        credential_isolation=isolated,
        credential_script=script_call is not None,
    )

    # ------------------------------------------------------------------
    # 4. Execute. A shell command has real shell semantics: pipes and composition work.
    # ------------------------------------------------------------------
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=spawn_env,
            cwd=cwd,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(), timeout=float(timeout_seconds)
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning(
                "bash_timeout",
                trace_id=trace_id,
                command=command,
                timeout_seconds=timeout_seconds,
            )
            raise BashError(
                "timeout",
                f"The command did not finish within {timeout_seconds} seconds and was killed: "
                f"{command}",
                retryable=True,
                next_action=(
                    f"Narrow the command, or raise timeout_seconds (at most {_MAX_TIMEOUT})."
                ),
            ) from None
    except OSError as exc:
        log.error("bash_os_error", trace_id=trace_id, command=command, error=str(exc))
        raise BashError(
            "os_error",
            f"The shell could not start: {exc}",
            retryable=True,
            next_action="Call bash once more; if it fails again, tell the user.",
        ) from exc

    # ------------------------------------------------------------------
    # 6. Decode output
    # ------------------------------------------------------------------
    stdout_str = stdout_bytes.decode("utf-8", errors="replace")
    stderr_str = stderr_bytes.decode("utf-8", errors="replace")
    exit_code: int = proc.returncode if proc.returncode is not None else -1

    # ------------------------------------------------------------------
    # 6a. Benign-SIGPIPE reinterpretation (FRE-470).
    #     Exit 141 (128 + SIGPIPE 13) inside a pipeline means a downstream
    #     consumer closed the pipe early and killed the upstream producer —
    #     normal early-exit behavior, not a failure.  We gate on the command
    #     actually being a pipeline so a standalone `exit 141`, or a non-pipe
    #     command killed by SIGPIPE, still reports failure (no masking).
    # ------------------------------------------------------------------
    note: str | None = None
    if exit_code == _SIGPIPE_EXIT_CODE and _has_top_level_pipe(command):
        note = (
            "exit 141 (SIGPIPE): a downstream pipeline consumer closed the pipe "
            "early, killing the upstream producer; treated as success."
        )
    # ------------------------------------------------------------------
    # 7. Output cap (50 KiB combined)
    # ------------------------------------------------------------------
    combined = stdout_str + stderr_str
    truncated_path: str | None = None

    if len(combined.encode("utf-8")) > MAX_OUTPUT_BYTES:
        try:
            scratch = path_for_root_open(_OVERFLOW_ROOT) / trace_id
            numbers = [
                int(match.group(1))
                for existing in scratch.glob("bash_output_*.txt")
                if (match := _OVERFLOW_NAME.fullmatch(existing.name))
            ]
            overflow_file = scratch / f"bash_output_{max(numbers, default=-1) + 1}.txt"
            # This process is root, and the child can own this directory (FRE-1732), so a link
            # here must not choose which file root writes.
            created = missing_parts(overflow_file)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                fd = open_file_no_symlinks(overflow_file, flags, 0o644, make_parents=True)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(combined)
            finally:
                give_to_child(created, trace_id=trace_id)
            truncated_path = str(overflow_file)
            log.info(
                "bash_output_overflow",
                trace_id=trace_id,
                overflow_file=truncated_path,
                combined_len=len(combined),
            )
        except OSError as exc:
            log.warning("bash_overflow_write_error", trace_id=trace_id, error=str(exc))
            truncated_path = "<truncated: scratch write failed>"

        # Byte-aware truncation: cap each stream at half the total limit.
        half = MAX_OUTPUT_BYTES // 2
        stdout_str = _truncate_to_bytes(stdout_str, half)
        stderr_str = _truncate_to_bytes(stderr_str, half)

    log.info(
        "bash_completed",
        trace_id=trace_id,
        command=command,
        exit_code=exit_code,
        stdout_len=len(stdout_str),
        stderr_len=len(stderr_str),
        truncated=truncated_path is not None,
        sigpipe_success=note is not None,
    )

    return {
        "exit_code": exit_code,
        "stdout": stdout_str,
        "stderr": stderr_str,
        "command": command,
        "truncated_path": truncated_path,
        "note": note,
    }
