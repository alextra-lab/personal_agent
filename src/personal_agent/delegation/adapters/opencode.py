"""The OpenCode adapter: drives ``opencode serve`` in a job's agent container (ADR-0159 D2.2, D2.3).

The gateway is not on ``dev-agent``, so every request goes through the broker's control relay
(``<control_url>/relay/<job_id>/...``, ADR-0159 D4.3). The relay takes its target from the job id
alone and forwards the ``Authorization`` header, which carries the job's OpenCode server password.

The adapter follows the OpenCode 2.6.6 HTTP API (FRE-1934; first observed on 2.2.5 on 2026-11-07 in a
no-network container, observed again on 2.6.6 on 2026-12-22):

- ``GET /api/event`` is a server-sent event stream. Each ``data:`` line is ``{id, type, data}``.
  Events of a session carry ``data.sessionID``.
- ``POST /api/session`` with ``{title, model: {id, providerID}}`` creates the session.
- ``POST /api/session/{id}/prompt`` with ``{text}`` starts the work.
- A run ends with ``session.execution.succeeded``, ``.failed`` or ``.interrupted``.
- ``POST /api/session/{id}/interrupt`` stops a run. ``GET /api/session/active`` lists running
  sessions.

Observed on 2026-12-06 with a fake provider (FRE-1826, ADR-0159 A1.11) and again on 2.6.6:

- A refusal with HTTP 403 (or 402) ends the run at once: ``session.step.failed``, then
  ``session.execution.failed``. OpenCode retries a 429, a 5xx and a network error
  (``session.retry.scheduled``) and never ends the run. So the broker refuses a paused token
  with a 403 and keeps ``cap_busy`` a 429.
- After any end event, and after an interrupt, the same session takes a new prompt and continues
  with its history. :meth:`OpenCodeAdapter.resume` sends it.

Since 2.3.1 a shell command that outlives its ``timeout`` moves to the background. When the job
ends, OpenCode wakes the session with a synthetic message and runs it again, so a second
``session.execution.succeeded`` comes some time after the first (FRE-1934; upstream PR 64262). The
adapter ends a run at the first end event after OpenCode delivered *its* prompt: the answer to
``POST /api/session/{id}/prompt`` carries the id of the inbox message, and ``session.inbox.delivered``
names it. An end event before that belongs to an earlier run (for example a wake-up run that is
still going when :meth:`OpenCodeAdapter.resume` sends its prompt) and does not end this one. The
adapter does not wait for a background job, and it never reports a second end for one run.

The adapter subscribes to the stream before it creates the session or posts a prompt, so it
misses no event.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse
from uuid import UUID

import httpx
import structlog

from personal_agent.delegation.protocols import DelegationOutcome, DelegationPackage
from personal_agent.dev_broker.relay import SECRET_HEADER
from personal_agent.security import DomainGuard, GuardMode, create_guarded_http_client
from personal_agent.telemetry.trace import TraceContext

log = structlog.get_logger(__name__)

#: The provider id of the broker route in the agent image's ``opencode.json``.
PROVIDER_ID = "seshat"
#: The end events of a run, and whether each one is a success.
END_EVENTS: dict[str, bool] = {
    "session.execution.succeeded": True,
    "session.execution.failed": False,
    "session.execution.interrupted": False,
}

ProgressCallback = Callable[[str], Awaitable[None]]
#: Called when a shell action ends, with its command line and its exit code (``None`` when the tool
#: failed before it had one). The callee must not log or store the command (FRE-1831).
ShellCallback = Callable[[str, int | None], Awaitable[None]]

#: The tool names of a shell action. OpenCode 2.x runs a call to ``bash`` as ``shell``.
_SHELL_TOOLS = frozenset({"shell", "bash"})
#: The most characters of a command that the adapter keeps for the callback.
_MAX_COMMAND_CHARS = 8192

#: The form of an OpenCode session id (``ses_`` and an alphanumeric suffix, observed in 2.2.5 and 2.6.6).
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{1,128}")


def opencode_client(
    *, control_url: str, job_id: UUID, control_secret: str, server_password: str
) -> httpx.AsyncClient:
    """Build the client that reaches one job's OpenCode server through the relay (ADR-0132 D2).

    Its egress guard allows the broker's control host only. It ignores proxy variables and never
    follows a redirect. The read timeout is unlimited because the event stream is long-lived: the
    adapter bounds every call with its own deadline.

    Args:
        control_url: The broker's control API, for example ``http://dev-broker:8701``.
        job_id: The job. The relay forwards to this job's container only.
        control_secret: The relay's secret.
        server_password: The job's OpenCode server password (Basic auth, user ``opencode``).

    Returns:
        The client. The caller closes it.
    """
    host = urlparse(control_url).hostname or ""
    basic = base64.b64encode(f"opencode:{server_password}".encode()).decode()
    return create_guarded_http_client(
        guard=DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset({host})),
        base_url=f"{control_url.rstrip('/')}/relay/{job_id}",
        headers={SECRET_HEADER: control_secret, "Authorization": f"Basic {basic}"},
        timeout=httpx.Timeout(connect=5.0, read=None, write=30.0, pool=5.0),
        trust_env=False,
        follow_redirects=False,
    )


@dataclass
class _ToolCall:
    """A tool call in flight: its tool, and the command when it is a shell call."""

    name: str
    command: str | None = None


@dataclass
class _Run:
    """What the adapter saw of one run (one prompt, until its end event)."""

    session_id: str | None = None
    #: The text still to post once the stream is open. ``None`` after the prompt went out.
    pending_prompt: str | None = None
    steps: int = 0
    last_text: str = ""
    ended: bool | None = None
    #: The inbox id that OpenCode gave the prompt of this run (``None`` when the answer had none).
    inbox_id: str | None = None
    #: Whether OpenCode delivered the prompt to an execution. Only then does an end event end the run.
    delivered: bool = True
    #: The tool calls that started and have not ended, by call id (FRE-1831).
    tools: dict[str, _ToolCall] = field(default_factory=dict)


class _StreamEnded(Exception):
    """The event stream closed before the run ended."""


class _NotReady(Exception):
    """The OpenCode server did not answer within the readiness time."""


class OpenCodeAdapter:
    """Implements ``DelegationExecutorProtocol`` for OpenCode 2.x (ADR-0159 D2.2)."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        model_id: str,
        on_progress: ProgressCallback | None = None,
        on_shell: ShellCallback | None = None,
        ready_timeout_seconds: float = 90.0,
        poll_seconds: float = 1.0,
        reconnects: int = 3,
    ) -> None:
        """Create the adapter for one job.

        Args:
            client: The job's client (:func:`opencode_client`).
            model_id: The catalog key of the job's model (a model of ``opencode.json``).
            on_progress: Called with a short step description, for example ``tool shell``.
            on_shell: Called when a shell action ends, with its command and exit code. A callback
                that raises never ends the run.
            ready_timeout_seconds: How long to wait for the server after the container start.
            poll_seconds: The interval of the readiness and activity polls.
            reconnects: How often a dropped event stream is reopened.
        """
        self._client = client
        self._model_id = model_id
        self._on_progress = on_progress
        self._on_shell = on_shell
        self._ready_timeout = ready_timeout_seconds
        self._poll = poll_seconds
        self._reconnects = reconnects
        #: The job's session. It lives as long as the adapter, so a later prompt continues it.
        self._session_id: str | None = None
        self._task_id = ""

    def available(self) -> bool:
        """Return whether the client carries the relay secret. No I/O.

        Returns:
            ``True`` when the relay secret header is set.
        """
        return bool(self._client.headers.get(SECRET_HEADER))

    async def delegate(
        self, package: DelegationPackage, timeout: float, trace_ctx: TraceContext
    ) -> DelegationOutcome:
        """Run the package's task as one OpenCode session, until it ends or ``timeout`` passes.

        The session stays open after the run, so :meth:`resume` can send it a second prompt.

        Args:
            package: The task. ``task_description`` is the prompt.
            timeout: The most seconds to wait. At the deadline the run is interrupted.
            trace_ctx: The job's trace.

        Returns:
            The outcome. ``what_was_missing`` names why a run did not succeed: ``timed_out``,
            ``failed``, ``interrupted``, ``end_event_missed``, ``server_not_ready`` or an error type. Never raises.
        """
        run = _Run(pending_prompt=package.task_description)
        return await self._execute(package.task_id, run, timeout, trace_ctx, package=package)

    async def resume(self, text: str, timeout: float, trace_ctx: TraceContext) -> DelegationOutcome:
        """Send the job's session one more prompt, and follow the run until it ends (A1.7).

        The supervisor calls it after the owner extends the budget. The session keeps its history.

        Args:
            text: The prompt, for example "continue the task".
            timeout: The most seconds to wait. At the deadline the run is interrupted.
            trace_ctx: The job's trace.

        Returns:
            The outcome, as :meth:`delegate`. ``what_was_missing`` is ``no_session`` when no
            :meth:`delegate` started a session. Never raises.
        """
        if self._session_id is None:
            return DelegationOutcome(
                task_id="",
                success=False,
                rounds_needed=0,
                what_worked="",
                what_was_missing="no_session",
                duration_minutes=0.0,
            )
        run = _Run(session_id=self._session_id, pending_prompt=text)
        return await self._execute(self._task_id, run, timeout, trace_ctx, package=None)

    async def interrupt(self, trace_ctx: TraceContext) -> None:
        """Interrupt the session's run. The run then ends with an interrupted end event.

        Args:
            trace_ctx: The job's trace.
        """
        await self._interrupt(_Run(session_id=self._session_id), trace_ctx)

    async def _execute(
        self,
        task_id: str,
        run: _Run,
        timeout: float,
        trace_ctx: TraceContext,
        *,
        package: DelegationPackage | None,
    ) -> DelegationOutcome:
        started = time.monotonic()
        reason = ""
        self._task_id = task_id
        try:
            async with asyncio.timeout(timeout):
                await self._wait_ready()
                reason = await self._run(package, run, trace_ctx)
        except TimeoutError:
            reason = "timed_out"
            await self._interrupt(run, trace_ctx)
        except _NotReady:
            reason = "server_not_ready"
        except Exception as exc:  # noqa: BLE001 — the protocol never raises; the outcome says why
            reason = f"error: {type(exc).__name__}: {exc}"
            log.warning(
                "opencode_run_error",
                task_id=task_id,
                trace_id=trace_ctx.trace_id,
                error_type=type(exc).__name__,
            )
        success = run.ended is True
        log.info(
            "opencode_run_ended",
            task_id=task_id,
            trace_id=trace_ctx.trace_id,
            session_id=run.session_id,
            success=success,
            reason=reason,
            steps=run.steps,
        )
        return DelegationOutcome(
            task_id=task_id,
            success=success,
            rounds_needed=run.steps,
            what_worked=run.last_text,
            what_was_missing="" if success else reason,
            duration_minutes=(time.monotonic() - started) / 60.0,
        )

    async def _wait_ready(self) -> None:
        deadline = time.monotonic() + self._ready_timeout
        while True:
            try:
                answer = await self._client.get("/api/session/active")
                if answer.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            if time.monotonic() >= deadline:
                raise _NotReady("the OpenCode server did not answer")
            await asyncio.sleep(self._poll)

    async def _run(
        self, package: DelegationPackage | None, run: _Run, trace_ctx: TraceContext
    ) -> str:
        for attempt in range(self._reconnects + 1):
            async with self._client.stream("GET", "/api/event") as stream:
                stream.raise_for_status()
                if run.session_id is None:
                    assert package is not None
                    run.session_id = await self._create_session(package)
                    # At once, so an interrupt that comes during the run finds the session.
                    self._session_id = run.session_id
                if run.pending_prompt is not None:
                    run.inbox_id = await self._post_prompt(run.session_id, run.pending_prompt)
                    run.delivered = run.inbox_id is None
                    run.pending_prompt = None
                    log.info(
                        "opencode_session_prompted",
                        task_id=self._task_id,
                        trace_id=trace_ctx.trace_id,
                        session_id=run.session_id,
                    )
                elif not await self._is_active(run.session_id):
                    # The run ended while the stream was down. Its end event is lost.
                    return "end_event_missed"
                else:
                    # The stream was down for a while: the delivery event may be lost.
                    run.delivered = True
                try:
                    return await self._follow(_events(stream), run)
                except _StreamEnded, httpx.TransportError:
                    log.warning(
                        "opencode_event_stream_dropped",
                        task_id=self._task_id,
                        trace_id=trace_ctx.trace_id,
                        attempt=attempt,
                    )
        raise _StreamEnded("the event stream dropped too often")

    async def _create_session(self, package: DelegationPackage) -> str:
        created = await self._client.post(
            "/api/session",
            json={
                "title": f"job {package.task_id}",
                "model": {"id": self._model_id, "providerID": PROVIDER_ID},
            },
        )
        created.raise_for_status()
        session_id = str(created.json()["data"]["id"])
        if not _SESSION_ID.fullmatch(session_id):
            # The id comes from the untrusted container. It goes into a request path, so a value
            # such as "../../<other job>" must never reach the relay (security review, FRE-1684).
            raise ValueError("OpenCode returned a session id outside the expected form")
        return session_id

    async def _post_prompt(self, session_id: str, text: str) -> str | None:
        """Post the prompt and return the inbox id that OpenCode gave it, or ``None`` without one."""
        prompted = await self._client.post(f"/api/session/{session_id}/prompt", json={"text": text})
        prompted.raise_for_status()
        try:
            inbox_id = prompted.json()["data"]["id"]
        except ValueError, KeyError, TypeError:
            return None
        return inbox_id if isinstance(inbox_id, str) and inbox_id else None

    async def _is_active(self, session_id: str) -> bool:
        answer = await self._client.get("/api/session/active")
        answer.raise_for_status()
        return session_id in answer.json().get("data", {})

    async def _follow(self, events: AsyncIterator[dict[str, object]], run: _Run) -> str:
        async for event in events:
            kind = str(event.get("type", ""))
            data = event.get("data") or {}
            if not isinstance(data, dict) or data.get("sessionID") != run.session_id:
                continue
            if kind == "session.step.started":
                run.steps += 1
                await self._progress(f"step {run.steps}")
            elif kind == "session.tool.input.started":
                await self._progress(f"tool {data.get('name', '?')}")
                run.tools[str(data.get("id", ""))] = _ToolCall(str(data.get("name", "")))
            elif kind == "session.tool.called":
                self._note_command(run, data)
            elif kind in ("session.tool.success", "session.tool.failed"):
                await self._shell_ended(run, data, ok=kind == "session.tool.success")
            elif kind == "session.text.ended":
                run.last_text = str(data.get("text", ""))
            elif kind == "session.inbox.delivered":
                if data.get("inboxID") == run.inbox_id:
                    run.delivered = True
            elif kind in END_EVENTS and run.delivered:
                run.ended = END_EVENTS[kind]
                return "" if run.ended else kind.rsplit(".", 1)[1]
        raise _StreamEnded("the event stream closed")

    @staticmethod
    def _note_command(run: _Run, data: dict[str, object]) -> None:
        """Keep the command of a shell call until the call ends. Nothing else is kept."""
        call = run.tools.get(str(data.get("id", "")))
        tool_input = data.get("input")
        if call is None or call.name not in _SHELL_TOOLS or not isinstance(tool_input, dict):
            return
        command = tool_input.get("command")
        if isinstance(command, str):
            call.command = command[:_MAX_COMMAND_CHARS]

    async def _shell_ended(self, run: _Run, data: dict[str, object], *, ok: bool) -> None:
        """Hand an ended shell action to the callback. A failing callback is logged and dropped."""
        call = run.tools.pop(str(data.get("id", "")), None)
        if call is None or call.command is None or self._on_shell is None:
            return
        exit_code: int | None = None
        metadata = data.get("metadata")
        if ok and isinstance(metadata, dict):
            value = metadata.get("exit")
            if isinstance(value, int) and not isinstance(value, bool):
                exit_code = value
        try:
            await self._on_shell(call.command, exit_code)
        except Exception as exc:  # noqa: BLE001 — telemetry never ends a run
            log.warning(
                "opencode_shell_callback_failed",
                task_id=self._task_id,
                error_type=type(exc).__name__,
            )

    async def _progress(self, step: str) -> None:
        if self._on_progress is not None:
            await self._on_progress(step)

    async def _interrupt(self, run: _Run, trace_ctx: TraceContext) -> None:
        if run.session_id is None:
            return
        try:
            await asyncio.wait_for(
                self._client.post(f"/api/session/{run.session_id}/interrupt"), timeout=10
            )
        except (TimeoutError, httpx.HTTPError) as exc:
            log.warning(
                "opencode_interrupt_failed",
                session_id=run.session_id,
                trace_id=trace_ctx.trace_id,
                error_type=type(exc).__name__,
            )


async def _events(stream: httpx.Response) -> AsyncIterator[dict[str, object]]:
    """Yield the JSON events of a server-sent event stream. Comments and other fields are skipped."""
    async for line in stream.aiter_lines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event
