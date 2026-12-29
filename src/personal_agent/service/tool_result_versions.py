"""The background writer of the short versions of large tool results (FRE-1993).

With ``conversation_short_versions`` on, a task starts after :func:`save_turn_exchange
<personal_agent.service.session_exchanges.save_turn_exchange>` stored a turn. It reads its work
from the table (``pending_results``), and asks the local model for one short version at a time.

Rules:

* **Local only.** The writer runs when the primary of the turn is a local deployment. A paid
  primary gets no writer call, and no client is built for it.
* **The reader is the role ``sub_agent``.** The writer uses the deployment of that role, in its
  ``worker`` mode (thinking off), and no new role (FRE-2028). When the role binds ``inherit``, that
  is the primary of the turn. When the role binds a deployment, the writer uses it, so a slow
  primary does not read long pages after the answer. That deployment must be local too, or the
  writer starts nothing.
* **Background priority.** The call has the rank ``BACKGROUND``. A call to the local server does not
  pass the cost gate: ``LiteLLMClient.respond`` returns into its local path before the gate (ADR-0141
  D1), so the budget lane of the client is not used. The client takes the ``main_inference`` lane.
* **A new turn cancels it.** :func:`cancel_version_writer` runs at the start of every turn. The
  call that runs stops and the work stays in the table.
* **No state.** No queue and no counter. The next run lists the work again from the table.
* **The write has a guard.** ``SessionRepository.add_short_version`` stores a version only for a
  result that is not marked and has no version.
* **No database session during a model call.** Each read and each write opens its own session.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import structlog

from personal_agent.config import settings
from personal_agent.config.model_loader import resolve_active_deployment
from personal_agent.llm_client.priority import InferencePriority
from personal_agent.llm_client.types import ModelRole
from personal_agent.orchestrator.result_versions import (
    MAX_OUTPUT_TOKENS,
    VersionReply,
    plan_versions,
    write_versions,
)
from personal_agent.orchestrator.session_history import PendingResult
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.repositories.session_repository import SessionRepository
from personal_agent.telemetry.trace import SystemTraceContext

log = structlog.get_logger(__name__)

#: The longest wait for a slot of the model server. A new turn cancels the task before this.
_SLOT_WAIT_SECONDS = 120.0
#: The wall-clock bound of one call: a prefill of a large result and 2,000 tokens of output.
_CALL_TIMEOUT_SECONDS = 300.0

#: How long the task waits for the answer row of its turn, and how often it looks.
_ANSWER_WAIT_SECONDS = 60.0
_ANSWER_POLL_SECONDS = 0.5

#: The running writer. One at a time, and a strong reference so that the task is not collected.
_task: asyncio.Task[None] | None = None
#: The trace of the turn that the running writer belongs to.
_task_trace_id: str | None = None


def running_version_writer(trace_id: str) -> asyncio.Task[None] | None:
    """Return the writer that was started for a turn, while it runs (FRE-2033).

    Args:
        trace_id: The trace of the turn.

    Returns:
        The task, or ``None`` when no writer runs for this turn: the switches are off, the primary
        or the reader is paid, a later turn replaced it, or it ended. A caller that waits for it
        must not cancel it.
    """
    task = _task
    if task is None or task.done() or _task_trace_id != trace_id:
        return None
    return task


def versions_enabled() -> bool:
    """Tell whether the short versions are on: both switches, so the table holds the exchanges."""
    return settings.conversation_keep_tool_results and settings.conversation_short_versions


def cancel_version_writer() -> bool:
    """Cancel the running writer, if any. Call it at the start of every turn.

    The call that runs stops, so the turn does not wait for a slot of the model server. The
    version that was in progress is not stored, and its result stays without a version in the
    table.

    Returns:
        True when a writer was running.
    """
    global _task
    task, _task = _task, None
    if task is None or task.done():
        return False
    task.cancel()
    return True


def schedule_version_writer(session_id: UUID, trace_id: str) -> None:
    """Start the writer for a session, when the switches are on and the primary is local.

    Both entries of a turn call this at their end, after the exchange is stored and the answer
    row is stored or on its way. The task waits for the row of ``trace_id`` before it plans, so the
    plan sees the turn that just ended. The deployments are resolved here, inside the turn, where
    the per-turn selection is live. The primary gates the start, and the deployment of the role
    ``sub_agent`` does the work. A paid primary or a paid reader starts nothing. A fault is logged
    and never reaches the turn.

    Args:
        session_id: The session whose results get versions.
        trace_id: The trace of the turn that just ended.
    """
    global _task, _task_trace_id
    if not versions_enabled():
        return
    try:
        primary = resolve_active_deployment("primary")
        if primary is None or not primary.is_local:
            return
        reader = resolve_active_deployment("sub_agent")
        if reader is None or not reader.is_local:
            return
        cancel_version_writer()
        _task = asyncio.create_task(_run(session_id, reader.deployment_key, trace_id))
        _task_trace_id = trace_id
    except Exception as exc:  # noqa: BLE001 - the writer is an extra, the turn goes on
        log.warning(
            "short_version_writer_not_started",
            trace_id=trace_id,
            session_id=str(session_id),
            error_type=type(exc).__name__,
        )


async def _read(session_id: UUID) -> tuple[list[dict[str, Any]], list[Any]]:
    """Read the rows and the exchanges of the session. The database session closes at once."""
    async with AsyncSessionLocal() as db:
        repo = SessionRepository(db)
        session = await repo.get(session_id)
        rows = list(session.messages or []) if session is not None else []
        exchanges = await repo.list_tool_exchanges(session_id, with_versions=True)
    return rows, exchanges


async def _read_after_answer(
    session_id: UUID, trace_id: str
) -> tuple[list[dict[str, Any]], list[Any]] | None:
    """Read the table once the answer row of the turn is stored.

    Returns:
        The rows and the exchanges, or None when the row did not come within the wait. The next
        turn then lists the work again.
    """
    deadline = asyncio.get_running_loop().time() + _ANSWER_WAIT_SECONDS
    while True:
        rows, exchanges = await _read(session_id)
        if any(r.get("role") == "assistant" and r.get("trace_id") == trace_id for r in rows):
            return rows, exchanges
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(_ANSWER_POLL_SECONDS)


def _model_call(model_key: str) -> Any:
    """Return the function that sends one instruction to the local model.

    The client is the deployment of the role ``sub_agent`` in its ``worker`` mode. The call has no session
    id, so the code leaves out the ``X-Session-Id`` header. Whether that keeps the slot of the
    server that holds the cache of the conversation is NOT verified: the effect on the slot of the
    server is unknown.
    """
    from personal_agent.llm_client.factory import get_llm_client_for_key  # noqa: PLC0415

    client = get_llm_client_for_key(model_key, budget_role="main_inference", mode="worker")

    async def call(prompt: str) -> VersionReply:
        response = await client.respond(
            role=ModelRole.SUB_AGENT,
            messages=[{"role": "user", "content": prompt}],
            system_prompt=None,
            tools=None,
            max_tokens=MAX_OUTPUT_TOKENS,
            max_retries=0,
            timeout_s=_CALL_TIMEOUT_SECONDS,
            priority=InferencePriority.BACKGROUND,
            priority_timeout=_SLOT_WAIT_SECONDS,
            trace_ctx=SystemTraceContext.new("short_version"),
        )
        usage = response.get("usage") or {}
        return VersionReply(
            text=str(response.get("content") or ""),
            finish_reason=response.get("finish_reason"),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )

    return call


async def _run(session_id: UUID, model_key: str, trace_id: str) -> None:
    """Write the missing versions of one session. Ends when the work is done or on a fault."""
    try:
        read = await _read_after_answer(session_id, trace_id)
        if read is None:
            log.info("short_version_writer_no_answer_row", trace_id=trace_id)
            return
        rows, exchanges = read
        pending = await asyncio.to_thread(
            plan_versions,
            rows,
            exchanges,
            limit_tokens=settings.conversation_history_limit_tokens,
        )
        if not pending:
            return

        async def store(item: PendingResult, version: str) -> bool:
            async with AsyncSessionLocal() as db:
                return await SessionRepository(db).add_short_version(
                    session_id, item.trace_id, item.call_id, version
                )

        report = await write_versions(pending, call=_model_call(model_key), store=store)
        log.info(
            "short_versions_written",
            trace_id=trace_id,
            session_id=str(session_id),
            pending=len(pending),
            stored=report.stored,
            rejected=report.rejected,
            refused=report.refused,
            call_failed=report.failed,
        )
    except asyncio.CancelledError:
        log.info("short_version_writer_cancelled", trace_id=trace_id, session_id=str(session_id))
        raise
    except Exception as exc:  # noqa: BLE001 - a lost version costs the one line, nothing else
        log.warning(
            "short_version_writer_failed",
            trace_id=trace_id,
            session_id=str(session_id),
            error_type=type(exc).__name__,
        )
