"""The service side of the kept tool results (FRE-1990).

Two functions connect the pure history rules of
:mod:`personal_agent.orchestrator.session_history` to the database and to the model of the turn:

* :func:`load_turn_history` builds the history that the orchestrator session starts from.
* :func:`save_turn_exchange` stores the tool exchange of a finished turn, and the eviction marks
  of the turn.

With ``conversation_keep_tool_results`` off, :func:`load_turn_history` returns ``None`` at once and
:func:`save_turn_exchange` does nothing, so the request is the one that the gateway always built.
A fault in either function is logged and never ends the turn: the turn then runs with today's
history, or stores no exchange.

With ``conversation_short_versions`` on as well (FRE-1993), the load reads the short versions of
the results, and the marks keep or drop them (:meth:`SessionRepository.mark_tool_results_evicted`).
With it off, no statement names the column of migration 0059.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog

from personal_agent.config import settings
from personal_agent.config.model_loader import resolve_active_deployment
from personal_agent.orchestrator.session_history import (
    LoadedHistory,
    RetainedCall,
    load_history,
    store_turn,
)
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.repositories.session_repository import SessionRepository
from personal_agent.service.tool_result_versions import schedule_version_writer

log = structlog.get_logger(__name__)


def history_limit_tokens() -> int:
    """Return the history limit for the model that answers this turn.

    The limit is the local one for a deployment that runs on the local server and has no price.
    Any other deployment, and a deployment that cannot be resolved, gets zero: no stored tool
    exchange. Zero is a rule, not a setting, so a result that a local model read never reaches a
    paid model.

    Returns:
        The limit in estimated tokens. Zero means: send no stored tool exchange.
    """
    deployment = resolve_active_deployment("primary")
    if deployment is not None and deployment.is_local:
        return settings.conversation_history_limit_tokens
    return 0


async def load_turn_history(
    session_id: UUID,
    stored_rows: Sequence[dict[str, Any]],
    *,
    trace_id: str,
    question: str | None = None,
) -> LoadedHistory | None:
    """Build the history of the turn from the stored rows and the stored tool exchanges.

    Args:
        session_id: The session.
        stored_rows: Every user and answer row stored for the session, before this turn's message.
        trace_id: The trace of this turn.
        question: The user text of this turn. With ``conversation_search_evicted_results`` on, the
            removed originals are searched for it.

    Returns:
        The history, or ``None`` when the caller keeps today's form: the switch is off, the
        limit of the answering model is zero, or the exchanges could not be read.
    """
    if not settings.conversation_keep_tool_results:
        return None
    limit = history_limit_tokens()
    if limit <= 0:
        return None
    versions = settings.conversation_short_versions
    try:
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            exchanges = await repo.list_tool_exchanges(session_id, with_versions=versions)
            search = settings.conversation_search_evicted_results and question is not None
            loaded = await asyncio.to_thread(
                load_history,
                stored_rows,
                exchanges,
                limit_tokens=limit,
                trace_id=trace_id,
                question=question if search else None,
            )
            if loaded.newly_evicted:
                await repo.mark_tool_results_evicted(
                    session_id,
                    loaded.newly_evicted,
                    keep_versions=loaded.newly_versioned if versions else None,
                )
    except Exception as exc:  # noqa: BLE001 - the turn must run without the exchanges
        log.error(
            "session_tool_exchange_load_failed",
            trace_id=trace_id,
            session_id=str(session_id),
            error_type=type(exc).__name__,
        )
        return None
    log.info(
        "session_history_loaded",
        trace_id=trace_id,
        session_id=str(session_id),
        limit_tokens=limit,
        estimated_tokens=loaded.estimated_tokens,
        exchange_count=loaded.exchange_count,
        newly_evicted=len(loaded.newly_evicted),
        dropped_rows=loaded.dropped_rows,
        search_block_chars=len(loaded.search_block or ""),
    )
    return loaded


async def save_turn_exchange(
    session_id: UUID,
    result: Mapping[str, Any],
    *,
    trace_id: str,
) -> None:
    """Store the tool exchange of a finished turn, before its answer is saved.

    The write goes first, so the answer row never exists without its exchange. A fault is logged,
    and the turn stays answer-only.

    Args:
        session_id: The session.
        result: The orchestrator result. ``tool_rounds`` holds the retained calls,
            ``sent_turn`` what the last request sent after the history (the turn is then stored as
            sent), and ``evicted_results`` the ``(trace_id, call_id)`` of each result that the turn
            replaced by a stub.
        trace_id: The trace of the turn.
    """
    if not settings.conversation_keep_tool_results:
        return
    rounds: Sequence[Sequence[RetainedCall]] = result.get("tool_rounds") or ()
    evicted: Collection[tuple[str, str]] = result.get("evicted_results") or ()
    sent = result.get("sent_turn")
    if not rounds and not evicted and sent is None:
        return
    try:
        exchange = store_turn(rounds, trace_id, sent)
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            if exchange is not None:
                await repo.add_tool_exchange(session_id, exchange)
            # The in-turn eviction shows the one line, so its mark drops any version (FRE-1993).
            await repo.mark_tool_results_evicted(
                session_id,
                evicted,
                keep_versions=() if settings.conversation_short_versions else None,
            )
    except Exception as exc:  # noqa: BLE001 - a lost exchange costs one re-read, not the answer
        log.error(
            "session_tool_exchange_save_failed",
            trace_id=trace_id,
            session_id=str(session_id),
            error_type=type(exc).__name__,
        )
    else:
        # FRE-1993: the writer of the short versions starts after the exchange is stored. It starts
        # nothing with the switch off or with a paid primary.
        schedule_version_writer(session_id)
