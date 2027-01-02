"""FastAPI service application."""

import asyncio
import contextvars
import json
import time
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, cast
from urllib.parse import urlparse
from uuid import UUID, uuid4

import structlog
from fastapi import Depends, FastAPI, Form, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import JsonValue, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.brainstem import (
    get_current_mode,
    get_mode_controller,
    get_mode_manager,
)
from personal_agent.brainstem.scheduler import BrainstemScheduler
from personal_agent.brainstem.sensors.metrics_daemon import (
    MetricsDaemon,
    set_global_metrics_daemon,
)
from personal_agent.captains_log.es_indexer import build_es_indexer_from_handler, set_es_indexer
from personal_agent.config.seshat_effort import (
    EffortLevel,
    effort_spec,
    hydrate_effort,
    set_current_effort,
)
from personal_agent.config.settings import get_settings
from personal_agent.fact_check.runner import schedule_after_answer as schedule_fact_check
from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.memory.models import DEFAULT_CONVERSATION_VISIBILITY, ConversationVisibility
from personal_agent.memory.protocol_adapter import MemoryServiceAdapter
from personal_agent.memory.service import MemoryService
from personal_agent.observability.first_token import (
    clear_first_token_clock,
    elapsed_ms,
    start_first_token_clock,
)
from personal_agent.observability.route_trace import get_route_trace_ledger
from personal_agent.observability.route_trace.types import RouteTraceRow
from personal_agent.observability.topology.es_projection import project_route_trace_to_es
from personal_agent.observability.topology.seam import topology_label
from personal_agent.orchestrator.early_read import (
    note_turn_start,
    schedule_early_read_after_answer,
)
from personal_agent.orchestrator.types import (
    AttachmentRef,
    MidTurnBatch,
    MidTurnConfirm,
    MidTurnTake,
)
from personal_agent.owner_context import bind_owner_turn, is_owner_email, reset_owner_turn
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn
from personal_agent.request_gateway import run_gateway_pipeline
from personal_agent.security import sanitize_error_message
from personal_agent.service.auth import (
    RequestUser,
    get_or_create_user_by_email,
    get_request_user,
    upsert_display_name_for_email,
)
from personal_agent.service.database import (
    AsyncSessionLocal,
    database_reachable,
    get_db_session,
    init_db,
)
from personal_agent.service.idempotency import get_deduplicator
from personal_agent.service.models import (
    ConstraintPreferenceUpdate,
    LocationPreferenceUpdate,
    SessionCreate,
    SessionResponse,
    SessionUpdate,
    SettingOverrideUpdate,
)
from personal_agent.service.probe_cap import refuse_when_probe_cap_spent
from personal_agent.service.queued_messages import (
    TurnEnd,
    TurnLaunch,
    claim_waiting,
    close_mark,
    end_of_turn,
    joined_text,
    list_open,
    mark_read,
    merged_attachments,
    newest_place,
    register_turn_starter,
    revert_claim,
    settle_unread,
    snapshot_to_client,
    take_running_turn,
    try_open,
)
from personal_agent.service.repositories.session_repository import SessionRepository
from personal_agent.service.request_tasks import current_request_task, get_request_task_registry
from personal_agent.service.session_exchanges import load_turn_history, save_turn_exchange
from personal_agent.service.tool_result_versions import (
    cancel_version_writer,
    schedule_version_writer,
)
from personal_agent.service.turn_place_ingress import build_turn_place
from personal_agent.sysgraph import SysgraphRepository, set_default_sysgraph_repo
from personal_agent.telemetry import add_elasticsearch_handler, get_logger
from personal_agent.telemetry.es_handler import ElasticsearchHandler
from personal_agent.telemetry.es_logger import ElasticsearchLogger
from personal_agent.telemetry.spans import close_root_span, open_root_span
from personal_agent.telemetry.trace import SystemTraceContext, read_or_mint_trace_id
from personal_agent.transport.agui.live_stream import (
    AnswerStream,
    bind_answer_stream,
    current_answer_stream,
    reset_answer_stream,
)
from personal_agent.transport.agui.phone_approval import phone_approvals
from personal_agent.transport.events import TextDeltaEvent
from personal_agent.transport.turn_summary import (
    TurnNote,
    build_turn_summary,
    start_turn_recording,
    stop_turn_recording,
)

log = get_logger(__name__)
settings = get_settings()

# Global instances (initialized in lifespan)
es_handler: ElasticsearchHandler | None = None
es_attach_task: asyncio.Task[bool] | None = None
memory_service: MemoryService | None = None
scheduler: BrainstemScheduler | None = None
metrics_daemon: MetricsDaemon | None = None
mcp_adapter: "MCPGatewayAdapter | None" = None  # type: ignore  # noqa: F821
consumer_runner: "ConsumerRunner | None" = None  # type: ignore  # noqa: F821
freshness_consumer: "FreshnessConsumer | None" = None  # type: ignore  # noqa: F821
cost_gate: "CostGate | None" = None  # type: ignore  # noqa: F821
cost_gate_reaper_task: asyncio.Task[None] | None = None
cost_gate_snapshotter_task: asyncio.Task[None] | None = None
cost_gate_silence_monitor_task: asyncio.Task[None] | None = None
sandbox_reaper_task: asyncio.Task[None] | None = None
session_workspace_reaper_task: asyncio.Task[None] | None = None
model_list_refresh_task: asyncio.Task[None] | None = None
dev_job_supervisor: "RunningSupervisor | None" = None  # type: ignore  # noqa: F821

# Fire-and-forget assistant message appends: session_id -> task (FRE-51).
# Next request for same session awaits this so history is consistent before hydration.
_pending_append_tasks: dict[str, asyncio.Task[None]] = {}


def _apply_history_window(
    stored_messages: Sequence[dict[str, Any]], max_history: int
) -> tuple[list[dict[str, Any]], int]:
    """Cut stored history to the last ``max_history`` messages (FRE-1673).

    Args:
        stored_messages: Every message stored for the session, before this turn's message.
        max_history: ``conversation_max_history_messages``. Zero or less keeps everything.

    Returns:
        The kept messages and the number of stored messages the window dropped.
    """
    kept = list(stored_messages[-max_history:] if max_history > 0 else stored_messages)
    return kept, len(stored_messages) - len(kept)


async def _history_for_orchestrator(
    session_id: UUID,
    stored_rows: Sequence[dict[str, Any]],
    window_messages: list[dict[str, Any]],
    window_dropped: int,
    *,
    trace_id: str,
    question: str | None = None,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """Return the history that the orchestrator session starts from (FRE-1990).

    With ``conversation_keep_tool_results`` off, or when the answering model reads no stored tool
    exchange, this is the cut of :func:`_apply_history_window`, unchanged. Otherwise it is the
    stored rows with the tool exchanges of earlier turns between them, within the history limit.
    The gateway keeps the cut: it uses its own copy for intent and context assembly.

    Args:
        session_id: The session.
        stored_rows: Every stored row, before this turn's message.
        window_messages: The rows that the 20-message cut kept.
        window_dropped: The number of rows that cut dropped.
        trace_id: The trace of this turn.
        question: The user text of this turn, for the search over removed results.

    Returns:
        The history, the number of stored rows it left out, and the pieces of removed results
        that the search found for the question (``None`` for none).
    """
    loaded = await load_turn_history(session_id, stored_rows, trace_id=trace_id, question=question)
    if loaded is None:
        return window_messages, window_dropped, None
    return loaded.messages, loaded.dropped_rows, loaded.search_block


def _resolve_active_model_attribution(
    *,
    trace_id: str | None = None,
) -> tuple[str | None, str]:
    """Thin wrapper kept for clarity at call sites in this module.

    Delegates to :func:`personal_agent.config.model_loader.resolve_active_attribution`
    which is shared with the Redis session-writer consumer so both append
    paths emit identical attribution (ADR-0074 / FRE-376). The optional
    ``trace_id`` is forwarded so the warning path correlates with the
    originating chat turn (ADR-0074 §I3).
    """
    from personal_agent.config.model_loader import resolve_active_attribution

    return resolve_active_attribution(trace_id=trace_id)


def _bind_request_identity(*, trace_id: str, session_id: str | None, user_id: UUID) -> None:
    """Bind trace_id/session_id/user_id to structlog.contextvars for one live request.

    ADR-0107 D5: every structlog call made anywhere in the caller's task tree
    (gateway pipeline, orchestrator, executor) inherits these until the caller
    clears them with ``structlog.contextvars.clear_contextvars()``. Shared by
    both live-request entry points (``chat`` and
    ``_process_chat_stream_background``) so the binding shape can't drift
    between them.
    """
    structlog.contextvars.bind_contextvars(
        trace_id=trace_id,
        session_id=session_id,
        user_id=str(user_id),
    )


async def _append_assistant_message_background(
    session_id: UUID,
    content: str,
    trace_id: str,
    notes: Sequence[TurnNote] = (),
) -> None:
    """Append assistant message in a dedicated DB session (fire-and-forget).

    Used so the /chat response can return immediately; rapid follow-ups await
    this task before loading session history.

    Args:
        session_id: The session.
        content: The reply.
        trace_id: The turn's trace.
        notes: The turn's notes (FRE-1953), stored on the message in order.
    """
    sid = str(session_id)
    primary_model_id, config_path_str = _resolve_active_model_attribution(trace_id=trace_id)
    try:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "trace_id": trace_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metadata": {
                "source": "service.app",
                "model": primary_model_id,
                "model_role": "primary",
                "model_config_path": config_path_str,
            },
        }
        if notes:
            message["notes"] = [note.model_dump() for note in notes]
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            await repo.append_message(session_id, message)
    except Exception as e:
        log.error(
            "db_append_assistant_message_background_failed",
            trace_id=trace_id,
            session_id=sid,
            error=sanitize_error_message(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
    finally:
        _pending_append_tasks.pop(sid, None)


async def _validate_attachments(
    attachments_json: str | None,
    *,
    user_id: UUID,
    trace_id: str,
) -> list[AttachmentRef]:
    """Parse attachment JSON and return only rows owned by user_id with upload_pending=FALSE.

    Args:
        attachments_json: JSON-encoded list of ``{artifact_id, content_type, title}``,
            or ``None`` / empty string when the turn has no attachments.
        user_id: The authenticated caller's UUID.
        trace_id: Request trace id for log correlation.

    Returns:
        Validated AttachmentRef list (empty if none pass), carrying r2_key for the
        credentialed byte fetch (§3).
    """
    import json as _json  # noqa: PLC0415

    if not attachments_json:
        return []
    try:
        items: list[dict[str, str]] = _json.loads(attachments_json)
    except ValueError, TypeError:
        log.warning("chat_stream.invalid_attachments_json", trace_id=trace_id)
        return []
    if not items:
        return []

    ids = [att.get("artifact_id", "") for att in items if att.get("artifact_id")]
    if not ids:
        return []

    from sqlalchemy import text as _text  # noqa: PLC0415

    valid: list[AttachmentRef] = []
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            _text(
                "SELECT id, content_type, title, r2_key FROM artifacts "
                "WHERE id = ANY(:ids) AND user_id = :uid AND upload_pending = FALSE"
            ),
            {"ids": ids, "uid": str(user_id)},
        )
        for row in result.fetchall():
            row_id = str(row.id)
            valid.append(
                AttachmentRef(
                    artifact_id=row_id,
                    content_type=row.content_type or "",
                    title=row.title or row_id,
                    r2_key=row.r2_key,
                )
            )
    return valid


async def _record_first_token(
    trace_id: str,
    received_monotonic: float,
    *,
    delivered: bool,
    first_token_monotonic: float | None = None,
) -> None:
    """Record the turn's time to first token and project its ES document once (ADR-0154 D6).

    The seam writes the route-trace row before the reply reaches the user, so the value is
    set afterwards by one conditional update. While the first-token clock runs, the seam
    leaves the turn-level ES document to this function, which writes it exactly once from
    the finished row: two unordered full-document writes could land in the wrong order and
    erase the value. Best-effort: a failure is logged and never reaches the turn.

    Args:
        trace_id: The turn trace identifier.
        received_monotonic: ``time.monotonic()`` reading taken at request receipt.
        delivered: Whether the first user-visible push reached the user's stream. When
            ``False`` the value stays unset: no token reached the user.
        first_token_monotonic: ``time.monotonic()`` reading taken when that first push
            reached the stream. A streamed reply passes the reading of its first text delta
            (FRE-675): the route-trace row does not exist yet at that moment, so the service
            calls this function once, after the turn, with the reading. ``None`` reads the
            clock now.
    """
    try:
        tid = UUID(trace_id)
    except ValueError:
        log.warning("first_token.invalid_trace_id", trace_id=trace_id)
        return
    ledger = get_route_trace_ledger()
    row: RouteTraceRow | None = None
    if delivered:
        try:
            first_ms = (
                elapsed_ms(received_monotonic)
                if first_token_monotonic is None
                else (first_token_monotonic - received_monotonic) * 1000.0
            )
            row = await ledger.set_first_token_ms(tid, first_ms)
        except Exception as e:
            log.warning(
                "first_token.update_failed", trace_id=trace_id, error=sanitize_error_message(e)
            )
    try:
        if row is None:
            # Not delivered, the update failed, or an earlier write already holds a value.
            turn_rows = [r for r in await ledger.get_by_trace_id(tid) if r.task_id is None]
            row = turn_rows[0] if turn_rows else None
        if row is None:
            log.info("first_token.no_turn_row", trace_id=trace_id)
            return
        project_route_trace_to_es(
            row,
            topology=topology_label(
                row.decomposition_strategy, row.decomposition_reason, row.planner_decision
            ),
        )
    except Exception as e:
        log.warning(
            "first_token.projection_failed", trace_id=trace_id, error=sanitize_error_message(e)
        )


async def _report_background_failure(
    event: str, *, session_id: str, trace_id: str, error: Exception
) -> None:
    """Log a turn-level failure and push the generic error delta to the stream.

    Called from inside an ``except`` block, so ``exc_info`` carries the traceback.

    Args:
        event: The structured log event name for this failure.
        session_id: The session the turn belongs to.
        trace_id: The turn's trace id.
        error: The exception that ended the turn body.
    """
    bg_error_id = str(uuid4())[:8]
    log.error(
        event,
        session_id=session_id,
        error_id=bg_error_id,
        error=sanitize_error_message(error),
        trace_id=trace_id,
        exc_info=True,
    )
    # Do not include exception details in the stream to avoid
    # information exposure; full context is in the structured log.
    from personal_agent.transport.agui.transport import _push_event  # noqa: E402

    # FRE-675: text that streamed before the failure goes out first, so the notice follows it.
    streamed = current_answer_stream()
    if streamed is not None:
        await streamed.settle()
    await _push_event(
        TextDeltaEvent(
            text=f"\n\n[An error occurred. Error ID: {bg_error_id}]",
            session_id=session_id,
        ),
        session_id,
    )


async def _process_chat_stream_background(
    session_id: str,
    message: str,
    user_id: UUID,
    trace_id: str,
    primary_selection_key: str | None = None,
    seshat_effort: EffortLevel | None = None,
    user_email: str | None = None,
    user_display_name: str | None = None,
    client_msg_id: str | None = None,
    attachments_json: str | None = None,
    received_monotonic: float | None = None,
    client_timezone: str | None = None,
    client_position: str | None = None,
    *,
    probe_turn: bool,
    queued_message_ids: tuple[str, ...] = (),
    session_visibility: str = "private",
) -> None:
    """Run the full orchestrator pipeline and push the result to the WS queue.

    Runs as an ``asyncio.Task`` that ``RequestTaskRegistry.spawn`` creates (ADR-0143 D1),
    bounded by ``service_request_task_lifetime_seconds`` from the registry insertion.  A
    DONE close signal is always pushed to the WS queue, even on error, so the client
    stream closes cleanly.

    Args:
        session_id: Client-generated session UUID (used for WS queue key and DB).
        message: User's message text.
        user_id: Authenticated user UUID — used for session ownership scoping.
        trace_id: Pre-generated trace ID (from the endpoint, used for dedup record).
        seshat_effort: The Seshat effort level resolved at launch (ADR-0157 D2). Set as this
            task's spec before anything runs and written on a new session. A change after launch
            never reaches this task (ADR-0079 invariant 7). ``None`` sets no spec.
        primary_selection_key: The resolved server-authoritative ``primary``
            deployment key for this turn (ADR-0121 §4). Pinned into the per-turn
            selection context so the factory resolves ``primary`` against the
            store, and persisted on new-session creation. ``None`` leaves
            resolution to the role's binding default.
        session_visibility: The value of the conversation, ``private`` or ``group`` (FRE-674),
            as ``/chat/stream`` resolved it. A new session row is written with it. For an existing
            row the stored value wins, so the turn runs with the value of the row.
        user_email: CF Access email of the connected user (FRE-213).
        user_display_name: Display name from the users table, if set (FRE-213).
        client_msg_id: Client-provided idempotency key (FRE-392); used to release
            the dedup entry when the task completes so retries work immediately.
        attachments_json: JSON-encoded list of completed upload dicts (FRE-369),
            or ``None``. Validated AFTER gateway classification (so TaskType
            routing is unaffected) and passed to the orchestrator as a structured
            carrier, separate from the message text (FRE-661 / ADR-0101 §2).
        received_monotonic: ``time.monotonic()`` reading taken when the endpoint received
            the request (ADR-0154 D6). ``None`` starts the clock here, which omits the
            time spent before this task ran.
        client_timezone: The browser's IANA time zone (FRE-1883). Validated at ingress.
        client_position: The device position as JSON (FRE-1883). Dropped when location consent
            is off.
        probe_turn: ``RequestUser.is_probe`` of the request (FRE-1886). Required, with no
            default. It is bound as the probe context variable here, before the gateway pipeline
            and ``build_turn_place`` run, and reset in the ``finally``.
        queued_message_ids: The ids of the waiting messages that the server took for this turn
            (FRE-1997). The turn then has no send of the client in front of it, so it tells the
            client its user message with a ``queue_turn_started`` event. When the turn ends before
            it stored that message, the rows go back to drafts. Empty for an ordinary turn.

    Raises:
        RequestTaskEntryError: When the running task is not the one the request-task
            registry created for ``trace_id``. Raised before any side effect.
    """
    # ADR-0143 D1: refuse to run unless the request-task registry created this task. First,
    # so a bypass raises before it has any side effect.
    request_record = current_request_task(trace_id)
    # FRE-1993: a new turn cancels the writer of the short versions, so the turn never waits for
    # a slot of the model server behind it. The work stays in the table.
    cancel_version_writer()
    # FRE-2033: a question wins over the early read of this conversation, while it waits or builds.
    note_turn_start(session_id, trace_id)
    # ADR-0154 D6: the first-token clock runs from request receipt, not from this task.
    received = start_first_token_clock(received_monotonic)
    # ADR-0107 D5: bind once for the whole live request instead of threading
    # trace_id/session_id/user_id as a kwarg at every log call site; every
    # structlog call made anywhere in this task's call tree (gateway pipeline,
    # orchestrator, executor) inherits these until the `finally` below clears them.
    _bind_request_identity(trace_id=trace_id, session_id=session_id, user_id=user_id)
    # FRE-1886: the probe mark binds first, so the gateway pipeline and build_turn_place see it.
    probe_token = bind_probe_turn(probe_turn)
    # FRE-1998 part C: the app started this turn, so the owner is behind it. A card of the turn
    # waits and sends the push, also when no socket is open yet. The mark ends with this task.
    from personal_agent.transport.agui.ws_endpoint import (  # noqa: PLC0415
        begin_app_turn,
        end_app_turn,
        is_cancel_requested,
    )

    app_turn_token = begin_app_turn(session_id, probe=probe_turn)
    # FRE-1747: the owner mark binds the same way, from the verified email, so a tool of the
    # owner's own account is offered and run for the owner's turn only.
    owner_token = bind_owner_turn(is_owner_email(user_email))
    # FRE-1884: the place of this turn, bound before the gateway recall so that recall can rank by it.
    place_token: contextvars.Token[TurnPlace | None] | None = None
    # FRE-1543: the seq this turn's events follow, once the turn is registered as in flight,
    # and the recorder of the events this turn sends (its call history).
    turn_after_seq: int | None = None
    turn_recorder = start_turn_recording()
    # FRE-1997: what the end of the turn needs to decide about the waiting messages.
    end_error_category: str | None = None
    user_message_appended = False
    turn_ran_to_end = False

    deadline = asyncio.timeout_at(request_record.stage_one_deadline)
    try:
        async with deadline:
            # ADR-0121 §4: pin the resolved primary selection for THIS turn. Set once
            # here so the factory resolves `primary` against the server-authoritative
            # store, and — because each asyncio.Task gets its own context copy — a
            # selection change mid-turn (a PATCH from elsewhere) never mutates a turn
            # already in flight (invariant 7 / AC-7b).
            if primary_selection_key is not None:
                from personal_agent.config.selection import set_current_selection

                set_current_selection({"primary": primary_selection_key})
            # FRE-2048: read the health verdict once for the turn, so that every resolver of the
            # turn (client, limits, stored record) names the same deployment even when the
            # verdict flips during the turn.
            from personal_agent.config.selection import pin_turn_fallback

            pin_turn_fallback()
            # ADR-0157 D3: the level's spec, resolved once at launch, in this task's own context.
            if seshat_effort is not None:
                set_current_effort(effort_spec(seshat_effort))

            # FRE-1033: resolve the bus once — determines both whether we wait for
            # a prior turn's async consumer-append (below) and, at the end of this
            # function, whether we publish request.completed (consumer appends)
            # or append directly ourselves (no consumer is running).
            from personal_agent.events.bus import get_event_bus
            from personal_agent.events.redis_backend import RedisStreamBus
            from personal_agent.events.session_write_waiter import (
                await_previous_session_write,
                register_session_write_waiter,
                release_session_write_wait,
            )

            bus = get_event_bus()
            using_redis_bus = isinstance(bus, RedisStreamBus)
            if using_redis_bus:
                # FRE-51: a prior turn on this session may still have an async
                # cg:session-writer append in flight — wait for it to land before
                # this turn hydrates history, same protocol _chat_impl uses.
                await await_previous_session_write(session_id, trace_id=trace_id)

            # ── Session ──────────────────────────────────────────────────────
            session_uuid = UUID(session_id)
            prior_messages: list[dict[str, Any]] = []
            stored_rows: list[dict[str, Any]] = []
            messages_dropped_by_window = 0
            turn_result: Mapping[str, Any] = {}

            async with AsyncSessionLocal() as db:
                repo = SessionRepository(db)
                session = await repo.get(session_uuid, user_id=user_id)
                session_created_now = session is None
                if not session:
                    # Create with client-provided UUID so history is addressable
                    # across turns without the client needing to track a separate DB ID.
                    from personal_agent.service.models import SessionModel

                    primary_model_id, config_path_str = _resolve_active_model_attribution(
                        trace_id=trace_id,
                    )
                    now = datetime.now(timezone.utc)
                    session = SessionModel(
                        session_id=session_uuid,
                        user_id=user_id,
                        created_at=now,
                        last_active_at=now,
                        mode="NORMAL",
                        channel="CHAT",
                        metadata_={},
                        messages=[],
                        primary_model_at_creation=primary_model_id,
                        model_config_path=config_path_str,
                        # ADR-0121 T5 (FRE-920): execution_profile is vestigial —
                        # nothing reads it back; the selection store below is now
                        # the source of truth. The DB column stays NOT NULL.
                        execution_profile="local",
                        # ADR-0157 D2: the level resolved at launch, written explicitly.
                        seshat_effort=seshat_effort or effort_spec(None).level,
                        # FRE-674: the value of the conversation, fixed from now on.
                        visibility=session_visibility,
                    )
                    db.add(session)
                    await db.commit()
                    await db.refresh(session)
                    if seshat_effort is not None:
                        from personal_agent.transport.agui.transport import emit_session_effort

                        await emit_session_effort(
                            session_id=session_id, seshat_effort=seshat_effort
                        )

                    # ADR-0121 §4: persist the adopted primary selection on first
                    # turn (invariant 2 — an explicit stored value, never a silent
                    # param fallback), so the session row + this row are the source
                    # of truth from creation onward.
                    if primary_selection_key is not None:
                        from personal_agent.service.repositories.session_model_selection_repository import (  # noqa: E501
                            SessionModelSelectionRepository,
                        )
                        from personal_agent.transport.agui.transport import emit_session_selection

                        await SessionModelSelectionRepository(db).upsert(
                            session_id=session_uuid,
                            role="primary",
                            deployment_key=primary_selection_key,
                        )
                        # The client already connected its WS before sending this
                        # message (see sendChatMessage ordering), so it can hydrate
                        # the picker live instead of waiting for the next poll/reload.
                        await emit_session_selection(
                            session_id=session_id,
                            role="primary",
                            deployment_key=primary_selection_key,
                        )

                # FRE-674: tell the client the value that is STORED. Sent when this turn created
                # the row, and when the row differs from the value this turn was launched with.
                # A stored value that is not valid reads as private (fail closed).
                stored_visibility = getattr(session, "visibility", None)
                effective_visibility = (
                    stored_visibility if stored_visibility == "group" else "private"
                )
                if session_created_now or effective_visibility != session_visibility:
                    try:
                        from personal_agent.transport.agui.transport import (
                            emit_session_visibility,
                        )

                        await emit_session_visibility(
                            session_id=session_id, visibility=effective_visibility
                        )
                    except Exception:
                        log.warning(
                            "chat_stream.session_visibility_event_failed",
                            trace_id=trace_id,
                            exc_info=True,
                        )
                session_visibility = effective_visibility  # the queue carries the stored value
                stored_rows = list(session.messages or [])
                prior_messages, messages_dropped_by_window = _apply_history_window(
                    stored_rows, settings.conversation_max_history_messages
                )
                await repo.append_message(
                    session_uuid,
                    {
                        "role": "user",
                        "content": message,
                        "trace_id": trace_id,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "metadata": {"source": "service.app"},
                    },
                )
                user_message_appended = True

            # FRE-1543: register the turn as in flight before any of its events, so a page
            # that reloads mid-turn replays it from here, and reset the stored tools lane.
            from personal_agent.transport.agui.transport import open_turn  # noqa: E402

            turn_after_seq = await open_turn(session_id, trace_id)
            if queued_message_ids:
                await _announce_queued_turn(
                    session_id=session_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    message_ids=queued_message_ids,
                    text=message,
                )

            # ── Gateway pipeline ─────────────────────────────────────────────
            from personal_agent.brainstem.expansion import compute_expansion_budget
            from personal_agent.brainstem.sensors import poll_system_metrics

            try:
                system_metrics = poll_system_metrics()
                expansion_budget = compute_expansion_budget(
                    system_metrics, max_budget=settings.expansion_budget_max
                )
            except Exception:
                log.warning("chat_stream.expansion_budget_failed", trace_id=trace_id, exc_info=True)
                expansion_budget = 0

            # FRE-1883: where this turn takes place, built once, here, from the request. Built
            # before the gateway pipeline (FRE-1884) so the recall of the pipeline can use it.
            turn_place = await build_turn_place(
                user_id=user_id,
                trace_id=trace_id,
                client_timezone=client_timezone,
                client_position=client_position,
                memory=memory_service,
            )
            place_token = current_turn_place.set(turn_place)

            gateway_output = None
            # FRE-2034: a Stop that came since the request was accepted ends the turn at the first
            # checkpoint of the executor. The pipeline would spend a recall (the embedding model, the
            # reranker) on a turn that is over. The pipeline already may fail, and the turn then
            # runs with `gateway_output` None, so this path is the one that exists today. The
            # executor reads the Stop in `step_init` before it uses the gateway output.
            if is_cancel_requested(session_id):
                log.info("chat_stream.pipeline_skipped_stopped", trace_id=trace_id)
            else:
                try:
                    from personal_agent.memory.protocol_adapter import MemoryServiceAdapter

                    memory_adapter = (
                        MemoryServiceAdapter(service=memory_service)
                        if memory_service and memory_service.driver
                        else None
                    )
                    gateway_output = await run_gateway_pipeline(
                        user_message=message,
                        session_id=session_id,
                        session_messages=prior_messages,
                        trace_id=trace_id,
                        mode=get_current_mode(),
                        memory_adapter=memory_adapter,
                        expansion_budget=expansion_budget,
                        user_id=user_id,
                        authenticated=True,
                    )
                except Exception as e:
                    log.warning(
                        "chat_stream.gateway_pipeline_failed",
                        trace_id=trace_id,
                        error=sanitize_error_message(e),
                    )

            # ── Attachment carrier (FRE-661 / ADR-0101 §2) ────────────────────
            # Validate ownership + completeness AFTER gateway classification, so that
            # attachment metadata does NOT pollute TaskType routing. Passed to the
            # orchestrator as a structured carrier, separate from `message`, which
            # stays the clean original text (AC-5).
            validated_attachments = await _validate_attachments(
                attachments_json, user_id=user_id, trace_id=trace_id
            )

            # ── Orchestrator ─────────────────────────────────────────────────
            response_content = ""
            request_started = False
            # FRE-675: the turn's answer stream. The user-facing primary call feeds it the
            # text of a local model as it is written; the final push below sends the rest.
            answer_stream = AnswerStream(session_id)
            answer_token = bind_answer_stream(answer_stream)
            # FRE-2011: only an answer that the model gave counts for the facts check, not a caught error
            # or an ended turn (output cap, broken tool call).
            answer_ok = False
            try:
                from personal_agent.orchestrator import Orchestrator
                from personal_agent.orchestrator.channels import Channel

                orchestrator = Orchestrator()
                session_mgr = orchestrator.session_manager

                if not session_mgr.get_session(session_id):
                    session_mgr.create_session(
                        get_current_mode(), Channel.CHAT, session_id=session_id
                    )
                # FRE-1990: the tool exchanges of earlier turns join the history here, once the
                # turn's model selection is set.
                (
                    orchestrator_history,
                    history_dropped,
                    retrieved_pieces,
                ) = await _history_for_orchestrator(
                    session_uuid,
                    stored_rows,
                    prior_messages,
                    messages_dropped_by_window,
                    trace_id=trace_id,
                    question=message,
                )
                if orchestrator_history:
                    session_mgr.update_session(
                        session_id,
                        messages=orchestrator_history,
                        messages_dropped_by_window=history_dropped,
                    )

                # FRE-1997 (stage 2): how this turn takes a message that the owner sends while it runs.
                midturn_take, midturn_confirm = _midturn_feed(
                    session_id=session_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    started_at=request_record.started_at,
                    probe_turn=probe_turn,
                )

                if scheduler:
                    scheduler.notify_request_start()
                    request_started = True

                result = await orchestrator.handle_user_request(
                    session_id=session_id,
                    user_message=message,
                    mode=None,
                    channel=None,
                    trace_id=trace_id,
                    gateway_output=gateway_output,
                    user_id=user_id,
                    user_email=user_email,
                    user_display_name=user_display_name,
                    authenticated=True,
                    attachments=validated_attachments,
                    expansion_budget=expansion_budget,
                    turn_place=turn_place,
                    probe_turn=probe_turn,
                    retrieved_pieces=retrieved_pieces,
                    midturn_take=midturn_take,
                    midturn_confirm=midturn_confirm,
                    # FRE-674: the row wins over the value of this request (the first message
                    # of a conversation fixes it; a second device cannot change it).
                    session_visibility=getattr(session, "visibility", None) or "private",
                )
                response_content = result.get("reply", "No response generated")
                turn_result = result
                answer_ok = not result.get("error_category")
                error_category = result.get("error_category")
                end_error_category = error_category if isinstance(error_category, str) else None
                # FRE-1697: the orchestrator returns normally when a call spends its whole output
                # cap, so no exception stamps the ending. The owner got no answer: record it.
                # FRE-1801: a model that wrote a broken tool call twice is the same case.
                if result.get("error_category") in ("output_cap", "broken_tool_call"):
                    request_record.stamp_failed()

            except Exception as e:
                request_record.stamp_failed()
                error_id = str(uuid4())[:8]
                log.error(
                    "chat_stream.orchestrator_failed",
                    error_id=error_id,
                    trace_id=trace_id,
                    error=sanitize_error_message(e),
                    exc_info=True,
                )
                # Do not include exception details in the WS stream to avoid
                # information exposure; full context is in the structured log.
                response_content = (
                    f"An error occurred processing your request. (Error ID: {error_id})"
                )
            finally:
                if scheduler and request_started:
                    scheduler.notify_request_end()

            # Push the rest of the response via the dual-write path (Postgres + WS queue).
            # ADR-0154 D6: the first user-visible token is the first streamed text delta, or
            # this push when nothing streamed (the reply then goes out whole). FRE-675: the
            # stream sends the rest of the canonical reply, or a snapshot when the streamed
            # text differs from it. The saved message below is always the canonical reply.
            delivered = False
            try:
                delivered = await answer_stream.finish(response_content)
            finally:
                reset_answer_stream(answer_token)
                await _record_first_token(
                    trace_id,
                    received,
                    delivered=delivered or answer_stream.first_token_at is not None,
                    first_token_monotonic=answer_stream.first_token_at,
                )

            # FRE-1543: the folded call history, built from the events this turn sent (every
            # phase span has closed by now), stored with the assistant message.
            turn_summary = build_turn_summary(turn_recorder.events, now=datetime.now(timezone.utc))
            # FRE-1953: the notes of the turn, kept as they were written. They are stored whether
            # the turn ended with an answer, a stop or an error: the user saw them.
            turn_notes = list(turn_recorder.notes)

            async def _append_assistant_directly() -> None:
                """Append the assistant reply to Postgres directly (no consumer involved)."""
                try:
                    primary_model_id, config_path_str = _resolve_active_model_attribution(
                        trace_id=trace_id,
                    )
                    assistant_message: dict[str, Any] = {
                        "role": "assistant",
                        "content": response_content,
                        "trace_id": trace_id,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "metadata": {
                            "source": "service.app",
                            "model": primary_model_id,
                            "model_role": "primary",
                            "model_config_path": config_path_str,
                        },
                    }
                    if turn_summary is not None:
                        assistant_message["turn_summary"] = turn_summary.model_dump()
                    if turn_notes:
                        assistant_message["notes"] = [note.model_dump() for note in turn_notes]
                    async with AsyncSessionLocal() as db:
                        repo = SessionRepository(db)
                        await repo.append_message(session_uuid, assistant_message)
                except Exception as e:
                    log.error(
                        "chat_stream.db_append_assistant_failed",
                        trace_id=trace_id,
                        error=sanitize_error_message(e),
                    )

            # FRE-1990: the tool exchange of the turn is stored before its answer, so the answer row
            # never exists without it.
            await save_turn_exchange(session_uuid, turn_result, trace_id=trace_id)

            # FRE-1033: durable side effects — Redis Streams (consumer appends +
            # indexes) or direct writes (NoOp bus, no consumer running). Mirrors
            # the pattern _chat_impl already uses (current lines ~2153-2189).
            if using_redis_bus:
                from personal_agent.events.models import (
                    STREAM_REQUEST_COMPLETED,
                    RequestCompletedEvent,
                )

                # cg:session-writer will append the assistant message — do NOT
                # append directly here, or the turn is written twice (the
                # handler appends unconditionally on every request.completed
                # event; see events/request_completed_handlers.py).
                register_session_write_waiter(session_id)
                try:
                    await bus.publish(
                        STREAM_REQUEST_COMPLETED,
                        RequestCompletedEvent(
                            trace_id=trace_id,
                            session_id=session_id,
                            assistant_response=response_content,
                            source_component="service.app",
                            user_id=user_id,
                            turn_summary=turn_summary,
                            notes=turn_notes or None,
                            primary_model=_resolve_active_model_attribution(trace_id=trace_id)[0],
                        ),
                    )
                except asyncio.CancelledError:
                    # Task cancellation is not a publish failure — no fallback
                    # append (the caller is tearing this turn down), but the
                    # waiter must still be released or it leaks until timeout.
                    release_session_write_wait(session_id)
                    raise
                except Exception as e:
                    # The client already has this answer (pushed above) —
                    # silently losing it from history/telemetry would be worse
                    # than a rare duplicate, so fall back to direct persistence
                    # instead of dropping the turn.
                    log.error(
                        "chat_stream.request_completed_publish_failed",
                        trace_id=trace_id,
                        error=sanitize_error_message(e),
                    )
                    release_session_write_wait(session_id)
                    await _append_assistant_directly()
            else:
                await _append_assistant_directly()

            # FRE-1993: the writer of the short versions starts at the end of the turn. It waits
            # for the answer row, so its plan sees this turn. A fault never reaches the turn.
            schedule_version_writer(session_uuid, trace_id)

            # FRE-2011: the facts check of the answer, in the background, after the answer. Off by default.
            # It is tied to nothing in this request and never reaches the turn. The job decides again when
            # it starts (the user's setting, an eval conversation).
            if answer_ok:
                schedule_fact_check(session_uuid, user_id, trace_id, probe_turn=probe_turn)

            # FRE-2033: the primary reads the conversation before the next question, once the writer and
            # the check above ended. It never reaches the turn, and a new turn of the session cancels it.
            schedule_early_read_after_answer(
                session_uuid, user_id, trace_id, probe_turn=probe_turn, answer_ok=answer_ok
            )

            # FRE-1997: the very last statement of the try. A cancel (Stop, a gateway shutdown) leaves
            # no stamp on the record, so "no stamp" alone would read as "ended well" and start a
            # turn in a process that stops. Only a body that ran to its end sets this.
            turn_ran_to_end = True

    except TimeoutError as e:
        if deadline.expired():
            # ADR-0143 D2: the service bound fired. Only now is the ending ``timed_out``.
            request_record.stamp_timed_out()
            await _report_background_failure(
                "chat_stream.request_task_timed_out",
                session_id=session_id,
                trace_id=trace_id,
                error=e,
            )
        else:
            # A TimeoutError from a tool, provider or database before the deadline is a
            # failure of that call, not the service bound firing.
            request_record.stamp_failed()
            await _report_background_failure(
                "chat_stream.background_failed", session_id=session_id, trace_id=trace_id, error=e
            )
    except Exception as e:
        request_record.stamp_failed()
        await _report_background_failure(
            "chat_stream.background_failed", session_id=session_id, trace_id=trace_id, error=e
        )
    finally:
        # Persist DONE to Postgres (so reconnect replay delivers it) then push
        # the trace_id-bearing close sentinel to close the live WS drain loop —
        # serialized under the per-session emit lock so the DONE seq + sentinel
        # stay ordered behind every prior live emit (FRE-518).
        from personal_agent.transport.agui.transport import emit_done  # noqa: E402

        if queued_message_ids and not user_message_appended:
            # FRE-1997: the turn took the waiting messages but ended before it stored them in the
            # conversation. Give them back as drafts, so that no message is lost.
            await _return_unstored_queue(session_id, user_id, trace_id)

        try:
            # FRE-675: a turn that ended early (a cancel, a deadline) may still hold streamed
            # text that is not sent. It goes out before DONE, so DONE keeps its place.
            unsent = current_answer_stream()
            if unsent is not None:
                await unsent.settle()
        except Exception:
            log.warning("chat_stream.answer_settle_failed", trace_id=trace_id)
        try:
            await emit_done(session_id, trace_id)
        finally:
            # FRE-1543: a turn left registered would make every later attach replay
            # from its start and report it in flight, so this runs even if DONE fails.
            if turn_after_seq is not None:
                from personal_agent.transport.agui.transport import close_turn  # noqa: E402

                close_turn(session_id)
            stop_turn_recording()
        # Release the dedup entry so the user can immediately retry on error
        # without waiting for TTL expiry (FRE-392).
        get_deduplicator().release(session_id, message, client_msg_id=client_msg_id)
        clear_first_token_clock()
        reset_probe_turn(probe_token)
        end_app_turn(app_turn_token)
        reset_owner_turn(owner_token)
        if place_token is not None:
            current_turn_place.reset(place_token)
        structlog.contextvars.clear_contextvars()
        # FRE-1997: last, with the marks reset, so that a turn that starts here has a clean context.
        await _settle_queue_at_turn_end(
            launch=TurnLaunch(
                session_id=session_id,
                user_id=user_id,
                user_email=user_email,
                user_display_name=user_display_name,
                probe_turn=probe_turn,
                client_timezone=client_timezone,
                visibility="group" if session_visibility == "group" else "private",
            ),
            trace_id=trace_id,
            request_record_started_at=request_record.started_at,
            outcome_clean=request_record.outcome is None and turn_ran_to_end,
            error_category=end_error_category,
            event_types=frozenset(str(e.get("type")) for e in turn_recorder.events),
        )


async def _announce_queued_turn(
    *, session_id: str, user_id: UUID, trace_id: str, message_ids: tuple[str, ...], text: str
) -> None:
    """Tell the client the user message of a turn that the server started (FRE-1997).

    Best effort: a failure is logged and the turn goes on.

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The turn's trace id.
        message_ids: The ids of the waiting messages that the turn took.
        text: The user message of the turn.
    """
    from personal_agent.transport.agui.transport import emit_queue_turn_started  # noqa: PLC0415

    try:
        remaining = await list_open(UUID(session_id), user_id)
        await emit_queue_turn_started(
            session_id=session_id,
            trace_id=trace_id,
            message_ids=message_ids,
            text=text,
            items=[m.as_json() for m in remaining],
        )
    except Exception:
        log.warning("queue_turn_announce_failed", trace_id=trace_id, exc_info=True)


async def _return_unstored_queue(session_id: str, user_id: UUID, trace_id: str) -> None:
    """Turn the rows of a turn that never stored its user message back into drafts (FRE-1997).

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The turn's trace id.
    """
    try:
        sid = UUID(session_id)
        returned = await revert_claim(sid, user_id, trace_id)
        log.warning("queue_claim_reverted", trace_id=trace_id, queue_reverted=returned)
        await snapshot_to_client(session_id, await list_open(sid, user_id))
    except Exception:
        log.exception("queue_claim_revert_failed", trace_id=trace_id)


def _midturn_feed(
    *, session_id: str, user_id: UUID, trace_id: str, started_at: float, probe_turn: bool
) -> tuple[MidTurnTake | None, MidTurnConfirm | None]:
    """Build how a running turn takes the messages that the owner sends meanwhile (FRE-1997).

    The orchestrator gets two callables and never imports this layer. Stage 2 is off when the
    switch is off, when the kept results are off (the cache of the local model would break), and
    for the probe identity (it reaches no queue route).

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The turn's trace id. The stored message carries it.
        started_at: The loop-clock start of the turn, for the Stop and card facts.
        probe_turn: Whether the identity is the probe identity.

    Returns:
        ``(take, confirm)``, or ``(None, None)`` when stage 2 is off for this turn.
    """
    if probe_turn or not (
        settings.queued_messages_enabled and settings.conversation_keep_tool_results
    ):
        return None, None
    from personal_agent.transport.agui.transport import emit_queued_message_read  # noqa: PLC0415
    from personal_agent.transport.agui.turn_hold import (  # noqa: PLC0415
        card_unanswered_since,
        stopped_since,
    )

    async def take(headroom_tokens: int) -> MidTurnBatch | None:
        # After Stop, or after a card that nobody answered, nothing more goes to this turn: the
        # messages stay waiting and become drafts at the end of the turn, as in stage 1.
        if stopped_since(session_id, started_at) or card_unanswered_since(session_id, started_at):
            return None
        batch = await take_running_turn(UUID(session_id), user_id, trace_id, headroom_tokens)
        if batch is not None:
            log.info("queue_midturn_taken", trace_id=trace_id, queue_taken=len(batch.ids))
            # The list changed: the taken messages cannot be edited or deleted any more. A best
            # effort. A failure here never fails the take, which is stored already.
            try:
                await snapshot_to_client(session_id, await list_open(UUID(session_id), user_id))
            except Exception:
                log.warning("queue_midturn_snapshot_failed", trace_id=trace_id, exc_info=True)
        return batch

    async def confirm(batch: MidTurnBatch) -> None:
        await mark_read(UUID(session_id), user_id, batch.ids)
        await emit_queued_message_read(
            session_id=session_id, trace_id=trace_id, message_ids=batch.ids, text=batch.text
        )

    return take, confirm


async def _settle_queue_at_turn_end(
    *,
    launch: TurnLaunch,
    trace_id: str,
    request_record_started_at: float,
    outcome_clean: bool,
    error_category: str | None,
    event_types: frozenset[str],
) -> None:
    """Decide at the end of a turn what the waiting messages do (FRE-1997).

    A no-op while ``queued_messages_enabled`` is off. Never raises.

    Args:
        launch: The identity of the turn that ended.
        trace_id: The turn's trace id. It holds the session's open mark.
        request_record_started_at: The loop-clock start of the turn, for the Stop and card facts.
        outcome_clean: The request-task record holds no ``failed`` and no ``timed_out`` stamp.
        error_category: The category of a classified error that the orchestrator returned.
        event_types: The AG-UI types of the events that the turn sent.
    """
    if not settings.queued_messages_enabled:
        return
    from personal_agent.transport.agui.turn_hold import (  # noqa: PLC0415
        card_unanswered_since,
        stopped_since,
    )

    try:
        # FRE-1997 (stage 2): a turn that ended before the call that held a message returned (Stop,
        # an error, a time-out). The message is in the conversation, so the client gets it as a
        # bubble that says only that it was sent, and the list drops it.
        closed = await settle_unread(UUID(launch.session_id), launch.user_id, trace_id)
        if closed:
            from personal_agent.transport.agui.transport import (  # noqa: PLC0415
                emit_queued_message_read,
            )

            for batch in closed:
                await emit_queued_message_read(
                    session_id=launch.session_id,
                    trace_id=trace_id,
                    message_ids=batch.ids,
                    text=batch.text,
                    read=False,
                )
            await snapshot_to_client(
                launch.session_id, await list_open(UUID(launch.session_id), launch.user_id)
            )
    except Exception:
        log.exception("queue_settle_unread_failed", trace_id=trace_id)
    try:
        await end_of_turn(
            launch=launch,
            trace_id=trace_id,
            end=TurnEnd(
                outcome_clean=outcome_clean,
                error_category=error_category,
                event_types=event_types,
                stopped=stopped_since(launch.session_id, request_record_started_at),
                card_unanswered=card_unanswered_since(launch.session_id, request_record_started_at),
            ),
        )
    except Exception:
        log.exception("queue_settle_failed", trace_id=trace_id)
    finally:
        close_mark(launch.session_id, trace_id)  # no-op when the mark moved to a new turn


async def _start_queued_turn(launch: TurnLaunch) -> str | None:
    """Take the waiting messages and start one turn with them (FRE-1997).

    Called under the session lock, from the end of a turn or from the "send drafts" route. The
    new turn gets its own root span and a trace id read from it, so that its logs, its registry
    record and its user message carry one id, and not the id of the turn that ended.

    Args:
        launch: The identity for the new turn.

    Returns:
        The new turn's trace id, or ``None`` when no message waited.
    """
    from opentelemetry import context as otel_context  # noqa: PLC0415
    from opentelemetry import trace as otel_trace  # noqa: PLC0415
    from opentelemetry.context import Context  # noqa: PLC0415

    from personal_agent.telemetry.spans import get_tracer  # noqa: PLC0415

    span = get_tracer().start_span("queued_turn", context=Context())
    token = otel_context.attach(otel_trace.set_span_in_context(span))
    try:
        trace_id = read_or_mint_trace_id()
        selection, _ = await _resolve_session_selection(
            launch.session_id, None, launch.user_id, trace_id=trace_id
        )
        effort, _ = await _resolve_session_effort(launch.session_id, None, launch.user_id)
        # FRE-674: a queued message takes the value of its conversation, never a new one.
        # The launch carries the choice of the turn before it: when that turn failed before the
        # row existed, a conversation that the user chose as group stays group.
        conversation_visibility = await _resolve_session_visibility(
            launch.session_id, launch.visibility, launch.user_id
        )
        session_uuid = UUID(launch.session_id)
        batch = await claim_waiting(session_uuid, launch.user_id, trace_id)
        if not batch:
            return None
        attachments = merged_attachments(batch)
        # The place of the newest send: the owner is there now. A zone that no send carried falls
        # back to the zone of the turn that ended. A position is never carried over.
        batch_zone, batch_position = newest_place(batch)
        # FRE-2034: a Stop of the turn that ended must not reach this one.
        from personal_agent.transport.agui.ws_endpoint import clear_cancel_flag  # noqa: PLC0415

        clear_cancel_flag(launch.session_id)
        try:
            get_request_task_registry().spawn(
                _process_chat_stream_background(
                    session_id=launch.session_id,
                    message=joined_text(batch),
                    primary_selection_key=selection,
                    seshat_effort=effort,
                    user_id=launch.user_id,
                    trace_id=trace_id,
                    user_email=launch.user_email,
                    user_display_name=launch.user_display_name,
                    attachments_json=json.dumps(attachments) if attachments else None,
                    client_timezone=batch_zone or launch.client_timezone,
                    client_position=batch_position,
                    probe_turn=launch.probe_turn,
                    queued_message_ids=tuple(m.id for m in batch),
                    session_visibility=conversation_visibility,
                ),
                trace_id=trace_id,
                session_id=launch.session_id,
            )
        except Exception:
            await revert_claim(session_uuid, launch.user_id, trace_id)
            raise
        log.info("chat_stream.queued_turn_launched", trace_id=trace_id, queue_taken=len(batch))
        return trace_id
    finally:
        span.end()
        otel_context.detach(token)


register_turn_starter(_start_queued_turn)


def _parse_db_host_port(database_url: str) -> tuple[str, int]:
    """Extract host and port from a SQLAlchemy database URL.

    Args:
        database_url: Full database URL (e.g. postgresql+asyncpg://user:pw@host:5432/db)

    Returns:
        Tuple of (host, port).
    """
    parsed = urlparse(database_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    return host, port


async def _preflight_check_tcp(service: str, host: str, port: int) -> None:
    """Attempt a raw TCP connection to verify a service is reachable before startup.

    Args:
        service: Human-readable service name for log/error messages.
        host: Hostname or IP address to connect to.
        port: TCP port to connect to.

    Raises:
        RuntimeError: If the service is not reachable within 2 seconds, with an
            actionable message directing the developer to run 'make infra-up'.
    """
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=2.0)
        writer.close()
        await writer.wait_closed()
    except (OSError, asyncio.TimeoutError) as e:
        log.error(
            "startup_preflight_failed",
            service=service,
            host=host,
            port=port,
            remedy="Run 'make infra-up' to start required Docker services",
            error=str(e),
        )
        raise RuntimeError(
            f"{service} at {host}:{port} is unreachable — "
            f"run 'make infra-up' to start Docker services."
        ) from e


async def _shutdown_es_delivery(handler: ElasticsearchHandler) -> None:
    """Deregister Elasticsearch producers, then drain and detach the handler.

    The service's own Elasticsearch teardown seam, called last in the lifespan's
    shutdown (FRE-1056). Producers are deregistered first so nothing new is
    scheduled, then ``detach_elasticsearch_handler`` drains whatever is already
    queued before the client closes — the guarantee FRE-1055 built the drain
    for, which this lifespan previously did not use.

    Deregistering here rather than earlier in shutdown is deliberate: a
    Captain's Log write issued during teardown is queued and drained rather than
    dropped, and one function means one seam to prove rather than an ordering
    spread across sixty lines.

    Args:
        handler: The connected Elasticsearch handler owned by the lifespan.
    """
    from personal_agent.captains_log.capture import (
        set_default_es_handler as set_capture_es_handler,
    )
    from personal_agent.captains_log.manager import CaptainLogManager
    from personal_agent.telemetry import detach_elasticsearch_handler

    set_capture_es_handler(None)
    CaptainLogManager.set_default_es_handler(None)
    set_es_indexer(None)
    await detach_elasticsearch_handler(handler)


def _connected_es_logger() -> ElasticsearchLogger | None:
    """Return the Elasticsearch logger of the gateway handler while it is connected (FRE-1851).

    The brainstem scheduler calls this at each use, so it follows a handler that attaches late
    (FRE-361) and lets go of one that was closed at shutdown. ``connect()`` sets the client
    before the server has answered, so ``_connected`` is the check, not the client.

    Returns:
        The logger, or ``None`` when there is no handler or it is not connected.
    """
    handler = es_handler
    if handler is None or not handler._connected:
        return None
    return handler.es_logger


async def _wire_es_handler(app: FastAPI, handler: ElasticsearchHandler) -> None:
    """Wire a connected Elasticsearch handler into logging and Captain's Log (FRE-361).

    The lifespan calls this after its first attach. The background retry
    (``telemetry.es_attach.retry_es_attach``) calls it after a later one, so a gateway that
    started before Elasticsearch accepted it logs to Elasticsearch without a restart.

    Args:
        app: The application. ``app.state.es_client`` is set for the request handlers.
        handler: The connected handler.
    """
    add_elasticsearch_handler(handler)
    set_es_indexer(build_es_indexer_from_handler(handler))
    app.state.es_client = handler.es_logger.client
    log.info("elasticsearch_logging_enabled")

    # Captain's Log → ES indexing (Phase 2.3): pass handler during lifespan
    from personal_agent.captains_log.capture import (
        set_default_es_handler as set_capture_es_handler,
    )
    from personal_agent.captains_log.manager import CaptainLogManager

    set_capture_es_handler(handler)
    CaptainLogManager.set_default_es_handler(handler)
    log.info("captains_log_es_indexing_enabled")

    # Captain's Log ES backfill (FRE-30): one replay pass on attach
    try:
        from personal_agent.captains_log.backfill import run_backfill

        # context=contextvars.Context() — see the cost-gate tasks in the lifespan.
        asyncio.create_task(run_backfill(handler.es_logger), context=contextvars.Context())
    except Exception as e:
        log.warning("captains_log_backfill_startup_failed", error=str(e))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan management."""
    global \
        es_handler, \
        es_attach_task, \
        memory_service, \
        scheduler, \
        metrics_daemon, \
        mcp_adapter, \
        consumer_runner, \
        freshness_consumer, \
        cost_gate, \
        cost_gate_reaper_task, \
        cost_gate_snapshotter_task, \
        cost_gate_silence_monitor_task, \
        sandbox_reaper_task, \
        session_workspace_reaper_task, \
        model_list_refresh_task, \
        dev_job_supervisor

    # Startup
    log.info("service_starting")

    # FRE-361: the cloud gateway needs its own Elasticsearch user. Refuse at once, with a fixed
    # message, before any store is touched. A plain check, not a pydantic validator: the error of a
    # validator prints a tail of the raw settings.
    from personal_agent.telemetry.es_client import require_es_credentials

    require_es_credentials(settings)

    # FRE-1732: the bash child runs as nobody, and it keeps its workspace.
    from personal_agent.tools.primitives._child_workspace import prepare_workspace

    await asyncio.to_thread(prepare_workspace)

    # OTel tracer provider bootstrap (ADR-0129 D4/D5): registers the process-wide
    # tracer provider and attaches the Collector exporter (FRE-1070). Must run
    # before the first request, so the root-span middleware below has a real
    # provider to draw tracers from.
    from personal_agent.telemetry.otel_bootstrap import configure_tracing

    provider = configure_tracing(
        service_name=settings.agent_id or "personal-agent",
        otlp_endpoint=settings.otel_exporter_endpoint,
    )
    startup_span, startup_token, startup_cv_tokens = open_root_span(
        "startup", tracer=provider.get_tracer(__name__)
    )
    try:
        # Vision-capability drift guard (ADR-0101 §5; FRE-734): log which roles are
        # vision-capable in the active config and warn if an expected production role
        # is not flagged. Non-fatal — surfaces config-parity drift in the boot logs so
        # it is caught here, not by a user on a broken image turn.
        from personal_agent.config.model_loader import check_vision_capabilities

        check_vision_capabilities()

        # ADR-0157 D3: load the Seshat effort presets once and refuse to start on an invalid
        # file, a level above the round ceiling or a set thoroughness map. Fatal by design.
        from personal_agent.config.seshat_effort import get_seshat_effort

        get_seshat_effort()

        # FRE-1614: the 7-day retention of prompt debug captures runs at every start,
        # so old private files go even when capture is off or the gateway is idle.
        from personal_agent.telemetry.prompt_debug import prune_captures_at_startup

        await prune_captures_at_startup()

        # Pre-flight: verify PostgreSQL is reachable before attempting any DB operations
        pg_host, pg_port = _parse_db_host_port(settings.database_url)
        await _preflight_check_tcp("PostgreSQL", pg_host, pg_port)

        # Initialize database
        await init_db()
        log.info("database_initialized")

        # FRE-1722: the stored setting overrides win over the config files from the first turn.
        from personal_agent.service.settings_edit import load_overrides_at_startup

        await load_overrides_at_startup()

        # Served-catalog drift guard (ADR-0145 D5): compare each local deployment's
        # declared context_length/quantization against what its provider currently
        # serves and warn-log a mismatch. Fire-and-forget, not awaited: the probe hits
        # the owner's Mac over the SLM tunnel, which is not always on, and startup must
        # never wait on (or fail over) a laptop being asleep. It starts after the overrides
        # load, because it reads slm_base_url and the catalog (FRE-1724).
        from personal_agent.llm_client.provider_health import log_served_catalog_drift

        asyncio.create_task(log_served_catalog_drift(), context=contextvars.Context())

        # FRE-1816: record the served-model list at once, not at the first scheduler tick (which
        # can come minutes after start). Fire-and-forget like the drift guard above: the owner's
        # Mac may be asleep, and an unread list simply leaves local models unoffered.
        from personal_agent.config import load_model_config as _load_catalog
        from personal_agent.llm_client.offered_models import refresh_local_served

        asyncio.create_task(refresh_local_served(_load_catalog()), context=contextvars.Context())

        # FRE-1816: read each cloud provider's own model list at start and every few hours,
        # so the pickers drop an entry that a provider no longer lists. Background only: a
        # slow or failing list never touches the card path, which reads the cache.
        from personal_agent.llm_client.offered_models import run_cloud_list_refresh_loop

        model_list_refresh_task = asyncio.create_task(
            run_cloud_list_refresh_loop(), context=contextvars.Context()
        )

        # Route-trace ledger (FRE-452 / ADR-0088 D6): direct durable observability sink.
        # Connect early so every turn's terminal write has a pool; non-fatal on failure.
        from personal_agent.observability.route_trace import get_route_trace_ledger

        await get_route_trace_ledger().connect()

        # Cost tracker singleton (FRE-988): connect the shared pool once at startup
        # rather than paying asyncpg.create_pool() setup on the first priced call.
        # connect() is idempotent, so a call site's own connect() later is a no-op.
        from personal_agent.llm_client.cost_tracker import get_cost_tracker_service

        await get_cost_tracker_service().connect()

        # Cost Check Gate (ADR-0065 / FRE-305): atomic Postgres-backed reservation
        # primitive in front of every paid LLM call. Loaded here so the
        # subsequent service-init code can already issue paid calls if needed.
        try:
            from personal_agent.cost_gate import (
                CostGate,
                load_budget_config,
                run_counter_snapshotter,
                run_reaper,
                set_default_gate,
                sync_budget_policies_to_db,
                validate_role_totality,
            )

            budget_config = load_budget_config()
            # FRE-989: refuse to serve on a config whose roles, caps and resolver
            # map disagree. budget.yaml is a RUNTIME file baked into the image, so
            # the CI guard validates the tree, not the container that ships — a
            # drifted deploy would otherwise mis-bill silently for the life of the
            # process, which is exactly how `study` billed main_inference unnoticed.
            validate_role_totality(budget_config)
            cost_gate = CostGate(config=budget_config, db_url=settings.database_url)
            await cost_gate.connect()
            set_default_gate(cost_gate)
            # Mirror the enforced caps into budget_policies (FRE-1209), so a stored
            # cap override survives this copy (FRE-1723): before FRE-1209 the
            # table sat permanently empty and defeated the Cost & Budget
            # dashboard's utilisation panel. Fail-open — enforcement does not
            # consult this table, so a DB hiccup here must not block startup.
            try:
                assert cost_gate.pool is not None
                await sync_budget_policies_to_db(cost_gate.config, cost_gate.pool)
            except Exception as sync_exc:  # noqa: BLE001
                log.error(
                    "budget_policies_sync_failed",
                    error=str(sync_exc),
                    remedy=(
                        "budget_policies audit table may be stale; enforcement is "
                        "unaffected (it does not read this table)."
                    ),
                    exc_info=True,
                )
            # context=contextvars.Context() (ADR-0129 D3, FRE-1069): this task
            # outlives the startup root span above — a bare create_task() would
            # copy the span (and its bound `kind`) into the task's own context at
            # creation time, so it would keep stamping every log line with a dead
            # span's identity for the rest of the process's life once that span
            # closes at the end of this try/finally.
            cost_gate_reaper_task = asyncio.create_task(
                run_reaper(cost_gate), context=contextvars.Context()
            )
            # Cap-utilization snapshot emitter (FRE-547): mirrors budget_counters to
            # ES so the Cost & Budget dashboard can render utilization vs caps. The
            # snapshotter sleeps before its first emit, so the ES log handler
            # (attached below) is wired before any snapshot fires.
            cost_gate_snapshotter_task = asyncio.create_task(
                run_counter_snapshotter(cost_gate), context=contextvars.Context()
            )
            log.info(
                "cost_gate_initialized",
                roles=len(budget_config.roles),
                caps=len(budget_config.caps),
            )

            # Config-owned model pricing (ADR-0101 §8b / FRE-691): push per-token
            # rates from models.yaml into litellm.model_cost so cloud cost —
            # including image (vision) tokens — reconciles deterministically and
            # non-zero, independent of litellm's shipped registry. Fail-open: on
            # error the shipped registry still prices known ids; log loudly.
            try:
                from personal_agent.config.model_loader import load_model_config
                from personal_agent.llm_client.pricing import register_model_pricing

                register_model_pricing(load_model_config())
            except Exception as pricing_exc:  # noqa: BLE001
                log.error(
                    "model_pricing_registration_failed",
                    error=str(pricing_exc),
                    remedy="Cloud cost falls back to litellm's shipped registry; verify models config.",
                    exc_info=True,
                )
        except Exception as e:
            # Failing to initialise the gate is fatal — without it, paid calls
            # would fall back to the unprotected advisory check the gate replaces.
            log.error(
                "cost_gate_init_failed",
                error=str(e),
                remedy="Verify config/governance/budget.yaml and DB connectivity.",
                exc_info=True,
            )
            raise

        # Connect to Elasticsearch and integrate with logging
        es_handler = ElasticsearchHandler(
            settings.elasticsearch_url, index_prefix=settings.elasticsearch_index_prefix
        )
        if await es_handler.connect():
            await _wire_es_handler(app, es_handler)
        else:
            # FRE-361: a refusal at this moment (Elasticsearch still starting, or a 401) used to
            # lose Elasticsearch logging until the next restart. Retry in the background, as the
            # dev broker does. Startup does not wait for it. The brainstem scheduler reads the
            # client through ``_connected_es_logger`` (FRE-1851), so it follows this attach.
            from personal_agent.telemetry.es_attach import retry_es_attach

            es_attach_task = asyncio.create_task(
                retry_es_attach(es_handler, lambda handler: _wire_es_handler(app, handler)),
                context=contextvars.Context(),
            )
            log.warning("elasticsearch_attach_retrying")

        # main_inference silence monitor (FRE-1117): flags a day where a
        # cloud-selected primary session booked nothing to the lane — see
        # cost_gate/silence_monitor.py for why that, and only that, is worth a
        # human's attention. Started here, after the ES handler is wired above
        # (not inside the cost-gate try/except further up): its first post-restart
        # check runs almost immediately (unlike the snapshotter's sleep-first — see
        # snapshotter.py), so starting it before ES is attached risks a finding
        # landing in file/console only and never reaching the dashboard. A
        # pricing-registration failure earlier must not skip this monitor either,
        # hence its own independent try.
        try:
            from personal_agent.config.model_loader import load_model_config
            from personal_agent.cost_gate import run_silence_monitor

            # context=contextvars.Context() — see the cost-gate tasks above.
            cost_gate_silence_monitor_task = asyncio.create_task(
                run_silence_monitor(load_model_config()), context=contextvars.Context()
            )
        except Exception as silence_exc:  # noqa: BLE001
            log.error(
                "main_inference_silence_monitor_startup_failed",
                error=str(silence_exc),
                remedy="Verify config/models.yaml; the monitor stays off until next restart.",
                exc_info=True,
            )

        # Sandbox container reaper (FRE-1462): backstop for run_python (and any
        # future sandboxed tool) leaving a Docker container running past its
        # turn — two containers survived 2+ days undetected before this ticket.
        # Started here, after the ES handler is wired above, for the same
        # reason as the silence monitor: its first sweep can fire almost
        # immediately, and a reaped-orphan record is only useful (AC-4) if it
        # reaches ES rather than file/console only.
        try:
            from personal_agent.tools.primitives.sandbox import run_sandbox_reaper

            sandbox_reaper_task = asyncio.create_task(
                run_sandbox_reaper(), context=contextvars.Context()
            )
        except Exception as sandbox_reaper_exc:  # noqa: BLE001
            log.error(
                "sandbox_reaper_startup_failed",
                error=str(sandbox_reaper_exc),
                remedy="Orphaned sandbox containers will not be auto-reaped until next restart.",
                exc_info=True,
            )

        # Session workspace reaper (FRE-1862): removes the workspace folders that no session used
        # for session_workspace_retention_days.
        try:
            from personal_agent.tools.primitives.session_workspace import (
                run_session_workspace_reaper,
            )

            session_workspace_reaper_task = asyncio.create_task(
                run_session_workspace_reaper(), context=contextvars.Context()
            )
        except Exception as workspace_reaper_exc:  # noqa: BLE001
            log.error(
                "session_workspace_reaper_startup_failed",
                error=str(workspace_reaper_exc),
                remedy="Expired session workspaces will not be removed until next restart.",
                exc_info=True,
            )

        # Dev-agent job supervisor (ADR-0159 D9.4, FRE-1684). It lives in the gateway process so
        # its job events reach a connected client. Off unless AGENT_DEV_AGENT_SUPERVISOR_ENABLED.
        if settings.dev_agent_supervisor_enabled:
            try:
                from personal_agent.dev_agent.gateway import start_supervisor

                dev_job_supervisor = await start_supervisor()
            except Exception as dev_job_exc:  # noqa: BLE001
                log.error(
                    "dev_job_supervisor_startup_failed",
                    error=str(dev_job_exc),
                    remedy="No dev-agent job runs or recovers until the next restart.",
                    exc_info=True,
                )

        # Connect to Neo4j (if enabled) — non-fatal, matches ES graceful-degradation pattern
        if settings.enable_memory_graph:
            try:
                memory_service = MemoryService()
                await memory_service.connect()
                log.info("memory_service_initialized")
                # Ensure Neo4j vector index exists for embedding search (idempotent)
                try:
                    await memory_service.ensure_vector_index()
                    log.info("neo4j_vector_index_ensured")
                except Exception as idx_e:
                    log.warning("neo4j_vector_index_setup_failed", error=str(idx_e))
                # Ensure Neo4j full-text index for the lexical recall arm (ADR-0104 /
                # FRE-723). Idempotent; needed even while the arm is flag-dark, else
                # the index never exists to enable it against later.
                try:
                    await memory_service.ensure_fulltext_index()
                    log.info("neo4j_fulltext_index_ensured")
                except Exception as ft_e:
                    log.warning("neo4j_fulltext_index_setup_failed", error=str(ft_e))
                # Ensure the full-text index over the original messages of a turn (FRE-2001).
                # Idempotent; built at every start, whatever memory_search_passages_enabled says,
                # so that the switch can go on at any time.
                try:
                    await memory_service.ensure_message_fulltext_index()
                    log.info("neo4j_message_fulltext_index_ensured")
                except Exception as mft_e:
                    log.warning("neo4j_message_fulltext_index_setup_failed", error=str(mft_e))
                # The id constraint and the full-text index of the :Fact nodes (FRE-2002).
                # Idempotent; built at every start, whatever memory_facts_enabled says.
                try:
                    await memory_service.ensure_fact_indexes()
                    log.info("neo4j_fact_indexes_ensured")
                except Exception as fi_e:
                    log.warning("neo4j_fact_indexes_setup_failed", error=str(fi_e))
                # Ensure Entity.class index (ADR-0115 D2 persistence seam / FRE-864).
                # Idempotent; needed so recall can predicate on class once dispatch/ranking
                # (FRE-728 / the ADR-0104 arm) consume it.
                try:
                    await memory_service.ensure_entity_class_index()
                    log.info("neo4j_entity_class_index_ensured")
                except Exception as cls_idx_e:
                    log.warning("neo4j_entity_class_index_setup_failed", error=str(cls_idx_e))
                # Ensure Session.session_id index (ADR-0124 Phase 1 / FRE-948). Idempotent;
                # the session-browser digest read makes this label scan user-facing and
                # unconditional on every session-list page load.
                try:
                    await memory_service.ensure_session_id_index()
                    log.info("neo4j_session_id_index_ensured")
                except Exception as sid_idx_e:
                    log.warning("neo4j_session_id_index_setup_failed", error=str(sid_idx_e))
                # Ensure Turn.session_id index (FRE-992). Idempotent; the digest sweep
                # counts a session's Turn nodes on every pass to decide whether its
                # captures were read whole, and link_session_turns already matches Turn by
                # session_id — both are label scans without it.
                try:
                    await memory_service.ensure_turn_session_id_index()
                    log.info("neo4j_turn_session_id_index_ensured")
                except Exception as turn_idx_e:
                    log.warning("neo4j_turn_session_id_index_setup_failed", error=str(turn_idx_e))
                # Ensure Turn.user_id index (FRE-1119). Idempotent; recall_personal_history's
                # property-authoritative reachability match is a full label scan without it —
                # profiled live at 31,019 DB hits vs. 75 for the indexed edge traversal it falls
                # back to.
                try:
                    await memory_service.ensure_turn_user_id_index()
                    log.info("neo4j_turn_user_id_index_ensured")
                except Exception as turn_uid_idx_e:
                    log.warning("neo4j_turn_user_id_index_setup_failed", error=str(turn_uid_idx_e))
                # Ensure the :Location point and (latitude, longitude) indexes (FRE-1884).
                # Idempotent and additive; the label holds a few hundred nodes.
                try:
                    await memory_service.ensure_location_indexes()
                    log.info("neo4j_location_indexes_ensured")
                except Exception as loc_idx_e:
                    log.warning("neo4j_location_indexes_setup_failed", error=str(loc_idx_e))
                # Ensure Source.source_id uniqueness (ADR-0098 Amendment A4b / FRE-1346).
                # Idempotent; a plain MERGE guarantees existence but not uniqueness under
                # concurrency, and a duplicated :Source would read as two distinct sources
                # corroborating one fact.
                try:
                    await memory_service.ensure_source_id_constraint()
                    log.info("neo4j_source_id_constraint_ensured")
                except Exception as src_c_e:
                    log.warning("neo4j_source_id_constraint_setup_failed", error=str(src_c_e))
                # Bootstrap owner identity (FRE-213 / ADR-0052) — idempotent, no-op when empty
                if settings.owner_name and settings.agent_owner_email:
                    try:
                        async with AsyncSessionLocal() as db:
                            owner_user_id = await get_or_create_user_by_email(
                                db, settings.agent_owner_email
                            )
                        await memory_service.bootstrap_owner_identity(
                            agent_id=settings.agent_id,
                            user_id=owner_user_id,
                            email=settings.agent_owner_email,
                            name=settings.owner_name,
                        )
                    except Exception as boot_e:
                        log.warning("owner_bootstrap_failed", error=str(boot_e))
                # Seed display names for non-owner CF Access users (FRE-344)
                for _email, _display_name in settings.user_display_names.items():
                    try:
                        async with AsyncSessionLocal() as db:
                            _uid = await upsert_display_name_for_email(db, _email, _display_name)
                        local_part = _email.split("@")[0]
                        await memory_service.update_person_name_if_default(
                            user_id=_uid,
                            current_default=local_part,
                            new_name=_display_name,
                        )
                        log.info("display_name_seeded", email=_email)
                    except Exception as seed_e:
                        log.warning("display_name_seed_failed", email=_email, error=str(seed_e))
            except Exception as e:
                log.warning(
                    "memory_service_connect_failed",
                    error=str(e),
                    remedy="Neo4j may not be running. Run 'make infra-up'.",
                )
                memory_service = None

        # Sysgraph (ADR-0105 D9/FRE-721): one process-level connected repository, shared
        # via set_default_sysgraph_repo so the per-turn Captain's Log reflection path
        # (orchestrator/executor.py -> captains_log/reflection.py) never opens a fresh
        # asyncpg pool on every single turn. Best-effort — a connect failure must never
        # block startup; the shared getter simply returns None (feature degrades open).
        try:
            sysgraph_repo = SysgraphRepository(settings.sysgraph_database_url)
            await sysgraph_repo.connect()
            set_default_sysgraph_repo(sysgraph_repo)
            log.info("sysgraph_shared_repo_initialized")
        except Exception as sysgraph_e:
            log.warning("sysgraph_shared_repo_connect_failed", error=str(sysgraph_e))
    finally:
        close_root_span(startup_span, startup_token, startup_cv_tokens)

    metrics_daemon = MetricsDaemon(
        poll_interval_seconds=settings.metrics_daemon_poll_interval_seconds,
        es_emit_interval_seconds=settings.metrics_daemon_es_emit_interval_seconds,
        buffer_size=settings.metrics_daemon_buffer_size,
    )
    await metrics_daemon.start()
    app.state.metrics_daemon = metrics_daemon
    set_global_metrics_daemon(metrics_daemon)

    # Event bus (ADR-0041): Redis Streams or NoOpBus based on feature flag
    from personal_agent.events.bus import NoOpBus, set_global_event_bus
    from personal_agent.events.consumer import ConsumerRunner

    if settings.event_bus_enabled:
        try:
            from personal_agent.events.redis_backend import RedisStreamBus

            redis_bus = await RedisStreamBus.connect()
            set_global_event_bus(redis_bus)
            log.info("event_bus_redis_initialized")
        except Exception as e:
            log.warning(
                "event_bus_redis_connect_failed",
                error=str(e),
                remedy="Falling back to NoOpBus. Polling continues as normal.",
            )
            set_global_event_bus(NoOpBus())
    else:
        set_global_event_bus(NoOpBus())
        log.info("event_bus_disabled_using_noop")

    # ADR-0055: wire bus producers into brainstem singletons so metrics.sampled
    # and mode.transition events flow through the event bus from this point on.
    # MetricsDaemon is created above without a bus (bus wasn't ready yet); inject
    # now that the bus is resolved.  ModeManager singleton is created here for
    # the first time so it receives the bus in its constructor.
    from personal_agent.events.bus import get_event_bus as _get_event_bus_for_wiring

    _wiring_bus = _get_event_bus_for_wiring()
    # Inject bus into the already-running MetricsDaemon singleton.
    if metrics_daemon is not None:
        metrics_daemon._event_bus = _wiring_bus  # noqa: SLF001
    # Boot ModeManager singleton with bus so mode.transition events are published.
    get_mode_manager(event_bus=_wiring_bus)
    log.info("brainstem_bus_producers_wired", bus_type=type(_wiring_bus).__name__)

    # LinearClient: key-based, no gateway dependency (FRE-243 follow-up of FRE-224).
    if settings.linear_api_key:
        from personal_agent.captains_log.linear_client import LinearClient

        linear_client = LinearClient()
    else:
        linear_client = None
        log.warning(
            "linear_client_unavailable",
            reason="AGENT_LINEAR_API_KEY not set — promotion and feedback polling disabled",
        )

    # Start Brainstem scheduler for second brain, lifecycle, and/or insights tasks.
    if (
        settings.enable_second_brain
        or settings.data_lifecycle_enabled
        or settings.insights_enabled
        or settings.freshness_enabled
        or getattr(settings, "quality_monitor_enabled", True)
        or getattr(settings, "promotion_pipeline_enabled", True)
        or getattr(settings, "feedback_polling_enabled", True)
    ):
        # FRE-1851: a getter, not a copy of the client. The handler may attach after this point.
        scheduler = BrainstemScheduler(
            es_logger_getter=_connected_es_logger,
            memory_service=memory_service,
            metrics_daemon=metrics_daemon,
            linear_client=linear_client,
        )
        await scheduler.start()
        log.info("brainstem_scheduler_started")

    # Wire event bus consumers (ADR-0041 Phase 1 + Phase 2 / FRE-158, Phase 3 / FRE-159)
    from personal_agent.events.bus import get_event_bus
    from personal_agent.events.consumers.error_monitor import ErrorMonitorConsumer
    from personal_agent.events.consumers.freshness_consumer import FreshnessConsumer
    from personal_agent.events.models import (
        CG_CAPTAIN_LOG,
        CG_CONSOLIDATOR,
        CG_ERROR_MONITOR,
        CG_FEEDBACK,
        CG_FRESHNESS,
        CG_INSIGHTS,
        CG_MODE_CONTROLLER,
        CG_PROMOTION,
        CG_SESSION_WRITER,
        CG_TURN_PROJECTOR,
        STREAM_CONSOLIDATION_COMPLETED,
        STREAM_CONTEXT_COMPACTION_QUALITY_POOR,
        STREAM_ERRORS_PATTERN_DETECTED,
        STREAM_FEEDBACK_RECEIVED,
        STREAM_MEMORY_ACCESSED,
        STREAM_MEMORY_ENTITIES_UPDATED,
        STREAM_METRICS_SAMPLED,
        STREAM_MODE_TRANSITION,
        STREAM_PROMOTION_ISSUE_CREATED,
        STREAM_REQUEST_CAPTURED,
        STREAM_REQUEST_COMPLETED,
        STREAM_TURN_OBSERVED,
        EventBase,
    )
    from personal_agent.events.pipeline_handlers import (
        build_compaction_quality_captain_log_handler,
        build_consolidation_insights_handler,
        build_consolidation_promotion_handler,
        build_error_pattern_captain_log_handler,
        build_feedback_insights_handler,
        build_feedback_suppression_handler,
        build_promotion_captain_log_handler,
    )
    from personal_agent.events.redis_backend import RedisStreamBus
    from personal_agent.events.request_completed_handlers import (
        build_session_writer_handler,
    )

    active_bus = get_event_bus()
    if isinstance(active_bus, RedisStreamBus):
        if scheduler is not None:

            async def _on_request_captured(event: EventBase) -> None:
                """Route request.captured events to the scheduler."""
                if scheduler is not None:
                    await scheduler.on_request_captured(
                        trace_id=getattr(event, "trace_id", "unknown"),
                        session_id=getattr(event, "session_id", "unknown"),
                    )

            await active_bus.subscribe(
                stream=STREAM_REQUEST_CAPTURED,
                group=CG_CONSOLIDATOR,
                consumer_name="consolidator-0",
                handler=_on_request_captured,
            )

        # Phase 2 — request.completed consumers
        await active_bus.subscribe(
            stream=STREAM_REQUEST_COMPLETED,
            group=CG_SESSION_WRITER,
            consumer_name="session-writer-0",
            handler=build_session_writer_handler(),
        )

        # Phase 3 — pipeline decoupling consumers
        await active_bus.subscribe(
            stream=STREAM_CONSOLIDATION_COMPLETED,
            group=CG_INSIGHTS,
            consumer_name="insights-0",
            handler=build_consolidation_insights_handler(
                memory_service=memory_service,
                event_bus=active_bus,
            ),
        )
        await active_bus.subscribe(
            stream=STREAM_CONSOLIDATION_COMPLETED,
            group=CG_PROMOTION,
            consumer_name="promotion-0",
            handler=build_consolidation_promotion_handler(linear_client=linear_client),
        )
        await active_bus.subscribe(
            stream=STREAM_PROMOTION_ISSUE_CREATED,
            group=CG_CAPTAIN_LOG,
            consumer_name="captain-log-0",
            handler=build_promotion_captain_log_handler(),
        )
        await active_bus.subscribe(
            stream=STREAM_FEEDBACK_RECEIVED,
            group=CG_INSIGHTS,
            consumer_name="insights-feedback-0",
            handler=build_feedback_insights_handler(),
        )
        await active_bus.subscribe(
            stream=STREAM_FEEDBACK_RECEIVED,
            group=CG_FEEDBACK,
            consumer_name="feedback-suppression-0",
            handler=build_feedback_suppression_handler(),
        )

        # Phase 4 — memory access tracking (FRE-164 / ADR-0042 Step 4)
        _settings = get_settings()
        freshness_consumer = FreshnessConsumer(
            batch_window_seconds=_settings.freshness_consumer_batch_window_seconds,
            batch_max_events=_settings.freshness_consumer_batch_max_events,
        )
        await freshness_consumer.start()
        await active_bus.subscribe(
            stream=STREAM_MEMORY_ACCESSED,
            group=CG_FRESHNESS,
            consumer_name="freshness-access-0",
            handler=freshness_consumer.handle,
        )

        # memory.entities_updated events are informational at this phase — no-op ACK
        async def _noop_freshness_entities(event: EventBase) -> None:
            pass

        await active_bus.subscribe(
            stream=STREAM_MEMORY_ENTITIES_UPDATED,
            group=CG_FRESHNESS,
            consumer_name="freshness-entities-0",
            handler=_noop_freshness_entities,
        )

        # ADR-0088: cg:turn-projector — the sole emitter of turn_status (FRE-513).
        # Consumes stream:turn.observed and projects the live meter. Live-only; under
        # NoOpBus (not RedisStreamBus) this block is skipped and the durable route-trace
        # + api_costs writes still happen (ADR-0088 D8). FRE-507: the resulting dark meter
        # is accepted graceful degradation (no in-band fallback — see projector.py docstring).
        if settings.turn_projector_enabled:
            from personal_agent.observability.route_trace import get_route_trace_ledger
            from personal_agent.observability.topology.projector import (
                SessionHydration,
                TurnObservationProjector,
            )

            _ledger = get_route_trace_ledger()

            async def _hydrate_session(session_id: str) -> SessionHydration:
                costs = await _ledger.fetch_session_costs_by_trace(session_id)
                # B/D/A compaction identity sets start carry-only — no durable substrate
                # query yet; a follow-up ticket will wire ES/JSONL reads (ADR-0092 §D4).
                return SessionHydration(costs=costs)

            _turn_projector = TurnObservationProjector(hydration_source=_hydrate_session)
            await active_bus.subscribe(
                stream=STREAM_TURN_OBSERVED,
                group=CG_TURN_PROJECTOR,
                consumer_name="turn-projector-0",
                handler=_turn_projector.handle,
            )
            log.info("turn_projector_registered", consumer_group=CG_TURN_PROJECTOR)

        # ADR-0055: cg:mode-controller — receives metrics.sampled and
        # mode.transition events, drives ModeManager.evaluate_transitions().
        if settings.mode_controller_enabled:
            _mode_controller = get_mode_controller()
            await active_bus.subscribe(
                stream=STREAM_METRICS_SAMPLED,
                group=CG_MODE_CONTROLLER,
                consumer_name="mode-controller-0",
                handler=_mode_controller.handle,
            )
            await active_bus.subscribe(
                stream=STREAM_MODE_TRANSITION,
                group=CG_MODE_CONTROLLER,
                consumer_name="mode-controller-transition-0",
                handler=_mode_controller.handle,
            )
            log.info("mode_controller_registered", consumer_group=CG_MODE_CONTROLLER)

        # ADR-0056: cg:error-monitor — scans ES on consolidation.completed,
        # dual-writes EP-*.json and stream:errors.pattern_detected events.
        # cg:captain-log subscribed to stream:errors.pattern_detected for CL entry.
        if settings.error_monitor_enabled:
            from personal_agent.telemetry.error_monitor import ErrorMonitor
            from personal_agent.telemetry.queries import TelemetryQueries

            _shared_es = (
                es_handler.es_logger.client
                if es_handler is not None and getattr(es_handler, "_connected", False)
                else None
            )
            _error_queries = TelemetryQueries(es_client=_shared_es)
            _error_monitor = ErrorMonitor(
                queries=_error_queries,
                bus=active_bus,
                window_hours=settings.error_monitor_window_hours,
                min_occurrences=settings.error_monitor_min_occurrences,
                max_patterns_per_scan=settings.error_monitor_max_patterns_per_scan,
            )
            _error_monitor_consumer = ErrorMonitorConsumer(
                monitor=_error_monitor,
                enabled=True,
            )
            await active_bus.subscribe(
                stream=STREAM_CONSOLIDATION_COMPLETED,
                group=CG_ERROR_MONITOR,
                consumer_name="error-monitor-0",
                handler=_error_monitor_consumer.handle,
            )
            _ep_cl_handler = build_error_pattern_captain_log_handler()
            await active_bus.subscribe(
                stream=STREAM_ERRORS_PATTERN_DETECTED,
                group=CG_CAPTAIN_LOG,
                consumer_name="captain-log-error-pattern-0",
                handler=_ep_cl_handler,
            )
            log.info(
                "error_monitor_registered",
                consumer_group=CG_ERROR_MONITOR,
                window_hours=settings.error_monitor_window_hours,
                min_occurrences=settings.error_monitor_min_occurrences,
            )

        # ADR-0059 — Context Quality Stream (FRE-249).
        # cg:captain-log subscribes to stream:context.compaction_quality_poor;
        # each per-incident event becomes a CaptainLogEntry(KNOWLEDGE_QUALITY,
        # ORCHESTRATOR). Emission gate is the producer-side flag
        # context_quality_stream_enabled (checked in recall_controller); the
        # subscription itself is harmless when no events are published, so we
        # always wire it whenever the bus is RedisStreamBus.
        if settings.context_quality_stream_enabled:
            _cq_cl_handler = build_compaction_quality_captain_log_handler()
            await active_bus.subscribe(
                stream=STREAM_CONTEXT_COMPACTION_QUALITY_POOR,
                group=CG_CAPTAIN_LOG,
                consumer_name="captain-log-compaction-quality-0",
                handler=_cq_cl_handler,
            )
            log.info(
                "context_quality_stream_registered",
                consumer_group=CG_CAPTAIN_LOG,
                stream=STREAM_CONTEXT_COMPACTION_QUALITY_POOR,
                governance_enabled=settings.context_quality_governance_enabled,
                governance_threshold=settings.context_quality_governance_threshold,
            )

        # ADR-0060 — Knowledge Graph Quality Stream (FRE-250).
        # cg:graph-monitor subscribes to stream:graph.quality_anomaly (daily anomaly
        # scan, Stream 8) and stream:memory.staleness_reviewed (weekly freshness
        # review, Stream 6). Both become CaptainLogEntry(KNOWLEDGE_QUALITY|RELIABILITY,
        # SECOND_BRAIN). Phase 2 governance (ModeAdvisoryEvent) is flag-gated off.
        if settings.graph_quality_stream_enabled:
            from personal_agent.events.models import (
                CG_GRAPH_MONITOR,
                STREAM_GRAPH_QUALITY_ANOMALY,
                STREAM_MEMORY_STALENESS_REVIEWED,
            )
            from personal_agent.events.pipeline_handlers import (
                build_graph_quality_captain_log_handler,
            )

            _gq_cl_handler = build_graph_quality_captain_log_handler()
            await active_bus.subscribe(
                stream=STREAM_GRAPH_QUALITY_ANOMALY,
                group=CG_GRAPH_MONITOR,
                consumer_name="graph-monitor-0",
                handler=_gq_cl_handler,
            )
            await active_bus.subscribe(
                stream=STREAM_MEMORY_STALENESS_REVIEWED,
                group=CG_GRAPH_MONITOR,
                consumer_name="graph-monitor-staleness-0",
                handler=_gq_cl_handler,
            )
            log.info(
                "graph_quality_stream_registered",
                consumer_group=CG_GRAPH_MONITOR,
                stream_anomaly=STREAM_GRAPH_QUALITY_ANOMALY,
                stream_staleness=STREAM_MEMORY_STALENESS_REVIEWED,
                governance_enabled=settings.graph_quality_governance_enabled,
            )

        consumer_runner = ConsumerRunner(active_bus)
        await consumer_runner.start()
        registered = [f"{s.stream}→{s.group}" for s in active_bus.subscriptions]
        log.info(
            "event_bus_ready",
            bus_type=type(active_bus).__name__,
            consumer_count=len(registered),
            consumers=registered,
        )

    # Wire gateway state (FRE-206): attach storage backends to app.state so
    # gateway endpoints (mounted below in local-dev mode) can reach them.
    if settings.gateway_mount_local:
        from personal_agent.gateway.app import _KnowledgeGraphAdapter as _KGAdapter  # noqa: PLC0415
        from personal_agent.service.database import AsyncSessionLocal as _ASL  # noqa: PLC0415

        app.state.db_session_factory = _ASL
        app.state.knowledge_graph = (
            _KGAdapter(memory_service) if memory_service is not None else None
        )
        app.state.es_client = (
            es_handler.es_logger.client
            if es_handler is not None and getattr(es_handler, "_connected", False)
            else None
        )
        log.info("gateway_state_wired")

    log.info("service_ready", port=settings.service_port)

    # MCP gateway — initialised last so that an anyio cancel-scope leak from a
    # failed 'docker mcp' subprocess cannot cascade into Redis subscriptions that
    # are already running.  asyncio.shield() prevents the lifespan task from being
    # cancelled by anyio's internal task-group cleanup.  BaseExceptionGroup covers
    # the Python 3.11+ grouped exception that anyio raises on subprocess failure.
    if settings.mcp_gateway_enabled:
        try:
            from personal_agent.mcp.gateway import MCPGatewayAdapter
            from personal_agent.tools import get_default_registry

            log.info("mcp_gateway_initializing", command=settings.mcp_gateway_command)
            registry = get_default_registry()
            mcp_adapter = MCPGatewayAdapter(registry)
            await asyncio.shield(mcp_adapter.initialize())
            log.info(
                "mcp_gateway_initialized",
                tools_count=len(mcp_adapter._mcp_tool_names),
                tools=list(mcp_adapter._mcp_tool_names)[:10],
            )
        except (Exception, BaseExceptionGroup) as e:
            log.warning(
                "mcp_gateway_init_failed",
                error=sanitize_error_message(e) if isinstance(e, Exception) else str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            mcp_adapter = None

    # WebSocket session_events cleanup task (ADR-0075 / FRE-388)
    from personal_agent.transport.agui.ws_endpoint import run_event_cleanup  # noqa: E402

    async def _ws_event_cleanup_loop() -> None:
        while True:
            await asyncio.sleep(3600)  # hourly
            try:
                await run_event_cleanup()
            except Exception:
                log.exception("ws_event_cleanup_failed")

    ws_cleanup_task = asyncio.create_task(_ws_event_cleanup_loop())

    # Message dedup entry cleanup task (FRE-392)
    async def _dedup_cleanup_loop() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                get_deduplicator().cleanup_expired()
            except Exception:
                log.exception("dedup_cleanup_failed")

    dedup_cleanup_task = asyncio.create_task(_dedup_cleanup_loop())

    # FRE-2011: no facts check survives a restart, so a check that was running becomes failed. Off by default:
    # with the switch off no statement names the tables (migration 0064).
    if settings.fact_check_enabled:
        from personal_agent.fact_check.runner import (  # noqa: PLC0415
            recover_after_restart as recover_fact_checks,
        )

        try:
            log.info("fact_check_recovered_at_start", failed=await recover_fact_checks())
        except Exception:
            log.exception("fact_check_recovery_failed")

    # FRE-1997: no turn survives a restart, so the messages that waited for one become drafts.
    # Off by default: with the switch off no statement names the table (migration 0061).
    if settings.queued_messages_enabled:
        from personal_agent.service.queued_messages import recover_after_restart  # noqa: PLC0415

        try:
            recovery = await recover_after_restart()
            log.info(
                "queue_recovered_at_start",
                queue_held=recovery.held,
                queue_reverted=recovery.reverted,
                queue_pruned=recovery.pruned,
            )
        except Exception:
            log.exception("queue_recovery_failed")

    # Upload pending-row expiry cleanup task (FRE-369)
    from personal_agent.service.uploads_router import (  # noqa: PLC0415
        expire_pending_uploads,
    )

    async def _upload_expiry_loop() -> None:
        while True:
            await asyncio.sleep(1800)  # every 30 min
            try:
                n = await expire_pending_uploads(AsyncSessionLocal)
                if n:
                    log.info("upload_expiry_cleaned", count=n)
            except Exception:
                log.exception("upload_expiry_failed")

    upload_expiry_task = asyncio.create_task(_upload_expiry_loop())

    # Session-store retention sweep (FRE-860 / ADR-0098 D4/D6)
    from personal_agent.service.session_retention import (  # noqa: PLC0415
        run_session_retention_loop,
    )

    session_retention_task = asyncio.create_task(
        run_session_retention_loop(
            AsyncSessionLocal,
            interval_seconds=settings.session_retention_sweep_interval_seconds,
        )
    )

    # FRE-1955: read the owner's new prompt start once, in the background, after the gateway has
    # started. It waits before it begins, never delays the start, and does nothing in a test or in
    # the eval stack.
    from personal_agent.orchestrator.prefix_warmup import (  # noqa: PLC0415
        cancel_startup_warmup,
        schedule_startup_warmup,
    )

    schedule_startup_warmup()

    yield

    # Shutdown
    log.info("service_shutting_down")
    await cancel_startup_warmup()
    # FRE-1851: the attach retry goes on for as long as Elasticsearch is down, so it can be alive
    # now. End it first: a late attach in the middle of the teardown would wire a handler, and
    # start a backfill, over components that are being stopped.
    if es_attach_task is not None:
        es_attach_task.cancel()
        await asyncio.gather(es_attach_task, return_exceptions=True)
        es_attach_task = None
    ws_cleanup_task.cancel()
    dedup_cleanup_task.cancel()
    upload_expiry_task.cancel()
    session_retention_task.cancel()

    # FRE-2011: the facts check worker ends first; its job sets its check to failed (reason restart).
    from personal_agent.fact_check.runner import stop_worker as stop_fact_checks  # noqa: PLC0415

    await stop_fact_checks()

    # ADR-0143 D1: end the chat request tasks before the substrate they use goes away.
    await get_request_task_registry().shutdown()
    # FRE-1998: drop the codes of the phone buttons and end the reply stream, if one runs. After
    # the request tasks: a card that ends in the shutdown cannot start a new stream behind this.
    await phone_approvals.stop()

    # Stop event bus consumers first (before scheduler)
    if consumer_runner is not None:
        await consumer_runner.stop()
        consumer_runner = None
    if freshness_consumer is not None:
        await freshness_consumer.stop()
        freshness_consumer = None
    active_bus_shutdown = get_event_bus()
    if not isinstance(active_bus_shutdown, NoOpBus):
        await active_bus_shutdown.close()
    set_global_event_bus(NoOpBus())

    set_global_metrics_daemon(None)
    daemon = cast(MetricsDaemon | None, getattr(app.state, "metrics_daemon", None))
    if daemon is not None:
        await daemon.stop()
    metrics_daemon = None

    if scheduler:
        await scheduler.stop()

    if mcp_adapter:
        try:
            await mcp_adapter.shutdown()
        except Exception as e:
            log.error("mcp_gateway_shutdown_error", error=sanitize_error_message(e), exc_info=True)

    # Elasticsearch delivery is torn down in the `finally` below, after every
    # step here — each of them logs (neo4j_disconnected, sysgraph_disconnected,
    # route_trace_ledger_disconnected, cost_tracker_disconnected,
    # cost_gate_disconnected, service_stopped), and those records are precisely
    # what a shutdown investigation needs. Tearing ES down first, as this
    # lifespan used to, meant every one of them hit a disconnected handler.
    try:
        if memory_service:
            await memory_service.disconnect()

        # Sysgraph shared repo teardown (ADR-0105 D9/FRE-721)
        from personal_agent.sysgraph import get_default_sysgraph_repo

        shared_sysgraph_repo = get_default_sysgraph_repo()
        if shared_sysgraph_repo is not None:
            await shared_sysgraph_repo.disconnect()
            set_default_sysgraph_repo(None)

        # Route-trace ledger teardown (FRE-452)
        from personal_agent.observability.route_trace import get_route_trace_ledger

        await get_route_trace_ledger().disconnect()

        # Cost tracker singleton teardown (FRE-988)
        from personal_agent.llm_client.cost_tracker import get_cost_tracker_service

        await get_cost_tracker_service().disconnect()

        # Cost Check Gate teardown (FRE-305)
        if cost_gate_reaper_task is not None:
            cost_gate_reaper_task.cancel()
            try:
                await cost_gate_reaper_task
            except asyncio.CancelledError:
                pass
            cost_gate_reaper_task = None
        if cost_gate_snapshotter_task is not None:
            cost_gate_snapshotter_task.cancel()
            try:
                await cost_gate_snapshotter_task
            except asyncio.CancelledError:
                pass
            cost_gate_snapshotter_task = None
        if cost_gate_silence_monitor_task is not None:
            cost_gate_silence_monitor_task.cancel()
            try:
                await cost_gate_silence_monitor_task
            except asyncio.CancelledError:
                pass
            cost_gate_silence_monitor_task = None
        if model_list_refresh_task is not None:
            model_list_refresh_task.cancel()
            try:
                await model_list_refresh_task
            except asyncio.CancelledError:
                pass
            model_list_refresh_task = None
        if sandbox_reaper_task is not None:
            sandbox_reaper_task.cancel()
            try:
                await sandbox_reaper_task
            except asyncio.CancelledError:
                pass
            sandbox_reaper_task = None
        if session_workspace_reaper_task is not None:
            session_workspace_reaper_task.cancel()
            try:
                await session_workspace_reaper_task
            except asyncio.CancelledError:
                pass
            session_workspace_reaper_task = None
        if dev_job_supervisor is not None:
            from personal_agent.dev_agent.gateway import stop_supervisor

            await stop_supervisor(dev_job_supervisor)
            dev_job_supervisor = None
        if cost_gate is not None:
            from personal_agent.cost_gate import set_default_gate as _set_default_gate

            _set_default_gate(None)
            await cost_gate.disconnect()
            cost_gate = None

        # Flush the OTel BatchSpanProcessor (ADR-0129 D5, FRE-1070) so spans
        # from this shutdown sequence aren't lost to process-exit timing. The
        # API-level TracerProvider has no shutdown() — only the SDK one does,
        # and the global provider is a no-op SDK-less stub when tracing was
        # never bootstrapped (e.g. some test apps) — guard with isinstance.
        # shutdown() blocks synchronously on the network export (up to
        # OTEL_BSP_EXPORT_TIMEOUT, default 30s) — dispatch via to_thread so a
        # slow/unreachable Collector cannot stall the event loop and delay the
        # ES drain below.
        from opentelemetry import trace as otel_trace
        from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider

        _tracer_provider = otel_trace.get_tracer_provider()
        if isinstance(_tracer_provider, SDKTracerProvider):
            await asyncio.to_thread(_tracer_provider.shutdown)

        log.info("service_stopped")
    finally:
        # In a finally so a failure in any teardown above cannot strand the
        # handler attached to the root logger with a dead client behind it.
        #
        # Its own failure is logged rather than raised, because raising from a
        # finally *replaces* an exception still propagating from the try body,
        # demoting the original to __context__. Before this block existed the ES
        # teardown ran first and could not mask anything; swallowing only this
        # call restores that property. A teardown failure on a process that is
        # already exiting is a thing to record, not a thing to escalate.
        if es_attach_task is not None:
            es_attach_task.cancel()
            await asyncio.gather(es_attach_task, return_exceptions=True)
            es_attach_task = None
        if es_handler is not None:
            try:
                await _shutdown_es_delivery(es_handler)
            except Exception as e:
                log.error(
                    "elasticsearch_shutdown_failed",
                    error=sanitize_error_message(e),
                    exc_info=True,
                )
            es_handler = None


app = FastAPI(
    title="Personal Agent Service",
    description="Cognitive architecture service with persistent memory",
    version="2.0.0",
    lifespan=lifespan,
    # FRE-1715: FastAPI 0.142 emits its own spans, metrics and logs once a global
    # provider exists. RequestRootSpanMiddleware owns the request root span (ADR-0129 D4).
    telemetry={"tracing": False, "metrics": False, "logs": False},
)


# ── BudgetDenied → structured 503 (ADR-0065 D5 / FRE-306) ───────────────────
# Catches ``BudgetDenied`` raised by ``CostGate.reserve`` anywhere downstream
# (LiteLLMClient or the streaming /chat path) and renders it as an explicit
# error response with cap, current spend, and reset-time so the PWA can show
# the user *why* the call failed instead of an empty assistant turn.
from fastapi import Request as _Request  # noqa: E402
from fastapi.responses import JSONResponse as _JSONResponse  # noqa: E402

from personal_agent.cost_gate import BudgetDenied as _BudgetDenied  # noqa: E402


@app.exception_handler(_BudgetDenied)
async def _budget_denied_handler(_request: _Request, exc: _BudgetDenied) -> _JSONResponse:
    """Render :class:`BudgetDenied` as a structured HTTP 503.

    The PWA error card consumes ``error="budget_denied"`` and renders the
    cap / spend / reset_time fields explicitly. This was the regression
    fixed by ADR-0065: previously the cap-exceeded ValueError was swallowed
    and rendered as an empty assistant turn.
    """
    _bd_ctx = SystemTraceContext.new("budget_denied_handler")
    log.warning(
        "http_budget_denied",
        role=exc.role,
        time_window=exc.time_window,
        current_spend=str(exc.current_spend),
        cap=str(exc.cap),
        denial_reason=exc.denial_reason,
        trace_id=_bd_ctx.trace_id,
    )
    return _JSONResponse(
        status_code=503,
        content={
            "error": "budget_denied",
            "role": exc.role,
            "time_window": exc.time_window,
            "cap": str(exc.cap),
            "spend": str(exc.current_spend),
            "reset_time": exc.window_resets_at.isoformat(),
            "denial_reason": exc.denial_reason,
            "status": 503,
        },
    )


# CORS — allows the Next.js dev server (localhost:3000) to reach the backend (localhost:9000).
# In production Caddy proxies both through the same origin so this middleware is a no-op there.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# OTel request-boundary root span (ADR-0129 D4): added after CORS so it wraps the
# request as fully as possible. Starlette's add_middleware inserts at position 0 of
# user_middleware, and build_middleware_stack wraps in reversed(middleware) order —
# net effect: the LAST middleware added ends up OUTERMOST, not the first.
from personal_agent.telemetry.otel_middleware import RequestRootSpanMiddleware  # noqa: E402

app.add_middleware(RequestRootSpanMiddleware)

# AG-UI transport — WebSocket endpoint (ADR-0075, FRE-388)
from personal_agent.transport.agui.ws_endpoint import ws_router as transport_router  # noqa: E402

app.include_router(transport_router)

# Artifact substrate (ADR-0069 / FRE-227) — internal resolve endpoint (Worker)
# + FRE-368 public CF-Access-gated endpoints (PWA).
from personal_agent.service.artifacts_router import router as artifacts_router  # noqa: E402

app.include_router(artifacts_router)

# ADR-0153 Amendment 1 (FRE-1782) — share links: creator endpoints + the Worker's resolve call.
from personal_agent.service.share_links_router import router as share_links_router  # noqa: E402

app.include_router(share_links_router)

# FRE-1976 — the owner's list of old coding jobs, and the delete of a job's repo.
from personal_agent.service.dev_jobs_router import router as dev_jobs_router  # noqa: E402

app.include_router(dev_jobs_router)

# FRE-369 — user upload presign/complete endpoints.
from personal_agent.service.uploads_router import router as uploads_router  # noqa: E402

app.include_router(uploads_router)

# FRE-1997 — messages that the owner sends while a turn runs.
from personal_agent.service.queued_messages_router import (  # noqa: E402
    router as queued_messages_router,
)

app.include_router(queued_messages_router)

from personal_agent.service.session_outline_router import (  # noqa: E402
    router as session_outline_router,
)

app.include_router(session_outline_router)  # FRE-2015: the outline of a conversation

from personal_agent.service.pictures_router import router as pictures_router  # noqa: E402

app.include_router(pictures_router)  # FRE-2006: pictures in the chat
from personal_agent.service.facts_router import router as facts_router  # noqa: E402

app.include_router(facts_router)  # FRE-2011: the facts check

# FRE-368 — client-side telemetry for ADR-0070 D8 measurement (card_click events).
from personal_agent.service.telemetry_router import router as telemetry_router  # noqa: E402

app.include_router(telemetry_router)

# Seshat API Gateway (FRE-206) — additive, does not affect existing routes.
# In local dev mode the gateway router mounts on this app (port 9000). The
# cloud image (Dockerfile.gateway) also runs this same service app.
if settings.gateway_mount_local:
    from personal_agent.gateway.app import create_gateway_router  # noqa: E402

    _gateway_router = create_gateway_router()
    app.include_router(_gateway_router)


# ============================================================================
# Health Check
# ============================================================================

HealthResponse = dict[str, Any]


@app.get("/health")
async def health_check() -> HealthResponse:
    """Service health check endpoint.

    The database state comes from a short probe (FRE-1905).
    """
    return {
        "status": "healthy",
        "build_fingerprint": settings.build_fingerprint,
        "components": {
            "database": "connected" if await database_reachable() else "disconnected",
            "elasticsearch": "connected"
            if es_handler and es_handler._connected
            else "disconnected",
            "neo4j": "connected" if memory_service and memory_service.connected else "disconnected",
            "second_brain": "running" if scheduler and scheduler.running else "stopped",
        },
    }


def _require_memory_service(trace_id: str) -> MemoryService:
    """Return the connected memory service or raise HTTP 503."""
    if not memory_service or not memory_service.connected:
        log.warning("memory_service_required_unavailable", trace_id=trace_id)
        raise HTTPException(status_code=503, detail="Memory service unavailable")
    return memory_service


# ============================================================================
# Session Endpoints
# ============================================================================


@app.post("/sessions", response_model=SessionResponse)
async def create_session(
    data: SessionCreate,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> SessionResponse:
    """Create a new session."""
    repo = SessionRepository(db)
    primary_model_id, config_path_str = _resolve_active_model_attribution()
    session = await repo.create(
        data,
        user_id=request_user.user_id,
        primary_model_at_creation=primary_model_id,
        model_config_path=config_path_str,
    )

    _sc_ctx = SystemTraceContext.new("create_session", session_id=str(session.session_id))
    log.info(
        "session_created",
        session_id=str(session.session_id),
        channel=session.channel,
        mode=session.mode,
        user_id=str(request_user.user_id),
        primary_model_at_creation=primary_model_id,
        model_config_path=config_path_str,
        trace_id=_sc_ctx.trace_id,
    )

    return SessionResponse.model_validate(session)


@app.put("/api/v1/preferences/constraint")
async def update_constraint_preference(
    data: ConstraintPreferenceUpdate,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, str]:
    """Upsert a standing constraint governance preference (ADR-0076 / ADR-0122 §3).

    Validates ``preferred_action`` for the named constraint, then upserts the
    preference for the authenticated user. Static constraints validate against the
    action-ID registry; the computed-options constraint (``artifact_builder``)
    validates against the ADR-0121 catalog's llm deployment keys.

    Args:
        data: Constraint name and preferred action.
        request_user: Authenticated user (CF Access).
        db: Async database session.

    Returns:
        The stored constraint name and preferred action.

    Raises:
        HTTPException: 422 if the constraint or action is unknown, or the turn never
            applies a saved choice for the constraint (FRE-1701); 503 if the
            computed constraint's catalog cannot be loaded to validate against.
    """
    from personal_agent.config.model_loader import ModelConfigError
    from personal_agent.orchestrator.constraint_options import (
        PREFERENCE_NEVER_APPLIED,
        is_known_constraint,
        valid_preference_actions,
    )
    from personal_agent.service.repositories.constraint_preferences_repository import (
        ConstraintPreferencesRepository,
    )

    # ADR-0122 §3: for the computed-options constraint (artifact_builder) the valid
    # actions are ADR-0121 catalog keys, so validation consults the catalog rather
    # than the static registry — an API contract change, not a no-op.
    if not is_known_constraint(data.constraint_name):
        raise HTTPException(status_code=422, detail=f"unknown constraint: {data.constraint_name}")
    # FRE-1701: a saved choice that the turn never applies would change nothing.
    if data.constraint_name in PREFERENCE_NEVER_APPLIED:
        raise HTTPException(
            status_code=422,
            detail=f"the turn never applies a saved choice for {data.constraint_name}",
        )
    try:
        valid_actions = valid_preference_actions(data.constraint_name)
    except ModelConfigError as exc:
        # The computed constraint consults the catalog; a catalog load/validation
        # failure is a server condition, not bad input — surface 503 rather than a
        # 500 that leaks an internal error past the endpoint's documented contract.
        log.error(
            "constraint_preference_catalog_unavailable",
            constraint=data.constraint_name,
            error=str(exc),
        )
        raise HTTPException(
            status_code=503, detail="model catalog unavailable; cannot validate preference"
        ) from exc
    if data.preferred_action not in valid_actions:
        raise HTTPException(
            status_code=422,
            detail=f"invalid preferred_action for {data.constraint_name}: {data.preferred_action}",
        )

    repo = ConstraintPreferencesRepository(db)
    await repo.upsert(
        user_id=request_user.user_id,
        constraint_name=data.constraint_name,
        preferred_action=data.preferred_action,
    )
    log.info(
        "constraint_preference_updated",
        user_id=str(request_user.user_id),
        constraint=data.constraint_name,
        preferred_action=data.preferred_action,
    )
    return {
        "constraint_name": data.constraint_name,
        "preferred_action": data.preferred_action,
    }


@app.get("/api/v1/preferences/constraint")
async def list_constraint_preferences(
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, list[dict[str, str]]]:
    """List the authenticated user's saved constraint choices (FRE-1702).

    A saved choice skips the decision card and applies silently on every turn, so the
    settings menu must be able to show it.

    Args:
        request_user: Authenticated user (CF Access).
        db: Async database session.

    Returns:
        ``{"preferences": [{"constraint_name", "preferred_action", "updated_at"}]}``,
        ordered by constraint name. Empty when the user has saved no choice.
    """
    from personal_agent.service.repositories.constraint_preferences_repository import (
        ConstraintPreferencesRepository,
    )

    rows = await ConstraintPreferencesRepository(db).list_for_user(request_user.user_id)
    return {
        "preferences": [
            {
                "constraint_name": str(row.constraint_name),
                "preferred_action": str(row.preferred_action),
                "updated_at": row.updated_at.isoformat(),
            }
            for row in rows
        ]
    }


@app.delete("/api/v1/preferences/constraint")
async def clear_constraint_preference(
    constraint_name: str,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, str | bool]:
    """Clear one saved constraint choice for the authenticated user (FRE-1702).

    After the row is gone, the next resolution of that constraint asks again (a static
    constraint) or uses the configured default (``artifact_builder``). Clearing a choice
    that is not saved succeeds with ``cleared: false``.

    Args:
        constraint_name: Constraint whose saved choice is cleared (query parameter).
        request_user: Authenticated user (CF Access).
        db: Async database session.

    Returns:
        The constraint name and whether a row existed and was deleted.

    Raises:
        HTTPException: 422 if the constraint name is unknown.
    """
    from personal_agent.orchestrator.constraint_options import is_known_constraint
    from personal_agent.service.repositories.constraint_preferences_repository import (
        ConstraintPreferencesRepository,
    )

    if not is_known_constraint(constraint_name):
        raise HTTPException(status_code=422, detail=f"unknown constraint: {constraint_name}")

    ctx = SystemTraceContext.new("clear_constraint_preference", user_id=request_user.user_id)
    cleared = await ConstraintPreferencesRepository(db).delete(
        request_user.user_id, constraint_name
    )
    log.info(
        "constraint_preference_cleared",
        user_id=str(request_user.user_id),
        constraint=constraint_name,
        cleared=cleared,
        trace_id=ctx.trace_id,
    )
    return {"constraint_name": constraint_name, "cleared": cleared}


@app.get("/api/v1/settings")
async def get_settings_menu(
    session_id: str | None = None,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, object]:
    """Return the settings menu (FRE-1702, FRE-1722).

    Shows every parameter that changes a turn, with its live value and the source that
    wins. Values come from the running gateway. A secret, infrastructure or identity
    value is never returned: the row holds ``"set"`` or ``"not set"``. A row that can be
    edited names its options. This route writes nothing.

    Args:
        session_id: The open conversation, for the "This conversation" group. Omit it
            to show the defaults.
        request_user: Authenticated user (CF Access). Saved choices are this user's.
        db: Async database session.

    Returns:
        ``{"groups": [nine groups], "system": group}``. Each group holds ``id``,
        ``title``, ``rows`` and ``error`` (``"unavailable"`` when it failed to load).

    Raises:
        HTTPException: 422 if ``session_id`` is not a UUID; 404 if the conversation
            does not exist or belongs to another user.
    """
    from personal_agent.service import settings_edit, settings_menu

    ctx = SystemTraceContext.new("get_settings_menu", user_id=request_user.user_id)
    session_uuid: UUID | None = None
    if session_id is not None:
        try:
            session_uuid = UUID(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="session_id must be a valid UUID") from exc

    consent: bool | None = None
    if settings.location_enabled:
        try:
            svc = _require_memory_service(ctx.trace_id)
            consent = await svc.get_person_location_consent(str(request_user.user_id), ctx.trace_id)
        except Exception as exc:
            log.warning("settings_menu_consent_unavailable", error=str(exc), trace_id=ctx.trace_id)

    try:
        inputs = await settings_menu.collect_inputs(
            db,
            user_id=request_user.user_id,
            session_id=session_uuid,
            location_consent=consent,
            trace_id=ctx.trace_id,
            is_owner=settings_edit.is_owner(request_user),
        )
    except settings_menu.SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="session not found") from exc
    log.info(
        "settings_menu_read",
        user_id=str(request_user.user_id),
        has_session=session_uuid is not None,
        trace_id=ctx.trace_id,
    )
    return settings_menu.build_menu(inputs, trace_id=ctx.trace_id).model_dump(mode="json")


@app.put("/api/v1/settings/overrides")
async def put_setting_override(
    request: _Request,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, JsonValue]:
    """Store one settings override (FRE-1722). It wins with no rebuild.

    This route parses its own body. The default 422 of FastAPI echoes the input, and a body
    that fails can hold a value that must stay hidden (FRE-1724 AC-4).

    Args:
        request: The request. Its JSON body holds the parameter name and the new value.
        request_user: Authenticated user (CF Access). Only the owner can edit.
        db: Async database session.

    Returns:
        The parameter name and the stored value. A hidden setting returns ``"set"``.

    Raises:
        HTTPException: 403 for any user except the owner; 422 with the reason when the body is
            malformed, the parameter cannot be edited or the value is invalid. Neither stores a row.
    """
    from personal_agent.service import settings_edit

    ctx = SystemTraceContext.new("put_setting_override", user_id=request_user.user_id)
    if not settings_edit.is_owner(request_user):
        log.warning(
            "setting_override_refused_not_owner",
            user_id=str(request_user.user_id),
            trace_id=ctx.trace_id,
        )
        raise HTTPException(status_code=403, detail="only the owner can edit this setting")
    try:
        data = SettingOverrideUpdate.model_validate(await request.json())
    except ValueError, ValidationError:
        raise HTTPException(
            status_code=422, detail="the body must be a JSON object with parameter and value"
        ) from None
    try:
        stored = await settings_edit.set_override(
            db, data.parameter, data.value, changed_by=request_user.user_id, trace_id=ctx.trace_id
        )
    except settings_edit.SettingEditRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"parameter": data.parameter, "value": stored}


@app.delete("/api/v1/settings/overrides")
async def delete_setting_override(
    parameter: str,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, str | bool]:
    """Clear one settings override (FRE-1722). The file value applies again.

    Clearing a parameter with no stored override succeeds with ``cleared: false`` and writes
    no audit row.

    Args:
        parameter: The parameter name (query parameter).
        request_user: Authenticated user (CF Access). Only the owner can edit.
        db: Async database session.

    Returns:
        The parameter name and whether a row existed and was deleted.

    Raises:
        HTTPException: 403 for any user except the owner; 422 with the reason when a Clear leaves
            an effort preset above its ceiling.
    """
    from personal_agent.service import settings_edit

    ctx = SystemTraceContext.new("delete_setting_override", user_id=request_user.user_id)
    if not settings_edit.is_owner(request_user):
        log.warning(
            "setting_override_refused_not_owner",
            user_id=str(request_user.user_id),
            parameter=parameter,
            trace_id=ctx.trace_id,
        )
        raise HTTPException(status_code=403, detail="only the owner can edit this setting")
    try:
        cleared = await settings_edit.clear_override(
            db, parameter, changed_by=request_user.user_id, trace_id=ctx.trace_id
        )
    except settings_edit.SettingEditRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"parameter": parameter, "cleared": cleared}


@app.get("/api/v1/preferences/location")
async def get_location_preference(
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
) -> dict[str, bool]:
    """Read the authenticated user's location feature and consent gates.

    Args:
        request_user: Authenticated user (CF Access or owner fallback).

    Returns:
        Operator feature flag and per-user consent flag.
    """
    ctx = SystemTraceContext.new(
        "get_location_preference",
        user_id=request_user.user_id,
    )
    if not settings.location_enabled:
        log.info(
            "location_preference_read",
            trace_id=ctx.trace_id,
            user_id=str(request_user.user_id),
            feature_enabled=False,
            location_consent_enabled=False,
        )
        return {"feature_enabled": False, "location_consent_enabled": False}

    svc = _require_memory_service(ctx.trace_id)
    consent = await svc.get_person_location_consent(str(request_user.user_id), ctx.trace_id)
    log.info(
        "location_preference_read",
        trace_id=ctx.trace_id,
        user_id=str(request_user.user_id),
        feature_enabled=True,
        location_consent_enabled=consent,
    )
    return {"feature_enabled": True, "location_consent_enabled": consent}


@app.patch("/api/v1/preferences/location")
async def update_location_preference(
    data: LocationPreferenceUpdate,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
) -> dict[str, bool]:
    """Update location consent and optionally store client coordinates.

    Args:
        data: Location preference update payload.
        request_user: Authenticated user (CF Access or owner fallback).

    Returns:
        Operator feature flag and effective per-user consent flag.

    Raises:
        HTTPException: 403 when the deployment-wide feature gate is disabled.
    """
    ctx = SystemTraceContext.new(
        "update_location_preference",
        user_id=request_user.user_id,
    )
    if not settings.location_enabled:
        log.info(
            "location_preference_update_denied",
            trace_id=ctx.trace_id,
            user_id=str(request_user.user_id),
            reason="feature_disabled",
        )
        raise HTTPException(status_code=403, detail="Location features are disabled.")

    svc = _require_memory_service(ctx.trace_id)
    user_id = str(request_user.user_id)
    if data.consent_enabled is not None:
        await svc.set_person_location_consent(user_id, data.consent_enabled, ctx.trace_id)
        consent = data.consent_enabled
    else:
        consent = await svc.get_person_location_consent(user_id, ctx.trace_id)

    if data.latitude is not None and data.longitude is not None and consent:
        from personal_agent.tools.location import ClientCoordinatesProvider

        resolution = await ClientCoordinatesProvider(
            data.latitude,
            data.longitude,
            data.timezone,
            settings.location_precision,
        ).resolve(ctx)
        if resolution.latitude is not None and resolution.longitude is not None:
            # FRE-1813: name the town once, here, and store it on the node. resolve_place never
            # raises: with no name the position is stored as before.
            from personal_agent.geo.places import resolve_place

            place = await resolve_place(
                resolution.latitude, resolution.longitude, trace_id=ctx.trace_id
            )
            await svc.update_person_location(
                user_id,
                resolution.latitude,
                resolution.longitude,
                resolution.timezone,
                "client",
                ctx.trace_id,
                place=place,
            )
            log.info(
                "location_preference_coordinates_stored",
                trace_id=ctx.trace_id,
                user_id=user_id,
                source="client",
                timezone_set=resolution.timezone is not None,
            )

    log.info(
        "location_preference_updated",
        trace_id=ctx.trace_id,
        user_id=user_id,
        feature_enabled=True,
        location_consent_enabled=consent,
        coordinates_present=data.latitude is not None and data.longitude is not None,
    )
    return {"feature_enabled": True, "location_consent_enabled": consent}


@app.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> SessionResponse:
    """Get session by ID."""
    repo = SessionRepository(db)
    session = await repo.get(UUID(session_id), user_id=request_user.user_id)

    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    return SessionResponse.model_validate(session)


@app.patch("/sessions/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: str,
    data: SessionUpdate,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> SessionResponse:
    """Update session."""
    repo = SessionRepository(db)
    session = await repo.update(UUID(session_id), data, user_id=request_user.user_id)

    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    return SessionResponse.model_validate(session)


@app.get("/sessions", response_model=list[SessionResponse])
async def list_sessions(
    limit: int = 50,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> list[SessionResponse]:
    """List recent sessions."""
    repo = SessionRepository(db)
    sessions = await repo.list_recent(limit, user_id=request_user.user_id)
    return cast(list[SessionResponse], sessions)


# ============================================================================
# Chat Endpoint (Main Entry Point)
# ============================================================================


@app.post("/chat")
async def chat(
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    channel: str = "CHAT",
    seshat_effort: EffortLevel | None = None,
    client_timezone: str | None = None,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, str]:
    """Process a chat message.

    This is the main entry point for user interactions. Thin wrapper around
    ``_chat_impl`` that binds ``structlog.contextvars`` for the request's
    lifetime (ADR-0107 D5) — every log call anywhere in ``_chat_impl``'s call
    tree (gateway pipeline, orchestrator, executor) inherits trace_id/session_id/
    user_id without needing them threaded as an explicit kwarg per call site.

    Args:
        message: User's message
        session_id: Optional existing session ID (creates new if not provided)
        model: Optional ``primary`` deployment key (ADR-0121 §4). When given, an
            explicit set — validated, used for this turn, and persisted to the
            selection store (unlike the PWA's stored-wins asymmetry, a CLI flag
            is a direct instruction, not a stale-reload risk). Omitted → the
            session's existing selection (or the binding default) governs.
        channel: Request channel — pass "EVAL" from eval/benchmark harnesses to
            prevent side-effecting tools (e.g. create_linear_issue) from executing.
        seshat_effort: Optional Seshat effort level (ADR-0157 D2). A new session stores it,
            or ``default_level`` when omitted. An existing session ignores it: the stored level
            wins, and the sole mutator is ``PATCH /api/v1/sessions/{id}/effort``.
        client_timezone: Optional IANA time zone of the client (FRE-1883). There is no
            position parameter here: ``/chat`` takes its arguments in the query string, and a
            position in a URL reaches access logs and spans (FRE-230). The PWA uses
            ``/chat/stream``, which takes the position in the form body.
        request_user: Resolved user identity (injected by FastAPI)
        db: Database session (injected by FastAPI)

    Returns:
        Response with assistant message and session_id
    """
    # FRE-1886: a probe turn whose daily cap is spent is refused with 429 before anything starts:
    # no session row, no dedup entry, no gateway pipeline, no model call.
    if request_user.is_probe:
        await refuse_when_probe_cap_spent()
    # ADR-0154 D6: the first-token clock runs from request receipt.
    received = start_first_token_clock()
    trace_id = read_or_mint_trace_id()
    _bind_request_identity(trace_id=trace_id, session_id=session_id, user_id=request_user.user_id)
    # FRE-1886: the probe mark binds at ingress, before the gateway pipeline and build_turn_place.
    probe_token = bind_probe_turn(request_user.is_probe)
    owner_token = bind_owner_turn(is_owner_email(request_user.email))
    delivered = False
    try:
        result = await _chat_impl(
            trace_id=trace_id,
            message=message,
            session_id=session_id,
            model=model,
            channel=channel,
            request_user=request_user,
            db=db,
            seshat_effort=seshat_effort,
            client_timezone=client_timezone,
        )
        # The JSON response is this path's first (and only) user-visible output.
        delivered = True
        return result
    finally:
        await _record_first_token(trace_id, received, delivered=delivered)
        clear_first_token_clock()
        reset_probe_turn(probe_token)
        reset_owner_turn(owner_token)
        # FRE-1884: `_chat_impl` binds the place of the turn. Clear it with the other marks.
        current_turn_place.set(None)
        structlog.contextvars.clear_contextvars()


async def _chat_impl(
    trace_id: str,
    message: str,
    session_id: str | None,
    model: str | None,
    channel: str,
    request_user: RequestUser,
    db: AsyncSession,
    seshat_effort: EffortLevel | None = None,
    client_timezone: str | None = None,
) -> dict[str, str]:
    """Process a chat message (implementation body — see ``chat`` for the public entrypoint).

    Args:
        trace_id: Pre-generated trace ID from ``chat`` (bound to structlog
            contextvars before this is called).
        message: User's message
        session_id: Optional existing session ID (creates new if not provided)
        model: Optional ``primary`` deployment key override — see ``chat``.
        channel: Request channel — pass "EVAL" from eval/benchmark harnesses to
            prevent side-effecting tools (e.g. create_linear_issue) from executing.
        request_user: Resolved user identity (injected by FastAPI)
        db: Database session (injected by FastAPI)
        seshat_effort: Optional Seshat effort level — see ``chat``.
        client_timezone: Optional IANA time zone of the client — see ``chat``.

    Returns:
        Response with assistant message and session_id
    """
    from personal_agent.telemetry.events import REQUEST_RECEIVED

    log.info(
        REQUEST_RECEIVED,
        trace_id=trace_id,
        entry="service",
        message_length=len(message),
    )
    # FRE-1993: a new turn cancels the writer of the short versions (see the stream path).
    cancel_version_writer()
    if session_id:
        note_turn_start(session_id, trace_id)  # FRE-2033: see the stream path

    # Idempotency guard: reject duplicate submissions within the TTL window
    # (FRE-392).  Only meaningful when a session_id is provided — new-session
    # requests always get a fresh session UUID so they can never collide.
    if session_id:
        dedup = get_deduplicator().check_and_record(session_id, message, trace_id)
        if dedup.is_duplicate:
            log.info(
                "chat.deduplicated",
                session_id=session_id,
                trace_id=trace_id,
                original_trace_id=dedup.original_trace_id,
            )
            raise HTTPException(status_code=409, detail="Message already being processed")

    repo = SessionRepository(db)
    from personal_agent.events.bus import get_event_bus
    from personal_agent.events.redis_backend import RedisStreamBus
    from personal_agent.events.session_write_waiter import await_previous_session_write

    # --- Phase: session_db_lookup ---
    if session_id:
        try:
            parsed_session_id = UUID(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="session_id must be a valid UUID") from exc
        # FRE-51: await prior turn's assistant append (NoOp: background task; Redis: session-writer).
        # FRE-1733: this runs before the load, as in /chat/stream. Loaded first, the session does
        # not hold the reply that lands during the wait. A new session has no prior write.
        sid = str(parsed_session_id)
        if isinstance(get_event_bus(), RedisStreamBus):
            await await_previous_session_write(sid, trace_id=trace_id)
        elif sid in _pending_append_tasks:
            await _pending_append_tasks.pop(sid)
        session = await repo.get(parsed_session_id, user_id=request_user.user_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        # ADR-0157 D2: an existing session's stored level wins; a sent level is ignored.
        effort_level, hydrated = hydrate_effort(getattr(session, "seshat_effort", None))
        effort_provenance = "stored" if hydrated == "server-hydrated" else "default"
    else:
        primary_model_id, config_path_str = _resolve_active_model_attribution(
            trace_id=trace_id,
        )
        # ADR-0157 D2: a new session stores the sent level, else default_level, explicitly.
        effort_level = seshat_effort or effort_spec(None).level
        effort_provenance = "adopted" if seshat_effort is not None else "default"
        session = await repo.create(
            SessionCreate(),
            user_id=request_user.user_id,
            primary_model_at_creation=primary_model_id,
            model_config_path=config_path_str,
            seshat_effort=effort_level,
        )

    sid = str(session.session_id)
    # ADR-0107 D5: `chat()` bound session_id from the raw (possibly-None, for a
    # new-session request) parameter before the session existed — re-bind now
    # that the real id is known, so downstream logs never carry a null session_id.
    structlog.contextvars.bind_contextvars(session_id=sid)

    # --- Phase: session_hydration ---
    stored_rows = list(session.messages or [])
    prior_messages, messages_dropped_by_window = _apply_history_window(
        stored_rows, settings.conversation_max_history_messages
    )

    # --- Phase: db_append_user_message ---
    await repo.append_message(
        session.session_id,
        {
            "role": "user",
            "content": message,
            "trace_id": trace_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metadata": {"source": "service.app"},
        },
    )

    # Resolve the primary model selection for this turn (ADR-0121 §4).
    # An explicit `model` is a direct instruction (not the PWA's stale-reload
    # risk ADR-0079 guards against) — validated, used for this turn, AND
    # persisted so it becomes the session's stored default. Omitted → the
    # session's existing selection (or the binding default) governs, via the
    # same resolver /chat/stream uses.
    #
    # Resolved and set BEFORE the gateway pipeline runs (FRE-978): Stage 7's
    # budget trim reads this same selection contextvar to size against the
    # real model window, so it must already be populated by the time
    # run_gateway_pipeline executes — unlike /chat/stream, this path is not a
    # separate asyncio.Task, so the ordering here is the only thing that
    # decides what Stage 7 sees.
    from personal_agent.config.selection import set_current_selection  # noqa: PLC0415

    explicit_selection: str | None = None
    if model is not None:
        from personal_agent.config.model_loader import (  # noqa: PLC0415
            is_selectable_binding,
            load_model_config,
        )

        if is_selectable_binding("primary", model, load_model_config()):
            explicit_selection = model
        else:
            log.warning("chat.invalid_model", model=model, trace_id=trace_id)

    if explicit_selection is not None:
        resolved_selection = explicit_selection
    else:
        resolved_selection, _ = await _resolve_session_selection(
            str(session.session_id), None, request_user.user_id, trace_id=trace_id
        )

    # Persist whenever it was an explicit instruction, or this turn just
    # created the session row (mirrors /chat/stream's new-session upsert —
    # without this a legacy-created session has no selection row until its
    # first PATCH, the exact gap the retired profile bridge papered over).
    if explicit_selection is not None or not session_id:
        from personal_agent.service.repositories.session_model_selection_repository import (  # noqa: E501, PLC0415
            SessionModelSelectionRepository,
        )

        await SessionModelSelectionRepository(db).upsert(
            session_id=session.session_id,
            role="primary",
            deployment_key=resolved_selection,
        )

    set_current_selection({"primary": resolved_selection})
    # FRE-2048: the fallback state is read once for the turn (see the stream path).
    from personal_agent.config.selection import pin_turn_fallback  # noqa: PLC0415

    pin_turn_fallback()
    # ADR-0157 D3: the level's spec for this turn, set before the gateway pipeline reads it.
    set_current_effort(effort_spec(effort_level))
    # ADR-0157 D8: one launch event per accepted request, after the duplicate and session
    # checks and before the turn runs (the /chat counterpart of chat_stream.launched).
    log.info(
        "chat.launched",
        session_id=sid,
        primary_selection=resolved_selection,
        seshat_effort=effort_level,
        effort_provenance=effort_provenance,
        trace_id=trace_id,
    )

    # --- Phase: gateway_pipeline ---
    # Compute expansion budget from brainstem sensors before pipeline.
    # Graceful degradation: budget defaults to 0 on any sensor failure.
    from personal_agent.brainstem.expansion import compute_expansion_budget
    from personal_agent.brainstem.sensors import poll_system_metrics

    try:
        system_metrics = poll_system_metrics()
        expansion_budget = compute_expansion_budget(
            system_metrics,
            max_budget=settings.expansion_budget_max,
        )
    except Exception:
        log.warning("expansion_budget_computation_failed", trace_id=trace_id, exc_info=True)
        expansion_budget = 0

    # FRE-1883, FRE-1884: the place of this turn, built before the gateway recall that uses it.
    turn_place = await build_turn_place(
        user_id=request_user.user_id,
        trace_id=trace_id,
        client_timezone=client_timezone,
        client_position=None,
        memory=memory_service,
    )
    current_turn_place.set(turn_place)

    gateway_output = None
    try:
        memory_adapter = (
            MemoryServiceAdapter(service=memory_service)
            if memory_service and memory_service.driver
            else None
        )
        gateway_output = await run_gateway_pipeline(
            user_message=message,
            session_id=str(session.session_id),
            session_messages=prior_messages,
            trace_id=trace_id,
            mode=get_current_mode(),
            memory_adapter=memory_adapter,
            expansion_budget=expansion_budget,
            user_id=request_user.user_id,
            authenticated=True,
        )
    except Exception as e:
        log.warning(
            "gateway_pipeline_failed",
            trace_id=trace_id,
            error=sanitize_error_message(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        gateway_output = None

    # --- Phase: orchestrator ---
    result: Any = {}
    response_content = ""
    request_started = False
    # FRE-1953: the turn keeps the notes of the model in this recorder, as /chat/stream does.
    chat_recorder = start_turn_recording()
    try:
        from personal_agent.orchestrator import Orchestrator

        orchestrator = Orchestrator()
        session_manager = orchestrator.session_manager

        orchestrator_session = session_manager.get_session(str(session.session_id))
        if not orchestrator_session:
            from personal_agent.orchestrator.channels import Channel

            session_manager.create_session(
                get_current_mode(), Channel.CHAT, session_id=str(session.session_id)
            )

        # FRE-1990: the tool exchanges of earlier turns join the history here, after the turn's
        # model selection is set.
        orchestrator_history, history_dropped, retrieved_pieces = await _history_for_orchestrator(
            session.session_id,
            stored_rows,
            prior_messages,
            messages_dropped_by_window,
            trace_id=trace_id,
            question=message,
        )
        if orchestrator_history:
            session_manager.update_session(
                str(session.session_id),
                messages=orchestrator_history,
                messages_dropped_by_window=history_dropped,
            )

        if scheduler:
            scheduler.notify_request_start()
            request_started = True

        # FRE-2034: the executor no longer clears the Stop flag at its start. This path starts a
        # turn of its own, so an old Stop of the session must not reach it.
        from personal_agent.transport.agui.ws_endpoint import clear_cancel_flag  # noqa: PLC0415

        clear_cancel_flag(str(session.session_id))
        result = await orchestrator.handle_user_request(
            session_id=str(session.session_id),
            user_message=message,
            mode=None,
            channel=None,
            trace_id=trace_id,
            gateway_output=gateway_output,
            user_id=request_user.user_id,
            user_email=request_user.email,
            user_display_name=request_user.display_name,
            eval_mode=(channel.upper() == "EVAL"),
            authenticated=True,
            expansion_budget=expansion_budget,
            turn_place=turn_place,
            probe_turn=request_user.is_probe,
            retrieved_pieces=retrieved_pieces,
            session_visibility=getattr(session, "visibility", None) or "private",
        )

        response_content = result.get("reply", "No response generated")

    except Exception as e:
        error_id = str(uuid4())[:8]
        log.error(
            "orchestrator_call_failed",
            error_id=error_id,
            error=sanitize_error_message(e),
            error_type=type(e).__name__,
            trace_id=trace_id,
            exc_info=True,
        )
        # Do not include exception details in the HTTP response to avoid
        # information exposure; full context is in the structured log.
        response_content = f"An error occurred processing your request. (Error ID: {error_id})"
    finally:
        stop_turn_recording()
        if scheduler and request_started:
            scheduler.notify_request_end()
        # Release the dedup entry so retries work immediately (FRE-392).
        if session_id:
            get_deduplicator().release(session_id, message)
    turn_notes = list(chat_recorder.notes)

    # FRE-1990: the tool exchange of the turn is stored before its answer.
    await save_turn_exchange(session.session_id, result, trace_id=trace_id)

    # Durable side effects: Redis Streams (FRE-158) or legacy fire-and-forget (NoOp bus).
    bus = get_event_bus()
    if isinstance(bus, RedisStreamBus):
        from personal_agent.events.models import STREAM_REQUEST_COMPLETED, RequestCompletedEvent
        from personal_agent.events.session_write_waiter import (
            register_session_write_waiter,
            release_session_write_wait,
        )

        register_session_write_waiter(sid)
        try:
            await bus.publish(
                STREAM_REQUEST_COMPLETED,
                RequestCompletedEvent(
                    trace_id=trace_id,
                    session_id=sid,
                    assistant_response=response_content,
                    source_component="service.app",
                    eval_mode=(channel.upper() == "EVAL"),
                    user_id=request_user.user_id,
                    notes=turn_notes or None,
                    primary_model=_resolve_active_model_attribution(trace_id=trace_id)[0],
                ),
            )
        except Exception:
            release_session_write_wait(sid)
            raise
    else:
        session_uuid = session.session_id
        task = asyncio.create_task(
            _append_assistant_message_background(
                session_uuid, response_content, trace_id, notes=turn_notes
            )
        )
        _pending_append_tasks[sid] = task

    # FRE-1993: the writer of the short versions starts at the end of the turn (see the stream path).
    schedule_version_writer(session.session_id, trace_id)
    # FRE-2033: the early read of the conversation (see the stream path).
    schedule_early_read_after_answer(
        session.session_id,
        request_user.user_id,
        trace_id,
        probe_turn=request_user.is_probe,
        answer_ok=bool(result) and not result.get("error_category"),
    )

    return {
        "session_id": str(session.session_id),
        "response": response_content,
        "trace_id": trace_id,
        "primary_selection": resolved_selection,
        "seshat_effort": effort_level,
    }


# ============================================================================
# WebSocket Ticket Endpoint (ADR-0075 / FRE-388)
# ============================================================================


@app.post("/api/ws-ticket")
async def mint_ws_ticket_endpoint(
    body: dict[str, str],
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> dict[str, Any]:
    """Mint a short-lived single-use WebSocket ticket.

    The PWA calls this over HTTPS before opening a WebSocket connection.
    The returned ticket is passed as a query parameter on the WS handshake,
    avoiding the need to expose the real bearer token in the URL.

    Args:
        body: Must contain ``session_id`` (UUID string).
        request_user: Authenticated user from HTTPS headers.
        db: Database session for ownership verification.

    Returns:
        ``{"ticket": "...", "expires_in": 30}``
    """
    from personal_agent.service.ws_ticket import mint_ws_ticket  # noqa: E402

    session_id_str = body.get("session_id", "")
    try:
        session_uuid = UUID(session_id_str)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="session_id must be a valid UUID") from exc

    repo = SessionRepository(db)
    session = await repo.get(session_uuid, user_id=request_user.user_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    ticket = mint_ws_ticket(request_user, session_uuid)
    return {"ticket": ticket, "expires_in": settings.ws_ticket_ttl_seconds}


# AG-UI Streaming Chat Endpoint (ADR-0046 / FRE-207)
# ============================================================================


async def _resolve_session_selection(
    session_id: str,
    supplied_key: str | None,
    user_id: UUID,
    *,
    trace_id: str,
) -> tuple[str, str]:
    """Resolve the server-authoritative ``primary`` model selection (ADR-0121 §4).

    The selection store row is the source of truth, with a single asymmetry so
    a brand-new session can still honour the user's pick (ADR-0079 invariant 3,
    carried forward from the removed profile pill):

    - **Existing session** → the stored ``primary`` selection wins; ``supplied_key``
      is advisory and **ignored** (a stale/reloaded client cannot overwrite it —
      the sole mutator is the ``PATCH`` selection write). The stored key is
      re-validated through the §6 guardrail, so a catalog change fail-closes to
      the role default rather than resolving a dangling model. A missing row
      (a pre-migration gap) falls back to the binding default.
    - **New session** → adopt ``supplied_key`` when it is a valid selection,
      else the ``primary`` binding default. The value is persisted when the
      background task creates the session row.

    Args:
        session_id: Client-generated session UUID string.
        supplied_key: Advisory ``primary`` deployment key from the request, or
            ``None`` when omitted.
        user_id: Authenticated owner — scopes the read.
        trace_id: Trace id for logging.

    Returns:
        ``(resolved_deployment_key, provenance)`` where provenance is one of
        ``stored`` / ``adopted`` / ``default`` — emitted so a selection flip is
        attributable (invariant 10).
    """
    from personal_agent.config.model_loader import (
        is_selectable_binding,
        load_model_config,
        resolve_selected_deployment,
    )
    from personal_agent.service.repositories.session_model_selection_repository import (
        SessionModelSelectionRepository,
    )

    config = load_model_config()
    session_uuid = UUID(session_id)

    async with AsyncSessionLocal() as db:
        session = await SessionRepository(db).get(session_uuid, user_id=user_id)

    # The selection read runs in its own transaction so a missing table (deploy
    # lag) degrades to the binding default instead of 500-ing every turn.
    stored: str | None = None
    if session is not None:
        try:
            async with AsyncSessionLocal() as db2:
                stored = await SessionModelSelectionRepository(db2).get(session_uuid, "primary")
        except Exception as exc:  # noqa: BLE001 — availability guard, deliberately broad
            log.warning(
                "selection_store_read_failed_falling_back_to_default",
                error=str(exc),
                session_id=session_id,
                trace_id=trace_id,
            )
            stored = None

    if session is not None:
        # Existing session: stored selection is authoritative; supplied ignored.
        if stored is not None:
            return resolve_selected_deployment("primary", stored, config), "stored"
        return resolve_selected_deployment("primary", None, config), "default"

    # New session: adopt a valid supplied key, else the binding default.
    if supplied_key is not None and is_selectable_binding("primary", supplied_key, config):
        return supplied_key, "adopted"
    return resolve_selected_deployment("primary", None, config), "default"


async def _resolve_session_effort(
    session_id: str, supplied: EffortLevel | None, user_id: UUID
) -> tuple[EffortLevel, str]:
    """Resolve the session's Seshat effort level at turn launch (ADR-0157 D2).

    The same asymmetry as :func:`_resolve_session_selection`:

    - **Existing session** → the stored level wins; ``supplied`` is ignored.
    - **New session** → ``supplied``, else ``default_level``. The background task writes the
      value explicitly when it creates the session row.

    Reads one column, not the session's messages.

    Args:
        session_id: Client-generated session UUID string.
        supplied: The level the request carried, or ``None``.
        user_id: Authenticated owner — scopes the read.

    Returns:
        ``(level, provenance)`` with provenance ``stored`` / ``adopted`` / ``default``.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from personal_agent.service.models import SessionModel  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        stored = (
            await db.execute(
                select(SessionModel.seshat_effort).where(
                    SessionModel.session_id == UUID(session_id),
                    SessionModel.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
    if stored is not None:
        level, provenance = hydrate_effort(stored)
        return level, "stored" if provenance == "server-hydrated" else "default"
    if supplied is not None:
        return supplied, "adopted"
    return effort_spec(None).level, "default"


async def _resolve_session_visibility(
    session_id: str, supplied: ConversationVisibility | None, user_id: UUID
) -> ConversationVisibility:
    """Resolve the value of the conversation at turn launch (FRE-674).

    - **Existing session** → the stored value wins. A ``supplied`` value that differs from it
      is refused with 409 ``conversation_visibility_fixed``; the same value is accepted.
    - **New session** → ``supplied``, else ``private``. The background task writes the value
      when it creates the session row. When two devices send the first message together,
      the row of the first one wins, and the background task of the second one reads the
      row, not its own request.

    Args:
        session_id: Client-generated session UUID string.
        supplied: The value the request carried, or ``None``.
        user_id: Authenticated owner — scopes the read.

    Returns:
        ``private`` or ``group``.

    Raises:
        HTTPException: 409 when a stored value differs from the supplied one.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from personal_agent.service.models import SessionModel  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        stored = (
            await db.execute(
                select(SessionModel.visibility).where(
                    SessionModel.session_id == UUID(session_id),
                    SessionModel.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
    if stored is not None:
        value: ConversationVisibility = "group" if stored == "group" else "private"
        if supplied is not None and supplied != value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="conversation_visibility_fixed",
            )
        return value
    return supplied or DEFAULT_CONVERSATION_VISIBILITY


@app.post("/chat/stream")
async def chat_stream_endpoint(
    message: str = Form(...),
    session_id: str = Form(...),
    primary_selection: str | None = Form(default=None),
    seshat_effort: EffortLevel | None = Form(default=None),  # noqa: B008
    visibility: ConversationVisibility | None = Form(default=None),  # noqa: B008
    client_msg_id: str | None = Form(default=None),
    attachments: str | None = Form(default=None),
    client_timezone: str | None = Form(default=None),
    client_position: str | None = Form(default=None),
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
) -> dict[str, str]:
    """AG-UI fire-and-forget chat endpoint for the PWA.

    Accepts a user message via form data, launches the full Seshat orchestrator
    pipeline as a background task, and returns immediately.  The client should
    connect to ``GET /ws/{session_id}`` to receive events as the model replies.

    The ``primary`` model selection is **server-authoritative** (ADR-0079
    invariants, carried to ADR-0121 §4): when omitted the session's stored
    selection is used (never a silent default); when provided for a new
    session it is adopted, validated, and persisted. The resolved selection is
    returned so the client can reconcile.

    Args:
        message: User message text.
        session_id: Client-generated session UUID.
        primary_selection: Optional advisory ``primary`` model deployment key
            (ADR-0121 §4). Existing session → ignored (stored selection wins);
            new session → adopted if valid.
        seshat_effort: Optional Seshat effort level that the selector shows (ADR-0157 D2).
            Existing session → ignored (the stored level wins); new session → stored, or
            ``default_level`` when omitted. Any other value is refused with 422.
        visibility: Optional value of a NEW conversation, ``private`` (the default) or ``group``
            (FRE-674). The first message fixes it. A value on a later message that differs
            from the stored one is refused with 409 (``conversation_visibility_fixed``); the
            same value is accepted. Any other value is refused with 422.
        client_msg_id: Optional client-generated idempotency key (UUID v4).
            When provided, duplicate submissions within the TTL window are
            detected and silently ignored (FRE-392).
        attachments: JSON-encoded list of completed upload dicts (FRE-369),
            or ``None``. Forwarded to the background task; injected into the
            orchestrator message after gateway classification.
        client_timezone: The browser's IANA time zone (FRE-1883). Needs no consent. An invalid
            or missing value falls back to the stored zone, then to the default.
        client_position: JSON ``{latitude, longitude, accuracy_m, captured_at}`` of the device
            (FRE-1883). The gateway drops it when the user's location consent is off.
        request_user: Resolved user identity (injected by FastAPI).

    Returns:
        ``{"session_id": ..., "status": "streaming", "primary_selection": <resolved>,
        "selection_provenance": <provenance>}`` once the background task is
        launched, or the dict with ``"deduplicated": "true"`` when the request
        was a duplicate.

    Raises:
        HTTPException: 422 if ``session_id`` is not a valid UUID v4.
    """
    # FRE-1886: a probe turn whose daily cap is spent is refused with 429 before the dedup entry
    # and the stream task exist.
    if request_user.is_probe:
        await refuse_when_probe_cap_spent()
    # ADR-0154 D6: request receipt, for the turn's time to first token.
    received_monotonic = time.monotonic()
    try:
        UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="session_id must be a valid UUID v4") from exc

    # FRE-1215: adopt the active root span's identity rather than minting an
    # unrelated uuid4. RequestRootSpanMiddleware already has a span open here, and
    # _add_span_context stamps every log record from it (ADR-0129 D4) — a minted id
    # would reach api_costs while Elasticsearch recorded the span's, leaving the two
    # substrates naming the same turn differently and no join able to match them.
    trace_id = read_or_mint_trace_id()

    dedup = get_deduplicator().check_and_record(
        session_id, message, trace_id, client_msg_id=client_msg_id
    )
    if dedup.is_duplicate:
        log.info(
            "chat_stream.deduplicated",
            session_id=session_id,
            trace_id=trace_id,
            original_trace_id=dedup.original_trace_id,
        )
        return {"session_id": session_id, "status": "streaming", "deduplicated": "true"}

    # Validate attachments JSON before task launch so we can surface a 422 (FRE-369).
    # Per-row ownership filtering happens inside the background task after the gateway
    # pipeline (so TaskType routing is unaffected).
    if attachments:
        import json as _json  # noqa: PLC0415

        try:
            _json.loads(attachments)
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="attachments must be valid JSON",
            ) from exc

    # ADR-0121 §4: resolve the server-authoritative primary model selection.
    resolved_selection, selection_provenance = await _resolve_session_selection(
        session_id, primary_selection, request_user.user_id, trace_id=trace_id
    )
    # ADR-0157 D2: the level resolves at launch, by the same rules.
    effort_level, effort_provenance = await _resolve_session_effort(
        session_id, seshat_effort, request_user.user_id
    )
    # FRE-674: the value of the conversation. Refused (409) when it differs from the stored one.
    conversation_visibility = await _resolve_session_visibility(
        session_id, visibility, request_user.user_id
    )

    # FRE-1997: with the queue on, the server is the gate against two turns on one session. The check
    # and the mark have no await between them and the spawn below. The client queues the message.
    if settings.queued_messages_enabled and not try_open(session_id, trace_id):
        get_deduplicator().release(session_id, message, client_msg_id=client_msg_id)
        log.info("chat_stream.refused_turn_running", session_id=session_id, trace_id=trace_id)
        raise HTTPException(status_code=409, detail="turn_running")

    # FRE-2034: the request is accepted. A Stop of an earlier turn must not reach this one, so the
    # old flag goes now, and not at the start of the executor, which would also delete a Stop that
    # comes after this point. A Stop with the id of this request that came before it (the app
    # shows Stop from the send, and the POST leaves later) is set again after the spawn. The
    # turn then ends at its first checkpoint, with no model call, through the one path that
    # releases the dedup entry and the running-turn mark and settles the waiting messages. No
    # await lies between the check, the clear and the spawn.
    from personal_agent.transport.agui.turn_hold import (  # noqa: PLC0415
        is_message_stopped,
        note_stop,
    )
    from personal_agent.transport.agui.ws_endpoint import (  # noqa: PLC0415
        clear_cancel_flag,
        request_cancel,
    )

    stopped_before_request = is_message_stopped(request_user.user_id, session_id, client_msg_id)
    clear_cancel_flag(session_id)

    # ADR-0143 D1: the registry creates the turn task and nowhere else does.
    get_request_task_registry().spawn(
        _process_chat_stream_background(
            session_id=session_id,
            message=message,
            primary_selection_key=resolved_selection,
            seshat_effort=effort_level,
            user_id=request_user.user_id,
            trace_id=trace_id,
            user_email=request_user.email,
            user_display_name=request_user.display_name,
            client_msg_id=client_msg_id,
            attachments_json=attachments,
            received_monotonic=received_monotonic,
            client_timezone=client_timezone,
            client_position=client_position,
            probe_turn=request_user.is_probe,
            session_visibility=conversation_visibility,
        ),
        trace_id=trace_id,
        session_id=session_id,
    )
    if stopped_before_request:
        # The stamp of the Stop must be newer than the start of the turn (FRE-1997), so that the
        # waiting messages stay as drafts.
        note_stop(session_id)
        request_cancel(session_id)
        log.info("chat_stream.stopped_before_request", session_id=session_id, trace_id=trace_id)

    log.info(
        "chat_stream.launched",
        session_id=session_id,
        primary_selection=resolved_selection,
        primary_selection_supplied=primary_selection,
        selection_provenance=selection_provenance,
        seshat_effort=effort_level,
        effort_provenance=effort_provenance,
        trace_id=trace_id,
    )
    return {
        "session_id": session_id,
        "status": "streaming",
        "primary_selection": resolved_selection,
        "selection_provenance": selection_provenance,
        "seshat_effort": effort_level,
        "effort_provenance": effort_provenance,
        "visibility": conversation_visibility,
    }


# ============================================================================
# Memory Endpoints (Phase 2.2)
# ============================================================================


@app.get("/memory/interests")
async def get_user_interests(
    limit: int = 20,
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
) -> dict[str, Any]:
    """Get the caller's interest profile (frequently mentioned entities).

    Scoped to the authenticated user via visibility filter (FRE-229).
    Closes the cross-user data leak hotfix — previously this endpoint
    returned entities across all users.

    Args:
        limit: Maximum number of entities to return.
        request_user: Resolved user identity (injected by FastAPI from
            the CF Access header).

    Returns:
        List of entities sorted by mention frequency, scoped to the caller.
    """
    if not memory_service or not memory_service.connected:
        raise HTTPException(status_code=503, detail="Memory service not available")

    entities = await memory_service.get_user_interests(
        limit=limit,
        user_id=request_user.user_id,
        authenticated=True,
    )
    return {"entities": [e.model_dump() for e in entities]}


@app.post("/memory/query")
async def query_memory(
    query: dict[str, Any],
    request_user: RequestUser = Depends(get_request_user),  # noqa: B008
) -> dict[str, Any]:
    """Query memory graph for the caller's conversations and entities.

    Scoped to the authenticated user via the visibility filter (FRE-229).
    The ``user_id`` field in the query body is overwritten with the
    authenticated identity to prevent a PWA-side modification from
    requesting another user's data.

    Args:
        query: Query parameters (entity_names, entity_types, limit, etc.).
            Any caller-supplied ``user_id`` is ignored.
        request_user: Resolved user identity (injected by FastAPI).

    Returns:
        Memory query results with conversations and entities, scoped to
        the caller.
    """
    if not memory_service or not memory_service.connected:
        raise HTTPException(status_code=503, detail="Memory service not available")

    from personal_agent.memory.models import MemoryQuery

    # Strip any caller-supplied user_id / authenticated flag — these come
    # from the verified identity only, never from the request body.
    safe_query = {k: v for k, v in query.items() if k not in ("user_id", "authenticated")}
    memory_query = MemoryQuery(
        **safe_query,
        user_id=request_user.user_id,
        authenticated=True,
    )
    result = await memory_service.query_memory(
        memory_query,
        feedback_key=query.get("session_id"),
        query_text=query.get("query_text"),
    )
    return result.model_dump()
