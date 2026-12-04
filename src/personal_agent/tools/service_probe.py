"""The ``probe_services`` tool: test Postgres, Elasticsearch, Neo4j and Redis (FRE-1803).

A helper has no ``bash`` tool, so it could not run the probe script of the ``service-health``
skill. This tool runs the same script, ``skills/service-health/scripts/probe_services.py all``,
and turns its lines into structured results. It copies none of the probe logic.

The child is started the way ``bash`` starts a reviewed credential script (FRE-1732): from a
fixed argument list with no shell, with only the four environment names that the script reads,
and, on ``cloud``, as the unprivileged ``seshat-scripts`` account through ``setpriv``. The
script does the probing and prints no password. This module removes any user information from
a line again before the model reads it.

Exit code 1 of the script means that a service failed. That is a normal result: the entry of
that service says ``ok: false``. A script that does not finish, does not start or ends with
another code is a tool error.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from personal_agent.config import settings
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition

log = get_logger(__name__)

ProbeServicesCode = Literal["timeout", "unavailable", "bad_output"]


class ProbeServicesError(ToolError[ProbeServicesCode]):
    """A ``probe_services`` failure: the script did not give a result (ADR-0156 D6.1)."""


_SERVICES = ("postgres", "elasticsearch", "neo4j", "redis")
_SCRIPT = "skills/service-health/scripts/probe_services.py"
# The checkout root, where ``skills/`` is (``/app`` in the image). Used on ``local`` only.
_ROOT = Path(__file__).resolve().parents[3]
# The worst case of the script is 8 waits of its own 5 s limit: psql runs for twice the limit, and
# each of the other three connects and then reads. The tool limit in tools.yaml is 60 s.
_TOTAL_TIMEOUT_S = 45.0
_LINE = re.compile(r"^(postgres|elasticsearch|neo4j|redis): (ok|FAIL)(?: (.*))?$")
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]*@")
_DETAIL_LIMIT = 200
_SECRET_NAMES = (
    "AGENT_DATABASE_URL",
    "AGENT_ELASTICSEARCH_URL",
    "AGENT_NEO4J_URI",
    "AGENT_EVENT_BUS_REDIS_URL",
)


@dataclass(frozen=True)
class _SpawnPlan:
    """What the child is started with."""

    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: str


def _not_reviewed() -> ProbeServicesError:
    """Build the error for a script that ``bash`` does not list as a credential script."""
    return ProbeServicesError(
        "unavailable",
        "The probe script is not a reviewed credential script, so it was not started.",
        retryable=False,
        next_action="The services cannot be probed from here. Say so; do not guess.",
    )


def _spawn_plan() -> _SpawnPlan:
    """Build the argv, environment and working directory of the probe child.

    Returns:
        On a deployed gateway (``cloud`` or ``eval``, the profiles where ``bash`` drops
        privileges): the same argv as ``bash`` builds for the script (``setpriv`` to the script
        account, the interpreter, the script, ``all``) and its four-name environment. On
        ``local``: the interpreter and the script of this checkout, with the same environment, and
        no account change, because no such account exists there.

    Raises:
        ProbeServicesError: ``unavailable`` when ``cloud`` needs the account change and the
            gateway is not root. Nothing is started.
    """
    # Imported here: the bash module pulls in the permission parser, and an import at the top of
    # this module closes a cycle through ``personal_agent.tools``.
    from personal_agent.tools.primitives.bash import (  # noqa: PLC0415
        credential_script_env,
        credential_script_spawn,
    )

    if settings.deployment_profile != "local":
        if os.geteuid() != 0:
            log.error("probe_services_isolation_unavailable", euid=os.geteuid())
            raise ProbeServicesError(
                "unavailable",
                "probe_services on a deployed gateway must drop to an unprivileged account, "
                "which needs a root gateway; the probe was not started.",
                retryable=False,
                next_action="The services cannot be probed from here. Say so; do not guess.",
            )
        spawn = credential_script_spawn(_SCRIPT, ["all"])
        if spawn is None:
            raise _not_reviewed()
        argv, env = spawn
        return _SpawnPlan(argv=tuple(argv), env=env, cwd="/app")
    script_env = credential_script_env(_SCRIPT)
    if script_env is None:
        raise _not_reviewed()
    root = _ROOT
    return _SpawnPlan(
        argv=(sys.executable, "-I", str(root / _SCRIPT), "all"), env=script_env, cwd=str(root)
    )


def _secrets() -> list[str]:
    """Return the passwords inside the four URLs that this process holds."""
    found: list[str] = []
    for name in _SECRET_NAMES:
        try:
            password = urlsplit(os.environ.get(name, "")).password
        except ValueError:
            continue
        if password:
            # The raw form is what a line can echo back. The decoded one is what the script cuts.
            found.extend({password, unquote(password)})
    return found


def _clean(text: str) -> str:
    """Return the first line of ``text``, without user information, cut to 200 characters.

    Args:
        text: A line of the script's output or error stream.

    Returns:
        The cleaned line. A ``scheme://user:pw@`` becomes ``scheme://***@``, and a password of
        one of the configured URLs becomes ``***`` wherever it stands.
    """
    line = (text.strip().splitlines() or [""])[0]
    line = _USERINFO.sub(r"\g<scheme>***@", line)
    for secret in _secrets():
        line = line.replace(secret, "***")
    return line[:_DETAIL_LIMIT]


def _parse(stdout: str) -> list[dict[str, object]]:
    """Turn the script's lines into one entry for each of the four services.

    Args:
        stdout: The script's output, one ``<service>: ok|FAIL <detail>`` line per service.

    Returns:
        Four entries in a fixed order. A service with no line is a failed entry.
    """
    seen: dict[str, tuple[bool, str]] = {}
    for raw in stdout.splitlines():
        match = _LINE.match(raw.strip())
        if match is not None:
            seen[match.group(1)] = (match.group(2) == "ok", _clean(match.group(3) or ""))
    return [
        {
            "name": name,
            "ok": seen[name][0] if name in seen else False,
            "detail": seen[name][1]
            if name in seen
            else "the probe printed no line for this service",
        }
        for name in _SERVICES
    ]


async def probe_services_executor(*, ctx: TraceContext) -> dict[str, object]:
    """Run the probe script for all four services and return one entry for each.

    Args:
        ctx: Trace context for logging.

    Returns:
        ``services``: four entries with ``name``, ``ok`` and ``detail``; and ``all_ok``. A failed
        service is an entry with ``ok`` false, not an error.

    Raises:
        ProbeServicesError: ``timeout`` when the script does not finish within the total limit
            (the child is killed), ``unavailable`` when it cannot start, ``bad_output`` when it
            ends with an exit code other than 0 or 1.
    """
    plan = _spawn_plan()
    started = time.monotonic()
    log.info(
        "probe_services_started",
        trace_id=ctx.trace_id,
        credential_isolation=settings.deployment_profile != "local",
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *plan.argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=plan.env,
            cwd=plan.cwd,
        )
    except OSError as exc:
        log.error("probe_services_os_error", trace_id=ctx.trace_id, error=_clean(str(exc)))
        raise ProbeServicesError(
            "unavailable",
            f"The probe script could not start: {_clean(str(exc))}",
            retryable=True,
            next_action="Call probe_services once more. If it fails again, say that the "
            "services could not be probed.",
        ) from exc
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=_TOTAL_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning(
            "probe_services_timeout", trace_id=ctx.trace_id, timeout_seconds=_TOTAL_TIMEOUT_S
        )
        raise ProbeServicesError(
            "timeout",
            f"The probe script did not finish within {_TOTAL_TIMEOUT_S:.0f} seconds and was "
            "killed. A service may hang instead of refusing the connection.",
            retryable=True,
            next_action="Call probe_services once more. If it times out again, report that "
            "the probe hangs; do not call a service healthy.",
        ) from None
    except asyncio.CancelledError:
        proc.kill()
        raise
    exit_code = proc.returncode if proc.returncode is not None else -1
    if exit_code not in (0, 1):
        stderr = _clean(stderr_bytes.decode("utf-8", errors="replace"))
        log.error("probe_services_failed", trace_id=ctx.trace_id, exit_code=exit_code)
        raise ProbeServicesError(
            "bad_output",
            f"The probe script ended with exit code {exit_code}"
            + (f": {stderr}" if stderr else "."),
            retryable=False,
            next_action="Do not retry. Say that the probe script failed, with the exit code.",
        )
    services = _parse(stdout_bytes.decode("utf-8", errors="replace"))
    failed = [str(s["name"]) for s in services if not s["ok"]]
    log.info(
        "probe_services_completed",
        trace_id=ctx.trace_id,
        failed_services=failed,
        exit_code=exit_code,
        elapsed_ms=round((time.monotonic() - started) * 1000),
    )
    return {"services": services, "all_ok": not failed}


probe_services_tool = ToolDefinition(
    name="probe_services",
    description=(
        "Test whether Postgres, Elasticsearch, Neo4j and Redis answer, with a real connection "
        "for each. "
        "It returns one entry for each of the four services, with name, ok and detail, and "
        "all_ok. "
        "A service that does not answer is an entry with ok false and the reason, and the other "
        "three entries are still there. "
        "Use it before you say that a database is healthy or down: a log search for a service "
        "name finds nothing, and a count of 0 from it proves nothing. "
        "It takes no parameter and changes nothing. "
        "Not for model-call timing, which `measure_model_latency` gives, or for the health monitor "
        "of the local model server, which `search_logs` reads. "
        "Example: probe_services()."
    ),
    category="read_only",
    parameters=[],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=60,
    error_codes=error_codes(ProbeServicesError),
    max_result_tokens=2_000,
    truncation_next_action="Call probe_services again.",
    skill_provided=True,
)
