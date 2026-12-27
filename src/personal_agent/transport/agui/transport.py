"""AG-UI transport: WebSocket delivery of UI events.

Durably writes internal events to the Postgres ``session_events`` table via
:class:`~personal_agent.transport.agui.event_buffer.SessionEventBuffer`, then
pushes the sequenced envelopes to a bounded per-session asyncio.Queue.
The WebSocket endpoint in
:mod:`personal_agent.transport.agui.ws_endpoint` drains the queue and
streams events to the connected client; on reconnect, events are replayed
from Postgres.

See: docs/architecture_decisions/ADR-0075-websocket-transport.md
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from personal_agent.error_classification import ClassifiedError

from sqlalchemy import text

from personal_agent.app_turn_context import is_app_turn
from personal_agent.config import settings
from personal_agent.conversation_outline import Outline, to_json
from personal_agent.owner_context import is_restricted_turn
from personal_agent.probe_context import is_probe_turn
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.owner_ntfy import push_to_owner
from personal_agent.service.request_tasks import RequestTaskRegistry, get_request_task_registry
from personal_agent.telemetry import get_logger
from personal_agent.transport.agui.adapter import to_agui_event
from personal_agent.transport.agui.constraint_push import constraint_push_message
from personal_agent.transport.agui.event_buffer import SessionEventBuffer
from personal_agent.transport.agui.phone_approval import (
    build_actions,
    phone_approvals,
    plan_offer,
    safe_tool_name,
    usable_reply_url,
)
from personal_agent.transport.agui.turn_state import TurnStatusStore, turn_ended, turn_started
from personal_agent.transport.agui.ws_endpoint import (
    DONE_SENTINEL_TYPE,
    ApprovalDecision,
    WaiterMetadata,
    close_connection_if_current,
    get_active_connection,
    get_cancel_event,
    get_event_queue,
    has_pending_approval_waiter,
    has_pending_constraint_waiter,
    register_constraint_waiter,
    register_waiter,
)
from personal_agent.transport.events import (
    ApprovalModelChoice,
    CancelledEvent,
    ClassifiedErrorEvent,
    ConstraintPauseEvent,
    ConstraintResolvedEvent,
    InternalEvent,
    InterruptEvent,
    Phase,
    PhaseEndEvent,
    PhaseStartEvent,
    StateUpdateEvent,
    TextDeltaEvent,
    ToolApprovalRequestEvent,
    ToolApprovalResolvedEvent,
    ToolEndEvent,
    ToolStartEvent,
)
from personal_agent.transport.turn_summary import record_turn_event

#: The decision that took effect on a card, as ``tool_approval_decisions`` records it.
#: ``approve`` means the call ran once. ``approve_session`` means it ran and a session allow rule
#: was added (ADR-0156 D8.3).
ApprovalOutcome = Literal["approve", "approve_session", "deny", "timeout", "connection_lost"]

log = get_logger(__name__)

# ── Per-session emit serialization (FRE-518) ────────────────────────────────
#
# Concurrent emitters (the main chat coroutine pushing the final response delta
# + the ``cg:turn-projector`` consumer task pushing ``turn_status``) persist on
# separate DB connections, so the ``await buf.append`` resume order can invert
# the Postgres ``seq`` order. A higher-seq event enqueued before a lower-seq one
# then gets permanently dropped by the sender's ``max_sent_seq`` guard and the
# client's ``lastSeq`` guard, orphaning the final response from the live + replay
# paths (ADR-0075). Serialising the ``persist → set seq → enqueue`` critical
# section per session restores the invariant *enqueue order == seq order*.
_session_emit_locks: dict[str, asyncio.Lock] = {}
# Bounded to avoid unbounded growth across distinct sessions; far beyond any
# realistic concurrent-session working set so a held lock is never evicted in
# practice (mirrors the projector's ``_MAX_TRACKED_TRACES`` pattern).
_MAX_EMIT_LOCKS = 4096


def _get_emit_lock(session_id: str) -> asyncio.Lock:
    """Return (creating if needed) the per-session emit-serialization lock.

    Eviction skips any **held** lock (FRE-986): evicting a lock mid-emit would let a
    later emit for that session obtain a *second* lock, breaking the one-stable-lock
    invariant this cache exists to uphold (FRE-518) — and with it the race-freedom of
    the ``phase_state`` snapshot, whose build must be serialized against its session's
    other emits. The oldest *unheld* entry is evicted; if every entry is held (never
    the case below any realistic concurrent-session working set) the cache grows
    transiently rather than corrupt the invariant.
    """
    lock = _session_emit_locks.get(session_id)
    if lock is None:
        if len(_session_emit_locks) >= _MAX_EMIT_LOCKS:
            for candidate, candidate_lock in _session_emit_locks.items():
                if not candidate_lock.locked():
                    del _session_emit_locks[candidate]
                    break
        lock = asyncio.Lock()
        _session_emit_locks[session_id] = lock
    return lock


async def _persist_and_enqueue(session_id: str, make_event: Callable[[], InternalEvent]) -> bool:
    """Persist an event, then enqueue the sequenced envelope for live WS delivery.

    ``make_event`` is called **inside** the per-session emit lock, so the seq order equals
    enqueue order across concurrent emitters (FRE-518) *and* an event whose content is derived
    from mutable in-process state (the ``phase_state`` snapshot, read from ``_phase_registry``)
    is built at seq-assignment time. That is what makes the highest-seq snapshot always reflect
    the latest registry state: were the snapshot built *before* acquiring the lock, a preempted
    ``phase_end`` could enqueue a stale empty snapshot above a concurrent ``phase_start``'s
    snapshot and defeat newest-wins convergence (FRE-986, ADR-0123 §6).

    Args:
        session_id: Target session identifier.
        make_event: Zero-arg factory producing the event to emit, invoked under the lock.

    Returns:
        ``True`` when the event was persisted, so a reconnecting client replays it
        even if the live queue was full. ``False`` when persistence failed and the
        event reached no one (ADR-0154 D6: ``first_token_ms`` is recorded only for a
        push that reached the user's stream).
    """
    async with _get_emit_lock(session_id):
        envelope = to_agui_event(make_event())
        event_type = envelope["type"]
        try:
            async with AsyncSessionLocal() as db:
                buf = SessionEventBuffer(db)
                seq = await buf.append(
                    session_id=UUID(session_id),
                    event_type=event_type,
                    payload=envelope,
                )
            envelope["seq"] = seq
        except Exception:
            log.exception(
                "transport.persist_event_failed", session_id=session_id, event_type=event_type
            )
            return False
        # FRE-1543: the turn running in this context keeps what it sent, for its call history.
        record_turn_event(envelope)

        queue = get_event_queue(session_id)
        try:
            queue.put_nowait(envelope)
        except asyncio.QueueFull:
            log.warning(
                "transport.queue_full",
                session_id=session_id,
                event_type=event_type,
            )
        return True


#: Strong references to the push tasks, so the loop does not drop one before it ends.
_approval_push_tasks: set[asyncio.Task[None]] = set()


def _approval_push_message(
    *,
    tool: str,
    session_id: str,
    timeout_seconds: float,
    reason: str | None = None,
    command: str | None = None,
) -> str:
    """Build the one-line push for a pending approval (FRE-1817).

    The line holds the tool name, the window and the session link. With ``reason`` it also holds
    that fixed sentence (FRE-1998). It never holds the arguments, the card's reason or any task text.

    Args:
        tool: The tool name. A name that is not a plain word becomes "a tool".
        session_id: The session of the card.
        timeout_seconds: The window that is left.
        reason: The fixed sentence for the tool, from the phone table, or ``None`` for none.
        command: The complete command of a bash or run_python card that the owner's switch lets
            into the push (FRE-1998), or ``None``. It goes in the body, on its own line.
    """
    seconds = max(1, round(timeout_seconds))
    window = f"{seconds // 60} minutes" if seconds >= 120 and seconds % 60 == 0 else f"{seconds} s"
    link = f"{settings.pwa_public_origin.rstrip('/')}/c/{session_id}"
    # FRE-1874: the card of ask_owner is a question, not an approval. The name is a literal:
    # the tools package imports this module's types, so an import here would be circular.
    lead = (
        "Seshat has a question for you."
        if tool == "ask_owner"
        else f"Seshat needs your approval for {safe_tool_name(tool)}."
    )
    if reason is not None:
        lead = f"{lead} {reason}"
    if command is not None:
        return f"{lead}\n{command}\nThe card stays open for {window}. {link}"
    return f"{lead} The card stays open for {window}. {link}"


# The wait before the owner push. A module attribute so that a test can drive the clock.
_approval_push_sleep = asyncio.sleep


def schedule_owner_push(
    *,
    message: str,
    still_pending: Callable[[], Awaitable[bool] | bool],
    trace_id: str,
    failure_event: str,
    actions: Callable[[], str | None] | None = None,
    discard_actions: Callable[[], None] | None = None,
) -> asyncio.Task[None]:
    """Schedule one owner push that waits, checks that its question is unanswered, and goes once.

    The push waits ``settings.approval_push_delay_seconds`` and goes only if ``still_pending``
    says so then (FRE-1817, FRE-1821; ADR-0159 A5). The wait runs in its own task. A failure, a slow
    ntfy or an unset URL never blocks, delays or fails the question.

    Args:
        message: The one-line push. It holds no task text and no arguments.
        still_pending: Whether the question has no answer yet. A function, or a coroutine function.
        trace_id: The trace for the log.
        failure_event: The log event for a failed push.
        actions: Builds the ``Actions`` header (the buttons) at the moment the push goes, or
            ``None`` when the push has no buttons (FRE-1998). It runs after the pending check, so
            a card that ended in the delay makes no codes.
        discard_actions: Undoes ``actions`` when the push did not go out, so no code outlives a
            push that nobody can read.

    Returns:
        The task. The caller cancels it when the question resolves.
    """

    async def _send() -> None:
        header: str | None = None
        sent = False
        # A probe turn has no owner behind it: it never pushes (FRE-1998 part C). Nor does a turn
        # of another identity (FRE-2007). The task copies the context of the turn that scheduled
        # it, so a turn that goes on in the background keeps the owner mark.
        if is_probe_turn() or is_restricted_turn():
            return
        try:
            await _approval_push_sleep(settings.approval_push_delay_seconds)
            pending = still_pending()
            if inspect.isawaitable(pending):
                pending = await pending
            if not pending:
                return
            header = actions() if actions is not None else None
            if header is None:
                sent = await push_to_owner(message, trace_id=trace_id)
            else:
                sent = await push_to_owner(message, trace_id=trace_id, actions=header)
        except Exception as exc:
            log.warning(failure_event, failure=type(exc).__name__, trace_id=trace_id)
        finally:
            if header is not None and not sent and discard_actions is not None:
                discard_actions()

    task = asyncio.create_task(_send())
    _approval_push_tasks.add(task)
    task.add_done_callback(_approval_push_tasks.discard)
    return task


def _notify_owner_of_approval(
    *,
    tool: str,
    session_id: str,
    request_id: str,
    trace_id: str,
    timeout_seconds: float,
    has_model_choice: bool = False,
    args: Mapping[str, Any] | None = None,
) -> asyncio.Task[None]:
    """Schedule one owner push for a pending approval, without waiting for it (FRE-1817, FRE-1821).

    The push waits ``settings.approval_push_delay_seconds`` after the card. It goes only if the
    approval waiter is still pending then: the owner has seen the card first. The waiter registry
    is the single source of truth, so an answer, a timeout, a lost connection and a cancelled
    turn all end the wait with no push.

    With ``settings.owner_ntfy_reply_url`` set, the push has buttons (FRE-1998). "Allow once" and
    "Deny" only for a tool that the phone table allows and a card with no model choice. Any other
    card gets "Open" only. With the setting unset the push is the plain one.

    Returns:
        The task. The caller cancels it when the approval resolves.
    """
    reply_url = usable_reply_url()
    link = f"{settings.pwa_public_origin.rstrip('/')}/c/{session_id}"
    offer = plan_offer(
        tool,
        args or {},
        has_model_choice=has_model_choice,
        show_command=settings.approval_push_show_command,
    )

    def make_actions() -> str | None:
        assert reply_url is not None  # noqa: S101 - only called when the buttons are on
        if build_actions(reply_url=reply_url, codes=None, open_link=link) is None:
            return None
        if offer.kind == "open":
            return build_actions(reply_url=reply_url, codes=None, open_link=link)
        codes = phone_approvals.issue(
            session_id, request_id, reply_url, allow=offer.kind == "answer"
        )
        return build_actions(reply_url=reply_url, codes=codes, open_link=link)

    return schedule_owner_push(
        message=_approval_push_message(
            tool=tool,
            session_id=session_id,
            # The push arrives after the delay, so it states the window that is left.
            timeout_seconds=max(0.0, timeout_seconds - settings.approval_push_delay_seconds),
            reason=offer.line if reply_url is not None else None,
            command=offer.command if reply_url is not None else None,
        ),
        still_pending=lambda: has_pending_approval_waiter(session_id, request_id),
        trace_id=trace_id,
        failure_event="transport.approval_push_failed",
        actions=make_actions if reply_url is not None else None,
        discard_actions=lambda: phone_approvals.revoke(session_id, request_id),
    )


def notify_owner_of_budget_question(
    *,
    session_id: str,
    step: int,
    extend_usd: str,
    window_seconds: float,
    trace_id: str,
    still_pending: Callable[[], Awaitable[bool] | bool],
) -> asyncio.Task[None]:
    """Schedule one owner push for a budget question of a dev-agent job (ADR-0159 A5, FRE-1826).

    The same rule as an approval card: the push goes only if the question is still unanswered after
    ``approval_push_delay_seconds``, and only once. The line holds the amount, the window and the
    session link. It never holds the task text.

    Args:
        session_id: The session of the job card.
        step: The step number of the question.
        extend_usd: The amount that Extend adds, as a decimal string.
        window_seconds: The whole answer window, from the card.
        trace_id: The job's trace for the log.
        still_pending: Whether the question has no answer yet.

    Returns:
        The task. The caller cancels it when the job leaves ``awaiting_budget``.
    """
    seconds = max(1, round(window_seconds - settings.approval_push_delay_seconds))
    window = f"{seconds // 60} minutes" if seconds >= 120 and seconds % 60 == 0 else f"{seconds} s"
    link = f"{settings.pwa_public_origin.rstrip('/')}/c/{session_id}"
    message = (
        f"Seshat's build job needs USD {extend_usd} more (step {step}). "
        f"The card stays open for {window}. {link}"
    )
    # FRE-1998: the question of a job that spends money has "Open" only, with no answer button.
    reply_url = usable_reply_url()
    return schedule_owner_push(
        message=message,
        still_pending=still_pending,
        trace_id=trace_id,
        failure_event="transport.budget_push_failed",
        actions=(
            (lambda: build_actions(reply_url=reply_url, codes=None, open_link=link))
            if reply_url is not None
            else None
        ),
    )


async def _push_event(event: InternalEvent, session_id: str) -> bool:
    """Persist a pre-built event, then enqueue it for live WS delivery (FRE-518).

    Returns:
        ``True`` when the event was persisted (see :func:`_persist_and_enqueue`).
    """
    return await _persist_and_enqueue(session_id, lambda: event)


# ── Session-keyed current-phase projection (FRE-986, ADR-0123 §6) ────────────
#
# The phase surface must be a *projection of current phase state*, not an accumulation of the
# event log. ``PhaseStart`` / ``PhaseEnd`` remain on the wire as deltas (they carry the AC-2 gap
# semantics and feed the AC-7 summary), but every transition additionally emits a full-state
# ``phase_state`` snapshot — the complete set of currently-active phases, keyed by session — so a
# reconnecting client converges from the newest message alone and self-corrects when a delta is
# dropped, exactly as ``turn_status`` does (``projector.py`` docstring). Single-instance topology:
# this in-process registry is authoritative (owner-approved 2026-07-25; no Redis bus).


class _PhaseActive(TypedDict):
    """One active-phase entry in a ``phase_state`` snapshot (the client-facing wire shape)."""

    phase: str
    phase_id: str
    started_at: str
    detail: str | None
    parent_id: str | None


class _PhaseSnapshot(TypedDict):
    """The ``phase_state`` full-state payload — every currently-active phase for a session."""

    active: list[_PhaseActive]


@dataclass(frozen=True)
class _PhaseRecord:
    """One currently-active phase instance held in the in-process registry."""

    phase: Phase
    phase_id: str
    started_at: str  # ISO-8601 UTC, held verbatim (AC-3(b) byte-equality)
    detail: str | None
    parent_id: str | None

    def as_active(self) -> _PhaseActive:
        """The snapshot ``active`` entry — the fields a client needs to render this phase."""
        return {
            "phase": self.phase.value,
            "phase_id": self.phase_id,
            "started_at": self.started_at,
            "detail": self.detail,
            "parent_id": self.parent_id,
        }


#: session_id → phase_id → record. A session appears iff it has ≥1 active phase; it self-cleans
#: on the last phase end (``phase_span`` guarantees start/end pairing), so this stays small under
#: normal operation and the cap below is a pure backstop.
_phase_registry: dict[str, dict[str, _PhaseRecord]] = {}
#: Backstop bound on tracked sessions. Reached only on a leak (phases started without a paired
#: end while the process lives); a process crash clears the dict outright. We never evict an
#: *active* session — that would let its next transition emit a false authoritative empty
#: snapshot — so the cap instead rejects a brand-new session, degrading it to delta-only.
_MAX_PHASE_SESSIONS = 8192


def _phase_registry_add(
    session_id: str,
    *,
    phase: Phase,
    phase_id: str,
    started_at: str,
    detail: str | None,
    parent_id: str | None,
) -> bool:
    """Record a started phase, returning whether the session is tracked.

    Session-sticky: an already-tracked session always accepts the phase; a brand-new session is
    rejected at the cap (returns ``False``) so it degrades to delta-only rather than an active
    session ever being evicted (FRE-986).

    Returns:
        ``True`` if the session is tracked (a snapshot should be emitted), ``False`` if rejected.
    """
    phases = _phase_registry.get(session_id)
    if phases is None:
        if len(_phase_registry) >= _MAX_PHASE_SESSIONS:
            log.warning("transport.phase_registry_full", session_id=session_id)
            return False
        phases = _phase_registry[session_id] = {}
    phases[phase_id] = _PhaseRecord(
        phase=phase, phase_id=phase_id, started_at=started_at, detail=detail, parent_id=parent_id
    )
    return True


def _phase_registry_remove(session_id: str, phase_id: str) -> None:
    """Drop an ended phase; drop the session key when it empties (self-clean)."""
    phases = _phase_registry.get(session_id)
    if phases is None:
        return
    phases.pop(phase_id, None)
    if not phases:
        del _phase_registry[session_id]


def _phase_snapshot_value(session_id: str) -> _PhaseSnapshot:
    """The full-state ``phase_state`` payload — all currently-active phases for the session."""
    phases = _phase_registry.get(session_id, {})
    return {"active": [rec.as_active() for rec in phases.values()]}


async def _emit_phase_snapshot(session_id: str) -> None:
    """Emit the current-phase full-state replacement (a ``phase_state`` STATE_DELTA).

    The value is read from ``_phase_registry`` inside the emit lock (via ``_persist_and_enqueue``),
    so the highest-seq snapshot always reflects the latest registry state (race-freedom, FRE-986).
    """
    await _persist_and_enqueue(
        session_id,
        lambda: StateUpdateEvent(
            key="phase_state", value=_phase_snapshot_value(session_id), session_id=session_id
        ),
    )


async def _emit_phase_snapshot_best_effort(session_id: str, phase_id: str) -> None:
    """Emit the ``phase_state`` snapshot, swallowing any failure (AC-6).

    Independent of the paired delta emit: the snapshot fires whether or not the delta
    succeeded, and a snapshot failure is a cosmetic loss that must never fail a turn.
    """
    try:
        await _emit_phase_snapshot(session_id)
    except Exception:
        log.exception(
            "transport.phase_snapshot_emit_failed", session_id=session_id, phase_id=phase_id
        )


#: Why the stream was closed outside the normal path (ADR-0143 D3). The first five are the
#: failure that started the degraded path. ``superseded``, ``no_connection``, ``queue_timeout``,
#: ``close_timeout`` and ``close_failed`` are what the path itself found or did next.
DegradedTrigger = Literal[
    "lock_timeout", "persist_timeout", "persist_failed", "deadline", "shutdown"
]


def _log_degraded(session_id: str, trace_id: str, reason: str) -> None:
    """Log one line of the degraded close, with its reason (ADR-0143 D3b)."""
    log.warning("transport.done_degraded", session_id=session_id, trace_id=trace_id, reason=reason)


async def close_stream_degraded(
    session_id: str,
    trace_id: str,
    *,
    trigger: DegradedTrigger | None,
    registry: RequestTaskRegistry,
) -> None:
    """Close the client stream outside the emit lock (ADR-0143 D3b).

    The caller must have won ``registry.close_once`` for the trace. One budget of
    ``service_request_close_timeout_seconds`` is split in two: the first half for the sentinel
    put, the second half reserved for the raw socket close. The policy is that closure beats
    ordering: the sentinel has no ``seq``, so the persisted series is untouched.

    The path opens with one synchronous section, with no await in it. The section checks for a
    newer live turn on the session, captures the active connection and its generation, and
    decides. A reason is logged at each step that fails, so a later failure adds a second line.

    Args:
        session_id: The session whose stream is closed.
        trace_id: The turn whose close this is. The sentinel carries it.
        trigger: The failure that started the path, logged first. ``None`` logs no first line:
            the normal path found a full queue and the path only finishes the close.
        registry: The registry that holds the turn's record and any newer turn on the session.
    """
    if trigger is not None:
        _log_degraded(session_id, trace_id, trigger)
    if registry.has_newer_live_record(trace_id):
        _log_degraded(session_id, trace_id, "superseded")
        return
    conn = get_active_connection(session_id)
    if conn is None:
        _log_degraded(session_id, trace_id, "no_connection")
        return
    generation = conn.generation
    queue = conn.outbound_queue
    budget = float(settings.service_request_close_timeout_seconds)
    half = budget / 2
    try:
        async with asyncio.timeout(half):
            await queue.put(
                {"type": DONE_SENTINEL_TYPE, "trace_id": trace_id, "generation": generation}
            )
        return
    except TimeoutError:
        _log_degraded(session_id, trace_id, "queue_timeout")
    try:
        async with asyncio.timeout(budget - half):
            await close_connection_if_current(session_id, generation, trace_id=trace_id)
    except TimeoutError:
        _log_degraded(session_id, trace_id, "close_timeout")
    except Exception:
        log.exception(
            "transport.done_degraded",
            session_id=session_id,
            trace_id=trace_id,
            reason="close_failed",
        )


async def emit_done(session_id: str, trace_id: str) -> None:
    """Persist the terminal ``DONE`` row, then enqueue the close sentinel (FRE-518, ADR-0143 D3).

    Lock acquisition and the DONE append run under one ``service_request_close_timeout_seconds``
    bound. Inside the lock the sentinel is enqueued in seq order behind every prior live emit,
    after ``registry.close_once`` is won. The persisted DONE row is what reconnect replay
    delivers. When the lock or the append times out or fails, or the queue is full, the
    degraded close runs outside the lock (:func:`close_stream_degraded`).

    A timeout that fires after the append committed leaves a DONE row and a degraded close.
    That is accepted.

    Args:
        session_id: Target session identifier.
        trace_id: The completed turn's trace_id (FRE-427) — carried on both the
            persisted row (replay) and the close sentinel (live delivery) so a
            client joining on trace_id (e.g. the rating control) never has to
            fall back to a trace_id stashed from an earlier event.
    """
    registry = get_request_task_registry()
    bound = asyncio.timeout(float(settings.service_request_close_timeout_seconds))
    lock_acquired = False
    trigger: DegradedTrigger | None = None
    try:
        async with bound:
            async with _get_emit_lock(session_id):
                lock_acquired = True
                async with AsyncSessionLocal() as db:
                    buf = SessionEventBuffer(db)
                    await buf.append(
                        session_id=UUID(session_id),
                        event_type="DONE",
                        payload={"type": "DONE", "trace_id": trace_id},
                    )
                if not registry.close_once(trace_id, "emit_done"):
                    log.warning(
                        "transport.done_after_close", session_id=session_id, trace_id=trace_id
                    )
                    return
                try:
                    get_event_queue(session_id).put_nowait(
                        {"type": DONE_SENTINEL_TYPE, "trace_id": trace_id}
                    )
                    return
                except asyncio.QueueFull:
                    pass  # this call won close_once: finish the close outside the lock
    except TimeoutError:
        if bound.expired():
            trigger = "persist_timeout" if lock_acquired else "lock_timeout"
        else:
            log.exception("transport.persist_done_failed", session_id=session_id, trace_id=trace_id)
            trigger = "persist_failed"
    except Exception:
        log.exception("transport.persist_done_failed", session_id=session_id, trace_id=trace_id)
        trigger = "persist_failed"
    if trigger is not None and not registry.close_once(trace_id, "degraded"):
        log.warning("transport.done_after_close", session_id=session_id, trace_id=trace_id)
        return
    await close_stream_degraded(session_id, trace_id, trigger=trigger, registry=registry)


async def open_turn(session_id: str, trace_id: str) -> int | None:
    """Mark the start of a turn, before any of its events (FRE-1543).

    Resets the stored tools lane (the send reset, FRE-1538) and records the seq after which
    this turn's events start, so a page that attaches mid-turn replays the turn from its
    start. Best-effort: on failure the turn runs as before, without attach replay.

    Args:
        session_id: The session the turn runs on.
        trace_id: The turn's trace id, for logs.

    Returns:
        The seq the turn's events follow, or ``None`` when it could not be read (the turn is
        then not registered, and :func:`close_turn` must not be called for it).
    """
    try:
        async with AsyncSessionLocal() as db:
            await TurnStatusStore(db).clear_tools(UUID(session_id))
            start_after = await SessionEventBuffer(db).latest_seq(UUID(session_id))
    except Exception:
        log.warning(
            "transport.open_turn_failed", session_id=session_id, trace_id=trace_id, exc_info=True
        )
        return None
    turn_started(session_id, start_after)
    return start_after


def close_turn(session_id: str) -> None:
    """Mark the end of a turn opened by :func:`open_turn` (FRE-1543).

    Args:
        session_id: The session the turn ran on.
    """
    turn_ended(session_id)


def _notify_owner_of_constraint(
    *,
    constraint: str,
    session_id: str,
    request_id: str,
    trace_id: str,
    timeout_seconds: float,
) -> asyncio.Task[None] | None:
    """Schedule one owner push for a pending constraint card, without waiting for it.

    The same rule as an approval card (FRE-1817, FRE-1821): the push waits
    ``approval_push_delay_seconds`` and goes only if the card is still unanswered then. It has
    "Open" only, never an answer button. The line comes from a fixed table and holds no card text.

    Args:
        constraint: The constraint name.
        session_id: The session of the card.
        request_id: The request id of the card.
        trace_id: The trace for the log.
        timeout_seconds: The whole window of the card.

    Returns:
        The task, or ``None`` when the card ends before the push could go. The caller cancels
        the task when the card resolves.
    """
    time_left = timeout_seconds - settings.approval_push_delay_seconds
    if time_left <= 0:
        return None
    link = f"{settings.pwa_public_origin.rstrip('/')}/c/{session_id}"
    reply_url = usable_reply_url()
    return schedule_owner_push(
        message=constraint_push_message(constraint, session_id, time_left),
        still_pending=lambda: has_pending_constraint_waiter(session_id, request_id),
        trace_id=trace_id,
        failure_event="transport.constraint_push_failed",
        actions=(
            (lambda: build_actions(reply_url=reply_url, codes=None, open_link=link))
            if reply_url is not None
            else None
        ),
    )


async def register_and_push_constraint(
    *,
    session_id: str,
    request_id: str,
    event: ConstraintPauseEvent,
    metadata: WaiterMetadata,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Register a constraint waiter, push the pause event, await the decision.

    Registration happens before the push (race-free, ADR-0076). The push runs
    **unconditionally**, including when no WebSocket connection is attached: the
    event is persisted, so a client reconnecting inside the timeout is replayed
    the pause and can still answer it (FRE-928). A caller that genuinely has no
    client — headless, CLI — falls back to the default when the timeout expires.

    A card that is still unanswered after ``approval_push_delay_seconds`` also sends one owner
    push with "Open" only, from a fixed sentence for the constraint (FRE-1998 part C). The push
    ends with the card.

    Args:
        session_id: Target session identifier.
        request_id: Unique identifier for this pause round-trip.
        event: The ``ConstraintPauseEvent`` to deliver once registered.
        metadata: Waiter metadata (options, default) for validation/timeout.
        timeout_seconds: Seconds before the default option auto-applies.

    Returns:
        Resolution payload dict with ``decision``, ``resolution``, and an
        optional ``remember`` flag.
    """
    push_task: asyncio.Task[None] | None = None

    async def _push() -> None:
        nonlocal push_task
        await _push_event(event, session_id)
        # FRE-1998 part C: the owner may be away from the card. The same delayed push as an
        # approval card, with "Open" only. A card that nobody waits on sends none.
        # A card waits whoever started the turn, but the push needs an owner behind it: a turn
        # that the app started, or a session that has had a socket. An eval or `/chat` turn has none.
        # FRE-2007: and an owner behind it. The push goes to the owner's phone, so a card of
        # another identity sends none (``is_restricted_turn``: identities checked, not the owner).
        if (
            has_pending_constraint_waiter(session_id, request_id)
            and not is_restricted_turn()
            and (is_app_turn() or get_cancel_event(session_id) is not None)
        ):
            push_task = _notify_owner_of_constraint(
                constraint=event.constraint,
                session_id=session_id,
                request_id=request_id,
                trace_id=event.trace_id,
                timeout_seconds=timeout_seconds,
            )

    try:
        return await register_constraint_waiter(
            session_id=session_id,
            request_id=request_id,
            timeout_seconds=timeout_seconds,
            metadata=metadata,
            on_registered=_push,
        )
    finally:
        # The card ended (answer, timeout, Stop or a cancelled turn): the wait for the push ends.
        if push_task is not None:
            push_task.cancel()


_OWNER_DECISIONS = frozenset({"approve", "approve_session", "deny"})


async def emit_constraint_resolved(
    *,
    request_id: str,
    session_id: str,
    constraint: str,
    action_id: str,
    resolution: str,
) -> None:
    """Persist + enqueue a ``CONSTRAINT_RESOLVED`` event (ADR-0076)."""
    await _push_event(
        ConstraintResolvedEvent(
            request_id=request_id,
            session_id=session_id,
            constraint=constraint,
            action_id=action_id,
            resolution=resolution,  # type: ignore[arg-type]
        ),
        session_id,
    )


async def emit_tool_approval_resolved(
    *,
    request_id: str,
    session_id: str,
    decision: Literal["approve", "approve_session", "deny"],
    answered_from: Literal["app", "phone"],
) -> None:
    """Persist + enqueue a ``tool_approval_resolved`` event (FRE-1998 part C).

    Args:
        request_id: The request id of the answered card.
        session_id: The session of the card.
        decision: What the owner chose.
        answered_from: ``app`` or ``phone``.
    """
    await _push_event(
        ToolApprovalResolvedEvent(
            request_id=request_id,
            session_id=session_id,
            decision=decision,
            answered_from=answered_from,
        ),
        session_id,
    )


async def emit_cancelled(*, session_id: str, trace_id: str, reason: str = "user_cancel") -> None:
    """Persist + enqueue a ``CANCELLED`` event (ADR-0076 Stop button)."""
    await _push_event(
        CancelledEvent(session_id=session_id, trace_id=trace_id, reason=reason),
        session_id,
    )


async def emit_classified_error(
    *,
    session_id: str,
    trace_id: str,
    classified: ClassifiedError,
) -> None:
    """Persist + enqueue a ``RUN_ERROR`` event (FRE-398).

    Args:
        session_id: Target session identifier.
        trace_id: Trace context identifier for telemetry correlation.
        classified: Structured error description from the classifier.
    """
    await _push_event(
        ClassifiedErrorEvent(
            session_id=session_id,
            trace_id=trace_id,
            category=classified.category,
            reason=classified.reason,
            next_step=classified.next_step,
            actions=list(classified.actions),
            partial=classified.partial,
        ),
        session_id,
    )


async def emit_turn_status(*, session_id: str, value: Mapping[str, Any]) -> None:
    """Persist + enqueue a ``turn_status`` STATE_DELTA event (ADR-0076).

    FRE-1543: the reading is first stored as the session's status snapshot, which an
    attaching page receives on connect. It is stored *before* the push: a page that attaches
    after the event's ``seq`` is allocated then finds the reading in the snapshot, and a page
    that attaches before receives the event live. A failed store never blocks the push.

    Args:
        session_id: Target session identifier.
        value: Turn metrics payload (context tokens, tool iteration, cost).
    """
    try:
        async with AsyncSessionLocal() as db:
            await TurnStatusStore(db).save(UUID(session_id), value)
    except Exception:
        log.warning("transport.turn_status_store_failed", session_id=session_id, exc_info=True)
    await _push_event(
        StateUpdateEvent(key="turn_status", value=dict(value), session_id=session_id),
        session_id,
    )


async def emit_phase_start(
    *,
    session_id: str | None,
    phase: Phase,
    phase_id: str,
    started_at: str,
    detail: str | None = None,
    parent_id: str | None = None,
) -> None:
    """Persist + enqueue a ``PHASE_START`` event (ADR-0123 §2).

    Best-effort by construction: a falsy ``session_id`` (headless / CLI / eval —
    no transport client) is a no-op, and any ``Exception`` from the emit path is
    logged and swallowed so a cosmetic progress failure can never fail a turn
    (AC-6). ``BaseException`` / :class:`asyncio.CancelledError` are deliberately
    **not** caught — a cancelled turn must stay cancelled.

    Args:
        session_id: Target session identifier, or ``None`` to skip emission.
        phase: Which phase began.
        phase_id: Unique id for this phase instance (pairs with the end).
        started_at: ISO-8601 UTC server timestamp of the phase start.
        detail: Optional human-readable qualifier.
        parent_id: Parent phase id when this is a concurrent child.
    """
    if not session_id:
        return
    # Register first (synchronous, authoritative) so the snapshot reflects this start even if
    # the delta emit below fails; a session rejected at the cap degrades to delta-only (FRE-986).
    tracked = _phase_registry_add(
        session_id,
        phase=phase,
        phase_id=phase_id,
        started_at=started_at,
        detail=detail,
        parent_id=parent_id,
    )
    try:
        await _push_event(
            PhaseStartEvent(
                phase=phase,
                phase_id=phase_id,
                session_id=session_id,
                started_at=started_at,
                detail=detail,
                parent_id=parent_id,
            ),
            session_id,
        )
    except Exception:
        log.exception(
            "transport.phase_start_emit_failed",
            session_id=session_id,
            phase=phase.value,
            phase_id=phase_id,
        )
    if tracked:
        await _emit_phase_snapshot_best_effort(session_id, phase_id)


async def emit_phase_end(
    *,
    session_id: str | None,
    phase: Phase,
    phase_id: str,
    parent_id: str | None = None,
    ok: bool = True,
    ended_at: str | None = None,
) -> None:
    """Persist + enqueue a ``PHASE_END`` event (ADR-0123 §2).

    Same best-effort posture as :func:`emit_phase_start` (AC-6).

    Args:
        session_id: Target session identifier, or ``None`` to skip emission.
        phase: Which phase ended.
        phase_id: Id of the phase instance that ended (pairs with its start).
        parent_id: Parent phase id when this ended a concurrent child.
        ok: ``False`` when the phase ended because the wrapped work raised
            (FRE-936 / AC-9(b)); see :class:`~personal_agent.transport.events.PhaseEndEvent`.
        ended_at: ISO-8601 UTC server timestamp of the phase end (ADR-0142, FRE-1391).
            Defaults to ``datetime.now(UTC)`` at call time when omitted, so every
            ``PhaseEndEvent`` this function emits carries a stamp — a pause has no
            measurable duration without one.
    """
    if not session_id:
        return
    if ended_at is None:
        ended_at = datetime.now(UTC).isoformat()
    # Capture tracked-ness before removal: an untracked (rejected) session must not emit a
    # snapshot at all, else it would assert a false authoritative empty state (FRE-986).
    was_tracked = session_id in _phase_registry
    _phase_registry_remove(session_id, phase_id)  # authoritative even if the delta emit fails
    try:
        await _push_event(
            PhaseEndEvent(
                phase=phase,
                phase_id=phase_id,
                session_id=session_id,
                parent_id=parent_id,
                ok=ok,
                ended_at=ended_at,
            ),
            session_id,
        )
    except Exception:
        log.exception(
            "transport.phase_end_emit_failed",
            session_id=session_id,
            phase=phase.value,
            phase_id=phase_id,
        )
    if was_tracked:
        await _emit_phase_snapshot_best_effort(session_id, phase_id)


@asynccontextmanager
async def phase_span(
    *,
    session_id: str | None,
    phase: Phase,
    detail: str | None = None,
    parent_id: str | None = None,
) -> AsyncIterator[str | None]:
    """Emit a ``PHASE_START`` on enter and a paired ``PHASE_END`` on exit.

    Guarantees pairing across every exit path — normal return, early return, or
    exception. A no-op when ``session_id`` is falsy (yields ``None``). The
    generated ``phase_id`` is yielded so a concurrent child can reference it as
    its ``parent_id`` (AC-8): the end only fires after the ``async with`` body
    completes, so a parent span wrapping ``asyncio.gather`` ends strictly after
    its last child (ADR §1).

    FRE-936 / AC-9(b): the paired end reports ``ok=False`` when the body raised
    (any ``BaseException``, including ``asyncio.CancelledError``) so the client
    can tell a failed phase from a successful one — the exception always
    re-raises afterward, so cancellation still propagates.

    Args:
        session_id: Target session identifier, or ``None`` to skip emission.
        phase: Which phase this span represents.
        detail: Optional human-readable qualifier.
        parent_id: Parent phase id when this span is a concurrent child.

    Yields:
        The generated ``phase_id`` for children to reference, or ``None`` when
        emission is skipped.
    """
    if not session_id:
        yield None
        return
    phase_id = uuid4().hex
    await emit_phase_start(
        session_id=session_id,
        phase=phase,
        phase_id=phase_id,
        started_at=datetime.now(UTC).isoformat(),
        detail=detail,
        parent_id=parent_id,
    )
    try:
        yield phase_id
    except BaseException:
        await emit_phase_end(
            session_id=session_id,
            phase=phase,
            phase_id=phase_id,
            parent_id=parent_id,
            ok=False,
        )
        raise
    else:
        await emit_phase_end(
            session_id=session_id,
            phase=phase,
            phase_id=phase_id,
            parent_id=parent_id,
            ok=True,
        )


async def emit_session_selection(*, session_id: str, role: str, deployment_key: str) -> None:
    """Persist + enqueue a ``session_selection`` STATE_DELTA event (ADR-0121 §4).

    Best-effort live notification to the single active client (ADR-0075) that the
    session's server-owned model selection for ``role`` changed. Correctness does
    not depend on delivery — other clients converge via hydration on the session
    GET / WS reconnect. See ADR-0079 §5-6 (invariants inherited).

    Args:
        session_id: Target session identifier.
        role: The role whose selection changed (e.g. ``"primary"``).
        deployment_key: The newly selected catalog deployment key.
    """
    await _push_event(
        StateUpdateEvent(
            key="session_selection",
            value={"role": role, "deployment_key": deployment_key},
            session_id=session_id,
        ),
        session_id,
    )


async def emit_session_effort(*, session_id: str, seshat_effort: str) -> None:
    """Persist + enqueue a ``session_effort`` STATE_DELTA event (ADR-0157 D2).

    Best-effort live notification to the single active client that the session's Seshat
    effort level changed. Other clients converge through the session GET and the attach
    replay, which carries the stored level (ADR-0079 invariants 5, 6 and 10).

    Args:
        session_id: Target session identifier.
        seshat_effort: The newly stored level.
    """
    await _push_event(
        StateUpdateEvent(
            key="session_effort",
            value={"seshat_effort": seshat_effort, "effort_provenance": "server-hydrated"},
            session_id=session_id,
        ),
        session_id,
    )


async def emit_session_visibility(*, session_id: str, visibility: str) -> None:
    """Persist + enqueue a ``session_visibility`` STATE_DELTA event (FRE-674).

    Tells the client the value that the server STORED for the conversation (``private`` or
    ``group``). The ``/chat/stream`` answer of a new conversation holds the value that the turn
    will write; this event is the answer of the stored row. It is sent when the turn creates the
    row, and when the stored value differs from the value that the turn was launched with (a
    second device that sent the first message at the same time, or a row with no valid value,
    which reads as ``private``). Best effort, like :func:`emit_session_effort`.

    Args:
        session_id: Target session identifier.
        visibility: The stored value.
    """
    await _push_event(
        StateUpdateEvent(
            key="session_visibility",
            value={"visibility": visibility},
            session_id=session_id,
        ),
        session_id,
    )


async def emit_dev_job(*, session_id: str, payload: dict[str, object]) -> bool:
    """Persist + enqueue a ``dev_job`` STATE_DELTA event (ADR-0159 D10.6).

    The supervisor sends it from the gateway process, outside any turn. The payload is the
    complete job card, so the newest one wins. A connected client gets it live. A client that
    reconnects with a ``last_seq`` replays it. A page that attaches after the job ended gets the
    snapshot of the ``dev_jobs`` row instead (``ws_endpoint._send_attach_replay``).

    Args:
        session_id: Target session identifier.
        payload: The card, from :func:`personal_agent.dev_agent.job_card.card_payload`.

    Returns:
        ``True`` when the event was persisted (see :func:`_persist_and_enqueue`).
    """
    return await _push_event(
        StateUpdateEvent(key="dev_job", value=payload, session_id=session_id),
        session_id,
    )


async def emit_fact_check(*, session_id: str, payload: Mapping[str, object]) -> bool:
    """Persist + enqueue a ``fact_check`` STATE_DELTA event (FRE-2011).

    The background job of the facts check sends it from the gateway process, outside any turn: once when a
    check starts (``state: "running"``, grey icon) and once when it ends (``done`` or ``failed``, with every
    item). The payload is the whole check of one answer, so the newest event of a ``message_id`` wins. A
    client that reconnects with a ``last_seq`` replays it. The text of the statements goes to the owner's own
    stream only: the session stream is the owner's.

    Args:
        session_id: Target session identifier.
        payload: The check, from :func:`personal_agent.fact_check.views.check_json`.

    Returns:
        ``True`` when the event was persisted (see :func:`_persist_and_enqueue`).
    """
    return await _push_event(
        StateUpdateEvent(key="fact_check", value=dict(payload), session_id=session_id),
        session_id,
    )


async def emit_session_outline(*, session_id: str, outline: Outline | None) -> bool:
    """Persist + enqueue an ``outline`` STATE_DELTA event (FRE-2015).

    The value is the whole outline of the conversation, so the newest event replaces what the client
    shows. ``items`` is ``null`` when the conversation has no outline (any more). The tool sends it
    after each change. The text of the items goes to the stream of the conversation only.

    Args:
        session_id: Target session identifier.
        outline: The list after the change, or ``None`` for none.

    Returns:
        ``True`` when the event was persisted (see :func:`_persist_and_enqueue`).
    """
    return await _push_event(
        StateUpdateEvent(
            key="outline",
            value={"items": None if outline is None else to_json(outline)},
            session_id=session_id,
        ),
        session_id,
    )


async def emit_queued_messages(*, session_id: str, items: Sequence[Mapping[str, object]]) -> bool:
    """Persist + enqueue a ``queued_messages`` STATE_DELTA event (FRE-1997).

    The value is the whole open list of the session (waiting and draft messages), so the newest
    event replaces what the client shows. The server sends it when it changes the list without
    the client's request: at the end of a turn that turned waiting messages into drafts.

    Args:
        session_id: Target session identifier.
        items: The open messages, in the form of ``QueuedMessage.as_json``.

    Returns:
        ``True`` when the event was persisted (see :func:`_persist_and_enqueue`).
    """
    return await _push_event(
        StateUpdateEvent(
            key="queued_messages", value={"items": [dict(i) for i in items]}, session_id=session_id
        ),
        session_id,
    )


async def emit_queue_turn_started(
    *,
    session_id: str,
    trace_id: str,
    message_ids: Sequence[str],
    text: str,
    items: Sequence[Mapping[str, object]],
) -> bool:
    """Persist + enqueue a ``queue_turn_started`` STATE_DELTA event (FRE-1997).

    A turn that the server starts with waiting messages has no send of the client in front of it.
    This event, sent after the turn is registered as in flight and before any of its text, tells
    the client the user message of the turn, so that the client shows it above the answer. It is
    persisted, so a client that reconnects after the turn began still gets it.

    Args:
        session_id: Target session identifier.
        trace_id: The trace id of the new turn.
        message_ids: The ids of the waiting messages that the turn took.
        text: The user message of the turn (the taken messages, joined).
        items: The messages that are still open after the take, in the form of
            ``QueuedMessage.as_json``.

    Returns:
        ``True`` when the event was persisted.
    """
    return await _push_event(
        StateUpdateEvent(
            key="queue_turn_started",
            value={
                "trace_id": trace_id,
                "message_ids": list(message_ids),
                "text": text,
                "items": [dict(i) for i in items],
            },
            session_id=session_id,
        ),
        session_id,
    )


async def emit_queued_message_read(
    *, session_id: str, trace_id: str, message_ids: Sequence[str], text: str, read: bool = True
) -> bool:
    """Persist + enqueue a ``queued_message_read`` STATE_DELTA event (FRE-1997, stage 2).

    The running turn took messages that the owner sent. The client moves them from the list into
    the conversation. With ``read`` true the model call that held them has returned, and the
    bubble says that Seshat read it. With ``read`` false the turn ended (Stop, an error, a
    time-out) before any call returned, and the bubble only says that the message was sent. The
    event is persisted and replayed after a reconnect, so the client keeps the ids and shows each
    message once.

    Args:
        session_id: Target session identifier.
        trace_id: The trace id of the running turn.
        message_ids: The ids of the queued messages that the call held.
        text: The user message that the turn stored (the taken messages, joined).
        read: Whether the model call that held the messages returned.

    Returns:
        ``True`` when the event was persisted.
    """
    return await _push_event(
        StateUpdateEvent(
            key="queued_message_read",
            value={
                "trace_id": trace_id,
                "message_ids": list(message_ids),
                "text": text,
                "read": read,
            },
            session_id=session_id,
        ),
        session_id,
    )


class AGUITransport:
    """AG-UI streaming transport via WebSocket.

    Pushes typed
    internal events through the sequenced dual-write path: Postgres for
    durability, bounded asyncio.Queue for real-time delivery.

    Decision round-trips (tool approvals, constraint pauses, HITL interrupts)
    use the per-connection waiter registry in
    :mod:`personal_agent.transport.agui.ws_endpoint` instead of the retired
    Future registry.
    """

    async def send_text_delta(self, text: str, session_id: str) -> None:
        """Stream an incremental text chunk to the UI.

        Args:
            text: Partial text token or chunk to deliver.
            session_id: Target session identifier.
        """
        await _push_event(TextDeltaEvent(text=text, session_id=session_id), session_id)

    async def send_tool_event(
        self, event: ToolStartEvent | ToolEndEvent | dict[str, Any], session_id: str
    ) -> None:
        """Deliver a tool lifecycle event to the UI (start or end).

        Args:
            event: Tool event payload — either a typed event or a dict with
                ``tool_name`` and optional ``args``/``result_summary``.
            session_id: Target session identifier.
        """
        if isinstance(event, (ToolStartEvent, ToolEndEvent)):
            await _push_event(event, session_id)
        elif isinstance(event, dict):
            tool_name = str(event.get("tool_name", "unknown"))
            if "result_summary" in event:
                await _push_event(
                    ToolEndEvent(
                        tool_name=tool_name,
                        result_summary=str(event["result_summary"]),
                        session_id=session_id,
                    ),
                    session_id,
                )
            else:
                await _push_event(
                    ToolStartEvent(
                        tool_name=tool_name,
                        args=event.get("args", {}),
                        session_id=session_id,
                    ),
                    session_id,
                )
        else:
            log.warning(
                "transport.send_tool_event_unknown_type",
                session_id=session_id,
                event_type=type(event).__name__,
            )

    async def send_state(self, state: Mapping[str, Any], session_id: str) -> None:
        """Push agent state key-value pairs to the UI.

        Args:
            state: JSON-serialisable state mapping.
            session_id: Target session identifier.
        """
        for key, value in state.items():
            await _push_event(
                StateUpdateEvent(key=key, value=value, session_id=session_id),
                session_id,
            )

    async def send_interrupt(self, context: Any, session_id: str) -> Any:
        """Push an interrupt event to the UI.

        Args:
            context: Either an InterruptEvent or a value to wrap.
            session_id: Target session identifier.

        Returns:
            None — response handling via WS is implemented in request_tool_approval.
        """
        if isinstance(context, InterruptEvent):
            await _push_event(context, session_id)
        else:
            await _push_event(
                InterruptEvent(
                    context=str(context),
                    options=["approve", "reject"],
                    session_id=session_id,
                ),
                session_id,
            )
        return None

    async def request_tool_approval(
        self,
        *,
        request_id: str,
        trace_id: str,
        session_id: str,
        tool: str,
        args: Mapping[str, Any],
        risk_level: Literal["low", "medium", "high"],
        reason: str,
        timeout_seconds: float = 180.0,
        worker: str | None = None,
        session_option: bool = False,
        model_choice: ApprovalModelChoice | None = None,
    ) -> ApprovalDecision:
        """Push an approval request event and await the human's decision.

        Pushes a ToolApprovalRequestEvent through the dual-write path so
        the PWA renders an approval card, then blocks on the per-connection
        waiter registry until the client sends an APPROVAL_DECISION message
        or the timeout elapses.

        Args:
            request_id: Unique identifier for this round-trip (UUID string).
            trace_id: Trace context identifier for telemetry correlation.
            session_id: Target session identifier.
            tool: Name of the tool awaiting approval.
            args: Arguments that will be passed to the tool if approved.
            risk_level: Qualitative risk label for the PWA approval card.
            reason: Human-readable explanation of why approval is required.
            timeout_seconds: Seconds before auto-returning a timeout decision.
            worker: The worker type that asks, or ``None`` for the primary.
            session_option: Whether the card offers "allow for this session".
            model_choice: The models that the card lets the owner choose from, or ``None``
                for a card with no choice (ADR-0159 Amendment 1, Q2).

        Returns:
            ApprovalDecision with the human's verdict or a timeout/disconnect.
        """
        expires_at = (datetime.now(UTC) + timedelta(seconds=timeout_seconds)).isoformat()
        push_task: asyncio.Task[None] | None = None

        async def _push() -> None:
            nonlocal push_task
            await _push_event(
                ToolApprovalRequestEvent(
                    request_id=request_id,
                    trace_id=trace_id,
                    session_id=session_id,
                    tool=tool,
                    args=args,
                    risk_level=risk_level,
                    reason=reason,
                    expires_at=expires_at,
                    worker=worker,
                    session_option=session_option,
                    model_choice=model_choice,
                ),
                session_id,
            )
            log.info(
                "transport.approval_request_queued",
                request_id=request_id,
                session_id=session_id,
                trace_id=trace_id,
                tool=tool,
                risk_level=risk_level,
                timeout_seconds=timeout_seconds,
                client_connected=get_active_connection(session_id) is not None,
            )
            # A request that no one waits on (no PWA client ever connected: eval, /chat) sends
            # no push. The check also keeps the push off the refused path.
            # FRE-2007: the push goes to the owner's phone and carries "Allow once", so it needs
            # the owner behind the card. A card of another identity sends none, and so no code
            # exists that a push reply could answer it with.
            if has_pending_approval_waiter(session_id, request_id) and not is_restricted_turn():
                push_task = _notify_owner_of_approval(
                    tool=tool,
                    session_id=session_id,
                    request_id=request_id,
                    trace_id=trace_id,
                    timeout_seconds=timeout_seconds,
                    has_model_choice=model_choice is not None,
                    args=args,
                )

        # Register the waiter BEFORE pushing the event so a fast client reply
        # can never arrive before the waiter exists (ADR-0076 race fix).
        try:
            decision = await register_waiter(
                session_id=session_id,
                request_id=request_id,
                timeout_seconds=timeout_seconds,
                on_registered=_push,
            )
        finally:
            # The approval ended (answer, timeout, lost connection or a cancelled turn): the wait
            # for the owner push ends with it (FRE-1821), and so do the codes of its buttons
            # (FRE-1998).
            if push_task is not None:
                push_task.cancel()
            phone_approvals.revoke(session_id, request_id)
        log.info(
            "transport.approval_decision_received",
            request_id=request_id,
            session_id=session_id,
            trace_id=trace_id,
            tool=tool,
            decision=decision.decision,
        )
        # FRE-1998 part C: every screen drops the card, and one that did not answer can say where
        # the answer came from. A failed push must not fail the tool call: the answer is taken.
        if decision.answered_from is not None:
            try:
                await emit_tool_approval_resolved(
                    request_id=request_id,
                    session_id=session_id,
                    decision=decision.decision if decision.decision in _OWNER_DECISIONS else "deny",  # type: ignore[arg-type]
                    answered_from=decision.answered_from,
                )
            except Exception:
                log.warning(
                    "transport.approval_resolved_event_failed",
                    request_id=request_id,
                    session_id=session_id,
                    trace_id=trace_id,
                    exc_info=True,
                )
        return decision

    async def record_approval_decision(
        self,
        *,
        request_id: str,
        tool_call_id: str | None,
        session_id: str,
        trace_id: str,
        tool: str,
        args_hash: str,
        decision: ApprovalOutcome,
        model_id: str | None = None,
    ) -> None:
        """Persist one card's decision in ``tool_approval_decisions`` (ADR-0159 D10.3).

        Args:
            request_id: The card's request id. The table's key: one row per card.
            tool_call_id: The model's tool call id, or ``None``.
            session_id: The session of the card.
            trace_id: The trace of the turn.
            tool: The tool that asked.
            args_hash: The hash of the arguments that the card showed.
            decision: The decision that took effect.
            model_id: The model that the owner chose on a card that offered a choice
                (ADR-0159 Amendment 1, Q2), or ``None`` for a card with no choice. The column is
                written only for a choice, so a card of any other tool needs no migration 0043.

        Raises:
            Exception: Whatever the database raised. The caller logs it.
        """
        params: dict[str, object] = {
            "rid": request_id,
            "sid": UUID(session_id),
            "cid": tool_call_id,
            "tool": tool,
            "hash": args_hash,
            "decision": decision,
            "trace": trace_id,
        }
        statement = (
            "INSERT INTO tool_approval_decisions "
            "(request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id) "
            "VALUES (:rid, :sid, :cid, :tool, :hash, :decision, :trace)"
        )
        if model_id is not None:
            statement = (
                "INSERT INTO tool_approval_decisions "
                "(request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id, "
                "model_id) "
                "VALUES (:rid, :sid, :cid, :tool, :hash, :decision, :trace, :model)"
            )
            params["model"] = model_id
        async with AsyncSessionLocal() as db:
            await db.execute(text(statement), params)
            await db.commit()
