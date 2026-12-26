"""The ``probe_services`` tool: test Postgres, Elasticsearch, Neo4j and Redis (FRE-1803).

A helper has no ``bash`` tool, so it could not run the probe script of the ``service-health``
skill. This tool runs the same script, ``skills/service-health/scripts/probe_services.py``, and
turns its line into a structured result. It copies none of the probe logic.

The tool starts four children at the same time, one for each service, so that a crash or a hang
of one probe cannot hide the other three. Each child is started the way ``bash`` starts a
reviewed credential script (FRE-1732): from a fixed argument list with no shell, with only the
five environment names that the script reads, in its own session, and, on a deployed gateway,
as the unprivileged ``seshat-scripts`` account through ``setpriv``. The script does the probing
and prints no password. This module removes user information from a line again before the model
reads it.

Each entry has a ``status``:

* ``ok`` or ``failed``: the line of the script says so (exit code 0 or 1), except for its three
  setup failures (a missing database URL, a missing ``psql``, a bad value), which are
  ``not_tested`` because the script never contacted the service;
* ``failed`` also when the child passes its time limit (it is killed with its process group);
* ``not_tested``: the child crashed, ended with another exit code, printed no line for its
  service, or could not start. The detail is the last line of its error stream.

The tool raises an error only when no service could be tested at all.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

from pydantic import SecretStr

from personal_agent.config import settings
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition

log = get_logger(__name__)

ProbeServicesCode = Literal["unavailable", "bad_output"]


class ProbeServicesError(ToolError[ProbeServicesCode]):
    """A ``probe_services`` failure: no service could be tested (ADR-0156 D6.1)."""


_SERVICES = ("postgres", "elasticsearch", "neo4j", "redis")
_SCRIPT = "skills/service-health/scripts/probe_services.py"
# The checkout root, where ``skills/`` is (``/app`` in the image). Used on ``local`` only.
_ROOT = Path(__file__).resolve().parents[3]
# The worst case of the script for one service is 10 s: psql runs for twice its 5 s limit, and each
# of the others connects, then reads. The four children run at the same time.
_CHILD_TIMEOUT_S = 15.0
_LINE = re.compile(r"^(postgres|elasticsearch|neo4j|redis): (ok|FAIL)(?: (.*))?$")
# Up to the last ``@`` before the host: a password can hold a raw ``@``.
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s]*@")
_DETAIL_LIMIT = 200
# The names that the script reads, and the setting that holds each one on ``local``.
# ``AGENT_EVENT_BUS_REDIS_PASSWORD`` (FRE-1915) is a password on its own, not part of a URL.
_PASSWORD_NAMES = frozenset({"AGENT_EVENT_BUS_REDIS_PASSWORD"})
_SETTING_FOR_NAME = {
    "AGENT_DATABASE_URL": "database_url",
    "AGENT_ELASTICSEARCH_URL": "elasticsearch_url",
    "AGENT_NEO4J_URI": "neo4j_uri",
    "AGENT_EVENT_BUS_REDIS_URL": "event_bus_redis_url",
    "AGENT_EVENT_BUS_REDIS_PASSWORD": "event_bus_redis_password",
}
# The script prints ``FAIL`` also when it never contacted the service. These three texts (the start
# of the detail) are such setup failures: the entry is ``not_tested``, not ``failed``. A test runs
# the real script into each of them, so that a changed text fails there.
_SETUP_FAILURES = re.compile(
    r"^(?:AGENT_DATABASE_URL is not set|psql is not installed|unexpected \w+: check the environment)"
)
# The script adds advice for a shell ("no pipe or &&"). A helper has no shell, so the tool keeps
# the first sentence only.
_FIRST_SENTENCE = re.compile(r"^(AGENT_DATABASE_URL is not set in this environment)\..*$")


@dataclass(frozen=True)
class _SpawnPlan:
    """What one child is started with."""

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


def _spawn_plan(service: str, *, trace_id: str) -> _SpawnPlan:
    """Build the argv, environment and working directory of the child for one service.

    Args:
        service: One of the four service names. It is the only argument of the script.
        trace_id: Trace identifier, for logging.

    Returns:
        On a deployed gateway (``cloud`` or ``eval``, the profiles where ``bash`` drops
        privileges): the same argv as ``bash`` builds for the script (``setpriv`` to the script
        account, the interpreter, the script, the service) and its five-name environment. On
        ``local``: the interpreter and the script of this checkout, with the same environment but
        the ``PATH`` of this process, and no account change, because no such account exists there.

    Raises:
        ProbeServicesError: ``unavailable`` when a deployed gateway needs the account change and
            is not root. Nothing is started.
    """
    # Imported here: the bash module pulls in the permission parser, and an import at the top of
    # this module closes a cycle through ``personal_agent.tools``.
    from personal_agent.tools.primitives.bash import (  # noqa: PLC0415
        credential_script_env,
        credential_script_spawn,
    )

    if settings.deployment_profile != "local":
        if os.geteuid() != 0:
            log.error("probe_services_isolation_unavailable", trace_id=trace_id, euid=os.geteuid())
            raise ProbeServicesError(
                "unavailable",
                "probe_services on a deployed gateway must drop to an unprivileged account, "
                "which needs a root gateway; the probe was not started.",
                retryable=False,
                next_action="The services cannot be probed from here. Say so; do not guess.",
            )
        spawn = credential_script_spawn(_SCRIPT, [service])
        if spawn is None:
            raise _not_reviewed()
        argv, env = spawn
        return _SpawnPlan(argv=tuple(argv), env=env, cwd="/app")
    script_env = credential_script_env(_SCRIPT)
    if script_env is None:
        raise _not_reviewed()
    # The fixed container PATH would hide a psql that is installed elsewhere on a local machine.
    script_env["PATH"] = os.environ.get("PATH", script_env["PATH"])
    # A dev run with default settings tests the services that the app uses: a name that the
    # process lacks comes from the app settings. Deployed profiles never do this.
    for name in _SETTING_FOR_NAME:
        if not script_env.get(name) and (value := _configured(name)):
            script_env[name] = value
    return _SpawnPlan(
        argv=(sys.executable, "-I", str(_ROOT / _SCRIPT), service),
        env=script_env,
        cwd=str(_ROOT),
    )


def _configured(name: str) -> str:
    """Return the value that the child of this process gets for one of the five names.

    Args:
        name: One of the keys of ``_SETTING_FOR_NAME``.

    Returns:
        The process environment value. On ``local`` only, a missing name takes the value of the
        app setting. Elsewhere a missing name stays empty.
    """
    value = os.environ.get(name, "")
    if not value and settings.deployment_profile == "local":
        configured = getattr(settings, _SETTING_FOR_NAME[name], "")
        # A SecretStr prints as ``**********``, so the value is read on purpose (FRE-1915).
        if isinstance(configured, SecretStr):
            return configured.get_secret_value()
        return str(configured or "")
    return value


def _secrets() -> list[str]:
    """Return the passwords that the child of this process gets, inside a URL or on their own."""
    found: list[str] = []
    for name in _SETTING_FOR_NAME:
        if name in _PASSWORD_NAMES:
            if own := _configured(name):
                found.extend({own, quote(own, safe="")})
            continue
        try:
            password = urlsplit(_configured(name)).password
        except ValueError:
            continue
        if password:
            # The raw form is what a line can echo back. The decoded one is what the script cuts.
            found.extend({password, unquote(password)})
    return found


def _clean(text: str, *, last: bool = False) -> str:
    """Return one line of ``text``, without user information, cut to 200 characters.

    Args:
        text: A line of the script's output or error stream.
        last: Take the last non-empty line (the line of a traceback that names the error)
            instead of the first.

    Returns:
        The cleaned line. A password of one of the configured URLs becomes ``***`` first. Then
        ``scheme://user:pw@`` becomes ``scheme://***@``, up to the last ``@`` before the host.
    """
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    line = (lines[-1] if last else lines[0]) if lines else ""
    for secret in sorted(_secrets(), key=len, reverse=True):
        line = line.replace(secret, "***")
    line = _USERINFO.sub(r"\g<scheme>***@", line)
    return line[:_DETAIL_LIMIT]


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the child and every process in its group (it is its own session leader)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _entry(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


async def _probe_one(service: str, plan: _SpawnPlan, trace_id: str) -> tuple[dict[str, str], bool]:
    """Run the child for one service.

    Args:
        service: The service name.
        plan: What the child is started with.
        trace_id: Trace identifier, for logging.

    Returns:
        The entry of the service, and whether a child was started.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *plan.argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=plan.env,
            cwd=plan.cwd,
            start_new_session=True,
        )
    except OSError as exc:
        log.error("probe_services_os_error", trace_id=trace_id, service=service)
        return _entry(
            service, "not_tested", f"the probe could not start: {_clean(str(exc))}"
        ), False
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=_CHILD_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        _kill_group(proc)
        await proc.wait()
        log.warning("probe_services_timeout", trace_id=trace_id, service=service)
        return (
            _entry(
                service,
                "failed",
                f"no answer within {_CHILD_TIMEOUT_S:.0f} seconds, so the probe was stopped",
            ),
            True,
        )
    except asyncio.CancelledError:
        _kill_group(proc)
        raise
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    exit_code = proc.returncode if proc.returncode is not None else -1
    if exit_code in (0, 1):
        for raw in stdout.splitlines():
            match = _LINE.match(raw.strip())
            if match is not None and match.group(1) == service:
                detail = _clean(match.group(3) or "")
                if match.group(2) == "ok":
                    return _entry(service, "ok", detail), True
                if _SETUP_FAILURES.match(detail):
                    detail = _FIRST_SENTENCE.sub(r"\1", detail)
                    return _entry(service, "not_tested", detail), True
                return _entry(service, "failed", detail), True
    stderr = _clean(stderr_bytes.decode("utf-8", errors="replace"), last=True)
    log.error(
        "probe_services_child_failed", trace_id=trace_id, service=service, exit_code=exit_code
    )
    detail = f"the probe ended with exit code {exit_code} and no result line"
    return _entry(service, "not_tested", f"{detail}: {stderr}" if stderr else detail), True


async def probe_services_executor(*, ctx: TraceContext) -> dict[str, object]:
    """Probe the four services, one child each, at the same time.

    Args:
        ctx: Trace context for logging.

    Returns:
        ``services``: four entries with ``name``, ``status`` (``ok``, ``failed`` or
        ``not_tested``) and ``detail``; and ``all_ok``, true only when all four are ``ok``. A
        failed or untested service is an entry, not an error.

    Raises:
        ProbeServicesError: ``unavailable`` when no child could start, ``bad_output`` when no
            service could be tested (all four are ``not_tested``).
    """
    plans = {name: _spawn_plan(name, trace_id=ctx.trace_id) for name in _SERVICES}
    started = time.monotonic()
    log.info(
        "probe_services_started",
        trace_id=ctx.trace_id,
        credential_isolation=settings.deployment_profile != "local",
    )
    results = await asyncio.gather(
        *(_probe_one(name, plans[name], ctx.trace_id) for name in _SERVICES)
    )
    services = [entry for entry, _ in results]
    if not any(was_started for _, was_started in results):
        raise ProbeServicesError(
            "unavailable",
            f"No probe could start. {services[0]['detail']}",
            retryable=True,
            next_action="Call probe_services once more. If it fails again, say that the "
            "services could not be probed.",
        )
    if all(s["status"] == "not_tested" for s in services):
        raise ProbeServicesError(
            "bad_output",
            f"No service could be tested: every probe ended without a result. {services[0]['detail']}",
            retryable=False,
            next_action="Do not retry. Say that the probe script failed and give the last "
            "error line above; do not call a service healthy.",
        )
    log.info(
        "probe_services_completed",
        trace_id=ctx.trace_id,
        failed_services=[s["name"] for s in services if s["status"] == "failed"],
        not_tested_services=[s["name"] for s in services if s["status"] == "not_tested"],
        elapsed_ms=round((time.monotonic() - started) * 1000),
    )
    return {"services": services, "all_ok": all(s["status"] == "ok" for s in services)}


probe_services_tool = ToolDefinition(
    name="probe_services",
    closed_to_other_users=True,  # FRE-2007: it reaches text of other users
    description=(
        "Test whether Postgres, Elasticsearch, Neo4j and Redis answer, with a real connection "
        "for each. "
        "It returns one entry for each of the four services, with name, status and detail, and "
        "all_ok. "
        "The status is ok, failed (the service does not answer, or no answer came in time) or "
        "not_tested (the probe could not run: the detail says why, and it says nothing about the "
        "service). "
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
    timeout_seconds=30,
    error_codes=error_codes(ProbeServicesError),
    max_result_tokens=2_000,
    truncation_next_action="Call probe_services again.",
    skill_provided=True,
)
