"""WebSocket transport endpoint (ADR-0075 / FRE-388).

Replaces the SSE endpoint (ADR-0046) with a bidirectional WebSocket
connection.  A single ``GET /ws/{session_id}`` route carries all events
in both directions, eliminating the need for separate POST endpoints
and Future registries.

Key capabilities:
- Reconnect replay via Postgres ``session_events`` table
- Session-scoped decision waiter registries (replaces approval_waiter.py)
- Multi-connection eviction (one active socket per session)
- Application-level PING/PONG keepalive
- Inbound rate limiting and message size enforcement

See: docs/architecture_decisions/ADR-0075-websocket-transport.md
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import Token
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.app_turn_context import bind_app_turn, is_app_turn, reset_app_turn
from personal_agent.config.seshat_effort import hydrate_effort
from personal_agent.config.settings import get_settings
from personal_agent.dev_agent.job_card import JobCardStore
from personal_agent.service.auth import RequestUser
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.models import SessionModel
from personal_agent.service.repositories.session_repository import SessionRepository
from personal_agent.service.ws_ticket import consume_ws_ticket
from personal_agent.telemetry import get_logger
from personal_agent.transport.agui.event_buffer import SessionEventBuffer
from personal_agent.transport.agui.turn_hold import (
    note_card_unanswered,
    note_stop,
    note_stopped_message,
)
from personal_agent.transport.agui.turn_state import TurnStatusStore, turn_start_seq

log = get_logger(__name__)
settings = get_settings()

ws_router = APIRouter(tags=["transport"])

# ── Connection registry ────────────────────────────────────────────────────

WS_CLOSE_SUPERSEDED = 4001
WS_CLOSE_TURN_DEADLINE = 4002


@dataclass
class WaiterMetadata:
    """Metadata stored alongside a constraint waiter for decision validation.

    Attributes:
        constraint: Constraint name this waiter is pausing for.
        options: Valid ``action_id`` values accepted from the client.
        default_option: ``action_id`` applied on timeout, disconnect, or an
            invalid incoming decision.
        created_at: Monotonic time the waiter was registered.
    """

    constraint: str
    options: list[str]
    default_option: str
    created_at: float


@dataclass
class _ConnectionState:
    """Mutable state for an active WebSocket connection.

    Pending decisions are not held here. Constraint waiters (FRE-928) and approval
    waiters (FRE-1677) are session-scoped — see :data:`_session_constraint_waiters` and
    :data:`_session_approval_waiters` — because a mobile client's socket drops and
    returns constantly, and a decision must outlive its connection.

    Liveness is not tracked here: the receiver's bounded
    :data:`AppConfig.ws_ping_timeout_seconds` read wait is the single mechanism that
    detects a client which stopped responding without closing (FRE-928 AC-6). A
    second, unread "last seen" field would only invite false trust.
    """

    websocket: WebSocket
    user: RequestUser
    session_id: str
    outbound_queue: asyncio.Queue[dict[str, Any] | None]
    cancel_requested: bool = False
    #: The task draining the session queue to this socket. A superseding connection stops it
    #: before its own replay, so no item is taken by a socket that can no longer send it.
    sender_task: asyncio.Task[None] | None = None
    #: Counter value taken at connect (ADR-0143 D3b). A close that was decided for one
    #: connection must not reach a later one that replaced it under the same session.
    generation: int = 0


_active_connections: dict[str, _ConnectionState] = {}
_connection_generation = itertools.count(1)


async def close_connection_if_current(session_id: str, generation: int, *, trace_id: str) -> bool:
    """Close the session's socket only if it is still the connection with ``generation``.

    The check and the start of the close have no await between them. A reconnect replaces the
    entry in ``_active_connections``, so a stale caller finds another generation and does nothing.

    Args:
        session_id: The session whose connection the caller decided to close.
        generation: The generation that the caller captured with that connection.
        trace_id: The turn that asks for the close, for the log.

    Returns:
        ``True`` when the socket was closed. ``False`` when no connection with that generation
        is active.
    """
    conn = _active_connections.get(session_id)
    if conn is None or conn.generation != generation:
        log.warning(
            "ws.close_skipped_generation_mismatch",
            session_id=session_id,
            trace_id=trace_id,
            captured_generation=generation,
            current_generation=None if conn is None else conn.generation,
        )
        return False
    await conn.websocket.close(code=WS_CLOSE_TURN_DEADLINE, reason="Turn closed")
    return True


@dataclass
class _ConstraintWaiter:
    """A pending constraint decision, owned by the session rather than a socket.

    Attributes:
        event: Set when the decision resolves (user choice, cancel, or timeout).
        payload: Resolution payload filled in by whichever path resolves it.
        metadata: Options/default used for validation and timeout fallback.
        timeout_task: Background task applying the default when the timeout expires.
    """

    event: asyncio.Event
    payload: dict[str, Any]
    metadata: WaiterMetadata
    timeout_task: asyncio.Task[None] | None = None


#: Pending constraint waiters keyed ``session_id -> request_id -> waiter`` (FRE-928).
#:
#: Session-scoped, not connection-scoped: a brief disconnect is the *normal* condition
#: for a mobile client, so a pending decision must survive one. The transport already
#: persists pause events and replays them from the client's last sequence number, so a
#: client reconnecting inside the timeout receives the card and resolves the original
#: waiter. Only an explicit decision, a Stop press, or the timeout resolves a waiter.
#:
#: This is an in-process registry, which is sound because the service runs as a single
#: uvicorn worker (no ``--workers`` in ``Dockerfile.gateway`` or ``docker-compose.cloud.yml``).
#: Scaling to multiple workers would require moving this to shared state (e.g. Redis).
_session_constraint_waiters: dict[str, dict[str, _ConstraintWaiter]] = {}


@dataclass
class _ApprovalWaiter:
    """A pending tool-approval decision, owned by the session rather than a socket.

    Attributes:
        event: Set when the decision resolves (user answer, cancel, or timeout).
        payload: Resolution payload filled in by whichever path resolves it.
        timeout_task: Background task that applies the timeout decision.
    """

    event: asyncio.Event
    payload: dict[str, Any]
    timeout_task: asyncio.Task[None] | None = None


#: Pending approval waiters keyed ``session_id -> request_id -> waiter`` (FRE-1677).
#:
#: Session-scoped for the reason given on :data:`_session_constraint_waiters`: a mobile
#: socket drops and returns constantly, and the approval card is persisted and replayed
#: to the client that returns. A drop, a supersede or a request that arrives in a gap
#: no longer refuses the call; only an answer, a Stop press, or the timeout resolves a
#: waiter. A timeout still denies, so the call stays fail-closed. In-process, like the
#: registry above.
_session_approval_waiters: dict[str, dict[str, _ApprovalWaiter]] = {}

#: Sessions where an approval timed out with no live socket (FRE-1677). Approvals are
#: serialized per session, so without this each queued approval would wait out its own
#: timeout in the same gap. While a session is here and has no socket,
#: :func:`register_waiter` refuses at once. A connect clears the entry.
_approval_gap_expired: set[str] = set()

#: Per-session cancel event (FRE-1375), keyed ``session_id -> event`` — set the
#: instant ``USER_CANCEL`` arrives, so an in-flight primary model call can wake on
#: it immediately instead of only being polled between tool rounds. Session-scoped
#: rather than living on ``_ConnectionState`` for the same reason as
#: ``_session_constraint_waiters`` above: a reconnect mid-turn (observed in this
#: ticket's own incident — cancels resumed right after a reconnect) replaces the
#: connection object, which would orphan a race already holding the old event.
_session_cancel_events: dict[str, asyncio.Event] = {}


def _get_or_create_cancel_event(session_id: str) -> asyncio.Event:
    """Return the session's cancel event, creating it on first use."""
    evt = _session_cancel_events.get(session_id)
    if evt is None:
        evt = asyncio.Event()
        _session_cancel_events[session_id] = evt
    return evt


def get_active_connection(session_id: str) -> _ConnectionState | None:
    """Return the active connection state for a session, if any."""
    return _active_connections.get(session_id)


def get_cancel_event(session_id: str) -> asyncio.Event | None:
    """Return the session's cancel event, or None if it has never connected (FRE-1375).

    Deliberately non-creating: the executor uses this to decide whether racing an
    in-flight call against cancellation is worth it at all. Only a session that has
    connected at least once (see the connect handler, which eagerly registers the
    event) has any possible source of a ``USER_CANCEL`` — a session_id that has
    never opened a WebSocket connection (most orchestrator unit tests, or a
    background/system call) must get None here, not a freshly-created Event that
    can never be set, which is what re-introduced the pytest-asyncio cross-loop
    phantom-cancel hazard the first version of this gate exists to avoid.

    Args:
        session_id: Session to look up.

    Returns:
        The event, set the instant a ``USER_CANCEL`` arrives for this session, or
        None if this session has never had a connection.
    """
    return _session_cancel_events.get(session_id)


def is_cancel_requested(session_id: str) -> bool:
    """Return whether the user requested cancellation for this session (ADR-0076).

    FRE-2034: the event of the session answers too. A reconnect replaces the connection object
    and its flag (the phone reconnected 0.4 s after a Stop), and the event survives it.

    Args:
        session_id: Session to check.

    Returns:
        True if a ``USER_CANCEL`` was received and not yet cleared.
    """
    conn = _active_connections.get(session_id)
    if conn is not None and conn.cancel_requested:
        return True
    evt = _session_cancel_events.get(session_id)
    return evt is not None and evt.is_set()


def request_cancel(session_id: str) -> None:
    """Set the cancellation flag and event of the session (ADR-0076, FRE-2034).

    A ``USER_CANCEL`` does this, and so does the service for a request whose id the owner stopped
    before the request arrived.

    Args:
        session_id: Session to stop.
    """
    conn = _active_connections.get(session_id)
    if conn is not None:
        conn.cancel_requested = True
    _get_or_create_cancel_event(session_id).set()


def session_has_live_turn(session_id: str) -> bool:
    """Return whether the service runs a turn on the session (FRE-2034).

    Args:
        session_id: Session to check.

    Returns:
        True from the acceptance of a request to the end of its task.
    """
    from personal_agent.service.request_tasks import get_request_task_registry  # noqa: PLC0415

    return bool(get_request_task_registry().has_live_for_session(session_id))


def clear_cancel_flag(session_id: str) -> None:
    """Reset the cancellation flag and event (ADR-0076).

    FRE-2034: the service calls this when it accepts a request and when it starts a queued turn,
    so a Stop of an earlier turn cannot reach the new one. The executor no longer calls it at its
    start, because that deleted each Stop that came after the send. It still calls it after it
    has sent ``CANCELLED``.

    Args:
        session_id: Session whose cancel flag should be cleared.
    """
    conn = _active_connections.get(session_id)
    if conn is not None:
        conn.cancel_requested = False
    evt = _session_cancel_events.get(session_id)
    if evt is not None:
        evt.clear()


# ── Decision waiter API (replaces approval_waiter.py) ──────────────────────


@dataclass(frozen=True)
class ApprovalDecision:
    """Result of a HITL approval round-trip.

    Attributes:
        decision: Outcome of the approval request. ``approve`` allows the call once;
            ``approve_session`` also adds a session allow rule (ADR-0156 D8.3). Any value
            other than these two denies.
        reason: Optional human-supplied explanation for the decision.
        model: The model that the owner chose on a card that offered a choice (ADR-0159
            Amendment 1, Q2), or ``None`` when the answer names none. A value that is not text
            arrives as its text form, so it matches no offered model.
        answers: The owner's answers to a question card (FRE-1874), as the client sent them, or
            ``None``. The waiter does not check them: the tool that asked the questions checks
            them against the questions it showed.
        answered_from: Where the owner answered (FRE-1998 part C): ``app`` or ``phone``. The
            server sets it when it resolves the waiter. ``None`` for a timeout, a lost
            connection or a cancelled turn.
    """

    decision: Literal["approve", "approve_session", "deny", "timeout", "connection_lost"]
    reason: str | None = None
    model: str | None = None
    answers: object | None = None
    answered_from: Literal["app", "phone"] | None = None


@dataclass(frozen=True)
class ConstraintDecision:
    """Result of a constraint pause round-trip (ADR-0076).

    Separate from :class:`ApprovalDecision` because constraint decisions use
    open-ended ``action_id`` values that vary per constraint type, plus a
    ``remember`` flag for persisting a standing preference.

    Attributes:
        decision: The chosen ``action_id`` (validated against waiter options).
        remember: True if the user asked to remember this choice.
        request_id: Identifier of the pause round-trip.
        resolution: How the decision was reached.
    """

    decision: str
    remember: bool
    request_id: str
    resolution: Literal["user_choice", "timeout_default", "connection_lost", "user_cancel"]


async def register_waiter(
    session_id: str,
    request_id: str,
    timeout_seconds: float,
    default_decision: str = "timeout",
    on_registered: Callable[[], Awaitable[None]] | None = None,
) -> ApprovalDecision:
    """Register an approval waiter and block until resolved or timed out.

    The waiter belongs to the session, not to a socket (FRE-1677). A session whose
    socket has dropped waits for its client to return: ``on_registered`` persists the
    card, and a reconnect replays it. The waiter is registered **before**
    ``on_registered`` runs, closing the race where a client responds to a pushed event
    before the waiter exists (ADR-0076).

    Two cases still refuse at once with ``connection_lost``: a session that has never
    opened a socket in this process (eval and ``/chat`` callers have no PWA), and a
    session whose earlier approval already timed out with no socket (see
    :data:`_approval_gap_expired`). ``on_registered`` still runs, so the card is
    persisted for replay.

    Args:
        session_id: Session the waiter belongs to.
        request_id: Unique request identifier for the pending decision.
        timeout_seconds: Seconds before auto-resolving with *default_decision*.
        default_decision: Decision string to use on timeout.
        on_registered: Optional coroutine run after registration (typically the
            event push).

    Returns:
        The resolved decision.

    Raises:
        ValueError: If *request_id* is already pending for the session.
        Exception: Whatever ``on_registered`` raises, after the waiter is
            de-registered (a failed push must not leak a pending waiter).
    """
    if session_id not in _active_connections:
        # A turn that the app started has the owner behind it, also when the app has not opened
        # a socket for the session yet (FRE-1998 part C): the card waits and the push goes out.
        never_connected = get_cancel_event(session_id) is None and not is_app_turn()
        if never_connected or session_id in _approval_gap_expired:
            log.info(
                "ws.approval_waiter_refused_no_client",
                session_id=session_id,
                request_id=request_id,
                reason="never_connected" if never_connected else "earlier_gap_timeout",
            )
            if on_registered is not None:
                await on_registered()
            note_card_unanswered(session_id)  # FRE-1997
            return ApprovalDecision(decision="connection_lost", reason="no active WS connection")
        log.info(
            "ws.approval_waiter_waiting_for_client",
            session_id=session_id,
            request_id=request_id,
            timeout_seconds=timeout_seconds,
        )

    bucket = _session_approval_waiters.setdefault(session_id, {})
    if request_id in bucket:
        raise ValueError(f"approval waiter already registered: {session_id}/{request_id}")
    waiter = _ApprovalWaiter(event=asyncio.Event(), payload={})
    bucket[request_id] = waiter

    # The try opens BEFORE the timeout task and the push: a cancelled turn or a failing
    # push would otherwise leak the entry, as nothing else sweeps a session-scoped waiter.
    try:
        waiter.timeout_task = asyncio.create_task(
            _waiter_timeout(session_id, request_id, timeout_seconds, default_decision),
        )

        if on_registered is not None:
            await on_registered()

        await waiter.event.wait()
    finally:
        if waiter.timeout_task is not None:
            waiter.timeout_task.cancel()
        _discard_approval_waiter(session_id, request_id)

    chosen = waiter.payload.get("model")
    decision = waiter.payload.get("decision", default_decision)
    if decision in ("timeout", "connection_lost"):
        note_card_unanswered(session_id)  # FRE-1997: the owner did not answer this card
    return ApprovalDecision(
        decision=decision,
        reason=waiter.payload.get("reason"),
        model=None if chosen is None else str(chosen)[:200],
        answers=waiter.payload.get("answers"),
        answered_from=_answered_from(waiter.payload),
    )


def _answered_from(payload: dict[str, Any]) -> Literal["app", "phone"] | None:
    """Return where the owner answered, as the server set it in the waiter payload."""
    source = payload.get("answered_from")
    if source == "app":
        return "app"
    if source == "phone":
        return "phone"
    return None


def has_pending_approval_waiter(session_id: str, request_id: str) -> bool:
    """Return whether an approval waiter is registered and still unresolved (FRE-1817).

    A refused request (no client ever connected, or an earlier gap timeout) registers no
    waiter, so nobody waits on it.
    """
    waiter = _session_approval_waiters.get(session_id, {}).get(request_id)
    return waiter is not None and not waiter.event.is_set()


def has_pending_constraint_waiter(session_id: str, request_id: str) -> bool:
    """Return whether a constraint waiter is registered and still unresolved (FRE-1998 part C).

    Args:
        session_id: The session of the card.
        request_id: The request id of the card.

    Returns:
        ``True`` while nobody has answered the card and its timeout has not fired.
    """
    waiter = _session_constraint_waiters.get(session_id, {}).get(request_id)
    return waiter is not None and not waiter.event.is_set()


def begin_app_turn(session_id: str, *, probe: bool = False) -> Token[bool] | None:
    """Mark the current context as a turn that the app started (FRE-1998 part C).

    Call it where the ``/chat/stream`` turn starts, and pass the token to :func:`end_app_turn` in
    a ``finally``. A new turn also clears the gap that an earlier card left in the session
    (:data:`_approval_gap_expired`): the owner started this turn, so its cards wait again. Inside
    the same turn the gap stays.

    Args:
        session_id: The session of the turn.
        probe: ``True`` for a probe identity. A probe turn has no owner behind it: no mark and
            no change to the gap.

    Returns:
        The token for :func:`end_app_turn`, or ``None`` for a probe turn.
    """
    if probe:
        return None
    _approval_gap_expired.discard(session_id)
    return bind_app_turn()


def end_app_turn(token: Token[bool] | None) -> None:
    """Undo :func:`begin_app_turn`.

    Args:
        token: What :func:`begin_app_turn` returned.
    """
    reset_app_turn(token)


def session_has_pending_card(session_id: str) -> bool:
    """Return whether a card of the session waits for the owner (FRE-1998 part C).

    Args:
        session_id: The session to check.

    Returns:
        ``True`` when an approval card or a constraint card is registered and unanswered.
    """
    return any(
        not waiter.event.is_set()
        for waiter in _session_approval_waiters.get(session_id, {}).values()
    ) or any(
        not waiter.event.is_set()
        for waiter in _session_constraint_waiters.get(session_id, {}).values()
    )


def _is_answered_request(session_id: str, payload: dict[str, Any]) -> bool:
    """Return whether a stored event is an approval request that nobody waits on any more.

    A replay leaves such a request out (FRE-1914). The server sends no "resolved" event, and a
    page with its own storage cannot know that another page answered the card.

    "No pending waiter" means "answered, timed out, cancelled, or the turn died" and not "not yet
    registered". :func:`register_waiter` registers the waiter **before** ``on_registered`` stores
    the request, so a stored request always had a waiter. The waiter leaves the registry only
    when its request ends (the ``finally`` there), and a request that no waiter was ever
    registered for was refused at once. A request that is not stored yet is not in a replay, and
    the live queue sends it.

    Call this where no ``await`` falls between the read of the stored events and the check.

    Args:
        session_id: The session of the replay.
        payload: A stored event envelope.

    Returns:
        ``True`` for a ``tool_approval_request`` (any tool, ``ask_owner`` included) with no
        pending waiter. ``False`` for every other event, and for a request with a pending waiter.
    """
    if payload.get("type") != "tool_approval_request":
        return False
    request_id = payload.get("request_id")
    return not (isinstance(request_id, str) and has_pending_approval_waiter(session_id, request_id))


def _discard_approval_waiter(session_id: str, request_id: str) -> None:
    """Remove an approval waiter, dropping the session bucket once it empties."""
    bucket = _session_approval_waiters.get(session_id)
    if bucket is None:
        return
    bucket.pop(request_id, None)
    if not bucket:
        _session_approval_waiters.pop(session_id, None)


async def _waiter_timeout(
    session_id: str,
    request_id: str,
    timeout_seconds: float,
    default_decision: str,
) -> None:
    """Background task that resolves an approval waiter on timeout.

    Resolves against the session registry, not the connection. A timeout with no
    live socket marks the session in :data:`_approval_gap_expired`.
    """
    await asyncio.sleep(timeout_seconds)
    waiter = _session_approval_waiters.get(session_id, {}).get(request_id)
    if waiter is not None and not waiter.event.is_set():
        waiter.payload = {
            "decision": default_decision,
            "reason": f"timed out after {timeout_seconds}s",
        }
        waiter.event.set()
        if session_id not in _active_connections:
            _approval_gap_expired.add(session_id)
        log.info(
            "ws.waiter_timeout",
            request_id=request_id,
            session_id=session_id,
            client_connected=session_id in _active_connections,
        )


async def register_constraint_waiter(
    session_id: str,
    request_id: str,
    timeout_seconds: float,
    metadata: WaiterMetadata,
    on_registered: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Register a constraint-pause waiter and block until resolved (ADR-0076).

    Unlike :func:`register_waiter` (which wraps the result in an
    :class:`ApprovalDecision`), this returns the raw resolution payload so the
    caller can read ``decision`` (action_id), ``resolution``, and ``remember``.
    The waiter is registered before ``on_registered`` runs (race-free push).

    Args:
        session_id: Session the waiter belongs to.
        request_id: Unique identifier for this pause round-trip.
        timeout_seconds: Seconds before auto-resolving with the default option.
        metadata: Constraint metadata (options, default) used for validation
            and timeout resolution.
        on_registered: Optional coroutine run after registration (the pause
            event push). Always invoked — including when no connection is
            active, so the event is persisted and can be replayed on reconnect.

    Returns:
        Resolution payload dict with at least ``decision`` and ``resolution``.

    Raises:
        Exception: Whatever ``on_registered`` raises, after the waiter is
            de-registered (a failed push must not leak a pending waiter).
    """
    bucket = _session_constraint_waiters.setdefault(session_id, {})
    if request_id in bucket:
        # Not reachable today (request_id is a per-pause UUID4), but an overwrite would
        # orphan the first waiter: its timeout task would resolve the survivor, leaving
        # the original awaiting forever with no timeout. Fail loudly instead.
        raise ValueError(f"constraint waiter already registered: {session_id}/{request_id}")

    waiter = _ConstraintWaiter(event=asyncio.Event(), payload={}, metadata=metadata)
    bucket[request_id] = waiter

    # The try opens BEFORE the push and the timeout task: session-scoped waiters
    # lose the accidental sweep that disconnect gave connection-scoped ones, so a
    # cancelled executor or a failing push would otherwise leak the entry forever.
    try:
        waiter.timeout_task = asyncio.create_task(
            _constraint_waiter_timeout(
                session_id, request_id, timeout_seconds, metadata.default_option
            ),
        )

        if on_registered is not None:
            await on_registered()

        await waiter.event.wait()
    finally:
        if waiter.timeout_task is not None:
            waiter.timeout_task.cancel()
        _discard_constraint_waiter(session_id, request_id)

    payload = waiter.payload
    payload.setdefault("decision", metadata.default_option)
    payload.setdefault("resolution", "user_choice")
    if payload["resolution"] != "user_choice":
        note_card_unanswered(session_id)  # FRE-1997: the owner did not answer this card
    return payload


def _discard_constraint_waiter(session_id: str, request_id: str) -> None:
    """Remove a constraint waiter, dropping the session bucket once it empties."""
    bucket = _session_constraint_waiters.get(session_id)
    if bucket is None:
        return
    bucket.pop(request_id, None)
    if not bucket:
        _session_constraint_waiters.pop(session_id, None)


def _get_constraint_waiter(session_id: str, request_id: str) -> _ConstraintWaiter | None:
    """Return the pending constraint waiter for a session/request, if any."""
    return _session_constraint_waiters.get(session_id, {}).get(request_id)


async def _constraint_waiter_timeout(
    session_id: str,
    request_id: str,
    timeout_seconds: float,
    default_option: str,
) -> None:
    """Background task that resolves a constraint waiter on timeout.

    Resolves against the session registry, not the connection: the whole point of
    the timeout is to bound a wait during which no connection may be attached
    (FRE-928 AC-2).
    """
    await asyncio.sleep(timeout_seconds)
    waiter = _get_constraint_waiter(session_id, request_id)
    if waiter is not None and not waiter.event.is_set():
        waiter.payload = {
            "decision": default_option,
            "resolution": "timeout_default",
        }
        waiter.event.set()
        log.info(
            "ws.constraint_waiter_timeout",
            request_id=request_id,
            session_id=session_id,
            default_option=default_option,
        )


def _resolve_waiter(conn: _ConnectionState, request_id: str, payload: dict[str, Any]) -> None:
    """Resolve a pending approval waiter with the given payload.

    The waiter is looked up by **session**, so an answer arriving on a freshly
    reconnected socket resolves the waiter registered before the drop (FRE-1677).
    """
    waiter = _session_approval_waiters.get(conn.session_id, {}).get(request_id)
    if waiter is None:
        log.debug("ws.resolve_unknown_waiter", request_id=request_id, session_id=conn.session_id)
        return
    if waiter.event.is_set():
        log.debug("ws.resolve_already_set", request_id=request_id, session_id=conn.session_id)
        return
    # The server names the source: a client message cannot claim "phone" (FRE-1998 part C).
    waiter.payload = {**payload, "answered_from": "app"}
    waiter.event.set()
    log.info(
        "ws.waiter_resolved",
        request_id=request_id,
        decision=payload.get("decision"),
        session_id=conn.session_id,
    )


def resolve_approval_from_phone(
    session_id: str, request_id: str, decision: Literal["approve", "deny"]
) -> bool:
    """Resolve a pending approval card with a decision from the owner's phone (FRE-1998).

    The answer is ``approve`` (allow this call once) or ``deny``. It is never ``approve_session``:
    the payload holds the decision and a fixed reason, and nothing from the message that carried it.

    Args:
        session_id: The session of the card.
        request_id: The card's request id.
        decision: ``approve`` or ``deny``.

    Returns:
        ``True`` when this call resolved the waiter. ``False`` when no waiter is pending for the
        card: it was answered, timed out, cancelled or never existed.
    """
    waiter = _session_approval_waiters.get(session_id, {}).get(request_id)
    if waiter is None or waiter.event.is_set():
        return False
    waiter.payload = {
        "decision": decision,
        "reason": "answered from the phone",
        "answered_from": "phone",
    }
    waiter.event.set()
    log.info(
        "ws.waiter_resolved",
        request_id=request_id,
        decision=decision,
        session_id=session_id,
        answered_from="phone",
    )
    return True


def _resolve_constraint_decision(
    conn: _ConnectionState, request_id: str, msg: dict[str, Any]
) -> None:
    """Validate and resolve an incoming ``CONSTRAINT_DECISION`` (ADR-0076).

    The decision's ``action_id`` is validated against the waiter's registered
    options. An unknown action is logged and substituted with the default
    option. Unknown/already-resolved request IDs are silently dropped by
    :func:`_resolve_waiter` (idempotency).

    The waiter is looked up by **session**, so a decision arriving on a freshly
    reconnected socket resolves the waiter registered before the drop (FRE-928 AC-5).

    Args:
        conn: Connection the decision arrived on (used for its ``session_id``).
        request_id: Pause round-trip identifier.
        msg: Raw inbound message dict (``decision``, ``remember``).
    """
    waiter = _get_constraint_waiter(conn.session_id, request_id)
    if waiter is None:
        log.debug("ws.resolve_unknown_waiter", request_id=request_id, session_id=conn.session_id)
        return
    if waiter.event.is_set():
        log.debug("ws.resolve_already_set", request_id=request_id, session_id=conn.session_id)
        return

    meta = waiter.metadata
    decision = str(msg.get("decision", ""))
    remember = bool(msg.get("remember", False))

    if decision not in meta.options:
        log.warning(
            "ws.constraint_decision_invalid_action",
            request_id=request_id,
            session_id=conn.session_id,
            received=decision,
            substituted=meta.default_option,
            options=meta.options,
        )
        decision = meta.default_option

    waiter.payload = {"decision": decision, "remember": remember, "resolution": "user_choice"}
    waiter.event.set()
    log.info(
        "ws.waiter_resolved",
        request_id=request_id,
        decision=decision,
        session_id=conn.session_id,
    )


def _resolve_all_waiters_user_cancel(conn: _ConnectionState) -> list[str]:
    """Resolve all pending waiters with ``user_cancel`` (ADR-0076 Stop button).

    Each waiter is resolved with its registered default ``action_id`` and a
    ``user_cancel`` resolution, so any executor awaiting a constraint decision
    unblocks immediately and synthesizes from results gathered so far.

    Covers **both** registries — the session's approval waiters and its constraint
    waiters. An explicit Stop is a genuine user decision, so unlike a disconnect it
    must not leave a waiter riding its timeout (FRE-928, FRE-1677).

    Args:
        conn: Active connection whose waiters should be cancelled.

    Returns:
        The request IDs that were resolved (for telemetry).
    """
    resolved: list[str] = []
    for request_id, approval in _session_approval_waiters.get(conn.session_id, {}).items():
        if approval.event.is_set():
            continue
        # Approval waiters carry no per-request metadata; "timeout" is register_waiter's
        # own default_decision contract.
        approval.payload = {
            "decision": "timeout",
            "resolution": "user_cancel",
        }
        approval.event.set()
        resolved.append(request_id)

    for request_id, waiter in _session_constraint_waiters.get(conn.session_id, {}).items():
        if waiter.event.is_set():
            continue
        waiter.payload = {
            "decision": waiter.metadata.default_option,
            "resolution": "user_cancel",
        }
        waiter.event.set()
        resolved.append(request_id)

    return resolved


# ── Per-session event queues ───────────────────────────────────────────────

#: Close-signal marker enqueued by ``emit_done`` in place of a bare ``None`` so the
#: turn's ``trace_id`` survives to the live DONE frame (FRE-427). ``None`` itself is
#: still accepted by ``_sender`` for backward compatibility with callers (e.g. the
#: WS integration test harness) that have no trace_id to attach.
DONE_SENTINEL_TYPE = "__done_sentinel__"

_session_queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}


def get_event_queue(session_id: str) -> asyncio.Queue[dict[str, Any] | None]:
    """Get or create the bounded event queue for a session.

    Args:
        session_id: Target session.

    Returns:
        Bounded asyncio.Queue (maxsize from settings).
    """
    if session_id not in _session_queues:
        _session_queues[session_id] = asyncio.Queue(maxsize=settings.ws_event_queue_size)
    return _session_queues[session_id]


# ── Authentication helpers ─────────────────────────────────────────────────


async def _authenticate_ws(websocket: WebSocket, session_id_str: str) -> RequestUser | None:
    """Authenticate the WebSocket handshake. Returns None on failure.

    Resolve the handshake identity: the owner in dev mode, else the ticket's user. A probe
    identity (FRE-1886) holds a socket for its own session only (FRE-1887): the ticket route
    mints a ticket only for a session of the caller, and the ticket binds to that session.
    """
    if not settings.gateway_auth_enabled:
        from personal_agent.service.auth import _get_db_session, _get_user_with_display_name

        email = settings.agent_owner_email
        if not email:
            return None
        async with _get_db_session() as db:
            user_id, display_name = await _get_user_with_display_name(db, email)
        return RequestUser(user_id=user_id, email=email, display_name=display_name)

    ticket_id = websocket.query_params.get("ticket", "")
    if not ticket_id:
        log.warning("ws.missing_ticket", session_id=session_id_str)
        return None

    try:
        session_uuid = UUID(session_id_str)
    except ValueError:
        return None

    return consume_ws_ticket(ticket_id, session_uuid)


def _validate_origin(websocket: WebSocket) -> bool:
    """Check the Origin header against the allowlist."""
    origin = websocket.headers.get("origin", "")
    if not origin:
        return not settings.gateway_auth_enabled
    return origin in settings.allowed_ws_origins


# ── Rate limiter ───────────────────────────────────────────────────────────


class _RateLimiter:
    """Sliding-window rate limiter for inbound messages."""

    def __init__(self, max_per_second: int) -> None:
        self._max = max_per_second
        self._timestamps: list[float] = []

    def check(self) -> bool:
        """Return True if the message is within rate limits."""
        now = time.monotonic()
        self._timestamps = [t for t in self._timestamps if now - t < 1.0]
        if len(self._timestamps) >= self._max:
            return False
        self._timestamps.append(now)
        return True


# ── WebSocket endpoint ─────────────────────────────────────────────────────


@ws_router.websocket("/ws/{session_id}")
async def ws_session(websocket: WebSocket, session_id: str) -> None:
    """WebSocket endpoint for bidirectional AG-UI transport.

    Args:
        websocket: The Starlette WebSocket connection.
        session_id: Target session from the URL path.
    """
    # 1. Auth before accept
    log.info("ws.handshake_started", session_id=session_id)
    user = await _authenticate_ws(websocket, session_id)
    if user is None:
        log.warning("ws.auth_failed", session_id=session_id)
        await websocket.close(code=1008, reason="Unauthorized")
        return

    if not _validate_origin(websocket):
        log.warning(
            "ws.origin_rejected", session_id=session_id, origin=websocket.headers.get("origin", "")
        )
        await websocket.close(code=1008, reason="Origin not allowed")
        return

    # Verify session ownership
    async with AsyncSessionLocal() as db:
        repo = SessionRepository(db)
        session = await repo.get(UUID(session_id), user_id=user.user_id)
    if session is None:
        log.warning("ws.session_not_found", session_id=session_id, user_id=str(user.user_id))
        await websocket.close(code=1008, reason="Session not found")
        return

    # 2. Multi-connection eviction
    old_conn = _active_connections.get(session_id)
    if old_conn is not None:
        try:
            await old_conn.websocket.close(code=WS_CLOSE_SUPERSEDED, reason="Superseded")
        except Exception:
            pass
        # FRE-1543: both senders drain the one session queue. Stop the old one before the
        # new one reads its replay, so an item the old sender takes but cannot send is
        # already persisted and the new replay delivers it.
        await _stop_sender(old_conn)
        log.info("ws.evicted_old_connection", session_id=session_id)

    # 3. Accept
    await websocket.accept()
    log.info("ws.connected", session_id=session_id, user_id=str(user.user_id))

    connect = await _receive_connect(websocket, session_id)
    if connect is None:
        try:
            await websocket.close(code=1008, reason="CONNECT required")
        except Exception:
            pass
        return

    queue = get_event_queue(session_id)
    conn = _ConnectionState(
        websocket=websocket,
        user=user,
        session_id=session_id,
        outbound_queue=queue,
        generation=next(_connection_generation),
    )
    _active_connections[session_id] = conn
    _approval_gap_expired.discard(session_id)
    # FRE-1375: create the cancel event now, at first connect, rather than lazily
    # on first race — makes its existence track "has this session ever connected"
    # (stable once true) instead of "is a connection live this instant" (a fact
    # that flickers false during every disconnect/reconnect gap, including one
    # landing mid-call — exactly the incident this ticket reports).
    _get_or_create_cancel_event(session_id)

    # FRE-1815: the page is open, so read the stored level's prompt start into the model
    # server's cache before the first question. Fire-and-forget; it never raises or waits.
    try:
        from personal_agent.orchestrator.prefix_warmup import schedule_prefix_warmup

        schedule_prefix_warmup(
            session_id=session_id,
            user_id=user.user_id,
            effort_level=hydrate_effort(getattr(session, "seshat_effort", None))[0],
            trigger="attach",
            has_history=bool(getattr(session, "messages", None)),
        )
    except Exception as exc:  # a warm-up fault must never fail the connect
        log.warning(
            "prefix_warmup_trigger_failed",
            session_id=session_id,
            trigger="attach",
            error_type=type(exc).__name__,
        )

    sender_task: asyncio.Task[None] | None = None
    receiver_task: asyncio.Task[None] | None = None
    try:
        sender_task = asyncio.create_task(_sender(conn, connect.last_seq, attach=connect.attach))
        conn.sender_task = sender_task
        receiver_task = asyncio.create_task(_receiver(conn))
        done, pending = await asyncio.wait(
            {sender_task, receiver_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError, Exception:
                pass
    except Exception:
        log.exception("ws.handler_error", session_id=session_id)
    finally:
        if _active_connections.get(session_id) is conn:
            _active_connections.pop(session_id, None)
        try:
            await websocket.close()
        except Exception:
            pass
        log.info("ws.disconnected", session_id=session_id)


# ── Sender task ────────────────────────────────────────────────────────────


async def _stop_sender(conn: _ConnectionState) -> None:
    """Cancel a superseded connection's sender and wait (bounded) until it has stopped."""
    task = conn.sender_task
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.wait({task}, timeout=_SENDER_STOP_TIMEOUT_S)


#: Bound on waiting for a superseded sender to stop. Cancellation lands at its next await,
#: so this is only reached if the old socket's send is wedged.
_SENDER_STOP_TIMEOUT_S = 2.0


#: The shape of a page id: a UUID that the page makes at load (FRE-1914).
_PAGE_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class _ConnectRequest:
    """The client's CONNECT handshake.

    Attributes:
        last_seq: The client's watermark — replay everything after it (0: no replay).
        attach: True for a page that holds nothing in memory (load, reload, session switch,
            FRE-1543): the server sends the status snapshot and replays the in-flight turn.
    """

    last_seq: int
    attach: bool


async def _receive_connect(ws: WebSocket, session_id: str) -> _ConnectRequest | None:
    """Read the required CONNECT message before starting concurrent WS tasks."""
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
        msg = json.loads(raw)
    except asyncio.TimeoutError, json.JSONDecodeError, WebSocketDisconnect:
        log.warning("ws.connect_handshake_failed", session_id=session_id)
        return None

    if msg.get("type") != "CONNECT":
        log.warning("ws.expected_connect", session_id=session_id, got=msg.get("type"))
        return None

    last_seq: int = msg.get("last_seq", 0)
    attach = msg.get("attach") is True
    # FRE-1914: a random id per page load and the display mode, only to tell pages apart in the
    # log. An older client sends neither. A value that is not of the expected shape is dropped.
    page_id = msg.get("page_id")
    display_mode = msg.get("display_mode")
    log.debug(
        "ws.connect_received",
        session_id=session_id,
        last_seq=last_seq,
        attach=attach,
        page_id=page_id if isinstance(page_id, str) and _PAGE_ID_RE.fullmatch(page_id) else None,
        display_mode=display_mode if display_mode in ("standalone", "browser") else None,
    )
    return _ConnectRequest(last_seq=last_seq, attach=attach)


async def _load_job_card(db: AsyncSession, session_id: UUID) -> dict[str, object] | None:
    """Read the card of the session's newest dev-agent job (ADR-0159 D10.6, FRE-1688).

    The card is secondary: a failed read is logged and the page still attaches.

    Args:
        db: The attach replay's open session.
        session_id: The session.

    Returns:
        The card payload, or ``None`` when the session has no job or the read failed.
    """
    try:
        return await JobCardStore(db).latest(session_id)
    except Exception:
        log.exception("ws.attach_job_card_failed", session_id=str(session_id))
        return None


async def _send_attach_replay(conn: _ConnectionState) -> int | None:
    """Bring a page that holds nothing in memory up to date (FRE-1543).

    The page has just hydrated its message history over REST. In this order:

    1. Discard the session queue. Every item in it is older than this read or is replayed
       in step 4 (events are persisted before they are enqueued). This also drops a stale
       DONE sentinel that would otherwise close this socket at once.
    2. Read the replay start: the in-flight turn's start, else the session's last seq.
    3. Read the status snapshot. It is read after step 2, and ``emit_turn_status`` stores a
       reading before it persists the event, so a reading at or below the step-2 seq is in
       the snapshot and a later one arrives live.
    4. Send the snapshot (only when one exists: absent is never sent as zero), then the
       session's stored Seshat effort level as a ``session_effort`` STATE_DELTA (ADR-0157 D2:
       the reconnect carries the level), replay the in-flight turn, send the card of the
       session's newest dev-agent job as a ``dev_job`` STATE_DELTA (ADR-0159 D10.6: it is built
       from the job row and goes last, so it wins over a replayed older event), and close the
       replay with
       ``REPLAY_COMPLETE`` carrying the highest seq sent and whether a turn is still running.
       The replay leaves out a ``tool_approval_request`` that nobody waits on (FRE-1914,
       :func:`_is_answered_request`). The watermark still covers its seq.

    Args:
        conn: The attaching connection.

    Returns:
        The highest seq sent (the live loop's duplicate guard), or ``None`` if the socket
        closed.
    """
    ws = conn.websocket
    session_id = conn.session_id
    sid = UUID(session_id)

    while True:
        try:
            conn.outbound_queue.get_nowait()
        except asyncio.QueueEmpty:
            break

    inflight_start = turn_start_seq(session_id)
    try:
        async with AsyncSessionLocal() as db:
            buf = SessionEventBuffer(db)
            latest = await buf.latest_seq(sid)
            snapshot = await TurnStatusStore(db).load(sid)
            stored_effort = (
                await db.execute(
                    select(SessionModel.seshat_effort).where(SessionModel.session_id == sid)
                )
            ).scalar_one_or_none()
            replay_after = latest if inflight_start is None else min(inflight_start, latest)
            events = await buf.replay(sid, after_seq=replay_after)
            job_card = await _load_job_card(db, sid)
    except Exception:
        # The socket closes and the client attaches again with backoff; log why.
        log.exception("ws.attach_replay_failed", session_id=session_id)
        return None

    frames: list[dict[str, Any]] = []
    if snapshot is not None:
        frames.append(
            {
                "type": "STATE_DELTA",
                "data": {"key": "turn_status", "value": snapshot},
                "session_id": session_id,
                "seq": None,
            }
        )
    seshat_effort, effort_provenance = hydrate_effort(stored_effort)
    frames.append(
        {
            "type": "STATE_DELTA",
            "data": {
                "key": "session_effort",
                "value": {"seshat_effort": seshat_effort, "effort_provenance": effort_provenance},
            },
            "session_id": session_id,
            "seq": None,
        }
    )
    max_sent_seq = replay_after
    saw_done = False
    for evt in events:
        payload = evt["payload"]
        seq = int(evt["seq"])
        payload["seq"] = seq
        saw_done = saw_done or payload.get("type") == "DONE"
        # FRE-1914: the watermark covers a request that is left out, so the live loop does not
        # send it again. The client takes the hole (REPLAY_COMPLETE flushes behind it).
        max_sent_seq = max(max_sent_seq, seq)
        if _is_answered_request(session_id, payload):
            continue
        frames.append(payload)
    if job_card is not None:
        # After the replayed events: the row is newer than any persisted event, so it wins.
        frames.append(
            {
                "type": "STATE_DELTA",
                "data": {"key": "dev_job", "value": job_card},
                "session_id": session_id,
                "seq": None,
            }
        )
    frames.append(
        {
            "type": "REPLAY_COMPLETE",
            "seq": None,
            "last_seq": max_sent_seq,
            "turn_in_flight": inflight_start is not None and not saw_done,
        }
    )

    for frame in frames:
        try:
            await ws.send_text(json.dumps(frame, default=str))
        except RuntimeError:
            return None
    log.info(
        "ws.attach_replayed",
        session_id=session_id,
        replay_after=replay_after,
        replayed=len(events),
        snapshot=snapshot is not None,
        turn_in_flight=inflight_start is not None and not saw_done,
    )
    return max_sent_seq


def _turn_state_frame(*, running: bool) -> dict[str, Any]:
    """Build the live-only frame that says whether the service runs a turn (FRE-2034).

    Args:
        running: Whether a turn of the session runs.

    Returns:
        The frame. It has no seq, so it never moves the watermark of the client. An old app
        has no case for the type and ignores it.
    """
    return {"type": "TURN_STATE", "seq": None, "turn_running": running}


async def _sender(conn: _ConnectionState, last_seq: int, *, attach: bool = False) -> None:
    """Drain the outbound queue and send events over the WebSocket."""
    ws = conn.websocket
    queue = conn.outbound_queue
    session_id = conn.session_id
    max_sent_seq = last_seq

    if attach:
        attached_seq = await _send_attach_replay(conn)
        if attached_seq is None:
            return
        max_sent_seq = attached_seq

    # Replay from Postgres only on reconnect (last_seq > 0). Fresh connections
    # (last_seq == 0) skip replay — a client with no watermark has nothing to
    # resume from, and its events arrive via the live queue.
    #
    # Persistence is not fire-and-forget: ``_persist_and_enqueue`` awaits the
    # commit *before* enqueuing, inside the per-session emit lock, so commit
    # order equals enqueue order (FRE-518). That is what makes REPLAY_COMPLETE
    # below authoritative — anything the client has already seen above a hole
    # was enqueued after the hole's own row committed, so replay will find it.
    if last_seq > 0 and not attach:
        async with AsyncSessionLocal() as db:
            buf = SessionEventBuffer(db)

            oldest = await buf.oldest_available_seq(UUID(session_id))
            # The client's *next* expected event is last_seq + 1; a gap exists
            # only when even that has already been swept. ``oldest == last_seq + 1``
            # means nothing is missing — reporting a gap there makes the client
            # discard live state and refetch the whole session history (FRE-1040).
            if oldest is not None and last_seq + 1 < oldest:
                gap_msg = json.dumps(
                    {
                        "type": "REPLAY_GAP",
                        "seq": None,
                        "oldest_available_seq": oldest,
                    }
                )
                try:
                    await ws.send_text(gap_msg)
                except RuntimeError:
                    return
                log.info("ws.replay_gap", session_id=session_id, last_seq=last_seq, oldest=oldest)

            events = await buf.replay(UUID(session_id), after_seq=last_seq)

        for evt in events:
            payload = evt["payload"]
            seq = int(evt["seq"])
            if seq <= max_sent_seq:
                continue
            payload["seq"] = seq
            if _is_answered_request(session_id, payload):
                # FRE-1914: left out. The watermark moves past it, so the live loop does not
                # send it again, and REPLAY_COMPLETE below tells the client about the hole.
                max_sent_seq = seq
                continue
            try:
                await ws.send_text(json.dumps(payload, default=str))
            except RuntimeError:
                return
            max_sent_seq = seq

        # Terminate the replay with an explicit marker: "that is everything I
        # hold above your watermark" (FRE-1040). The client dispatches only a
        # contiguous run, so a hole stalls it; this is the only sound signal
        # that the hole cannot be filled and the buffer may be flushed past it.
        # Without it the client can only guess on a timer, and advancing the
        # watermark on a guess is exactly what FRE-590 removed.
        try:
            # FRE-2034: `turn_running` tells the page whether the service runs a turn. A page that
            # shows a running turn that the service does not run missed its end (another page of
            # one browser shares the watermark and may have read the DONE). It is a new name, not
            # `turn_in_flight`: an old app reads `turn_in_flight` as the end of an attach, and a
            # reconnect just after a send must not touch it. Before the request of a send is
            # accepted, "no turn" is the normal state, and the new page ignores it until it knows
            # that its POST arrived.
            await ws.send_text(
                json.dumps(
                    {
                        "type": "REPLAY_COMPLETE",
                        "seq": None,
                        "turn_running": session_has_live_turn(session_id),
                    }
                )
            )
        except RuntimeError:
            return

    # Live drain loop
    while True:
        try:
            item = await queue.get()
        except asyncio.CancelledError:
            return
        if item is not None and item.get("type") == DONE_SENTINEL_TYPE:
            # ADR-0143 D3b: a degraded sentinel is tagged with the generation it was decided
            # for. One that was queued behind a reconnect must not close the new connection.
            sentinel_generation = item.get("generation")
            if sentinel_generation is not None and sentinel_generation != conn.generation:
                log.warning(
                    "ws.stale_close_sentinel_skipped",
                    session_id=session_id,
                    trace_id=item.get("trace_id"),
                    sentinel_generation=sentinel_generation,
                    connection_generation=conn.generation,
                )
                continue
        if item is None or item.get("type") == DONE_SENTINEL_TYPE:
            done_trace_id = item.get("trace_id") if item is not None else None
            try:
                await ws.send_text(
                    json.dumps({"type": "DONE", "seq": None, "trace_id": done_trace_id})
                )
            except RuntimeError:
                pass
            return
        item_seq = item.get("seq")
        if isinstance(item_seq, int):
            if item_seq <= max_sent_seq:
                log.debug(
                    "ws.skip_duplicate_live_event",
                    session_id=session_id,
                    seq=item_seq,
                    max_sent_seq=max_sent_seq,
                    event_type=item.get("type"),
                )
                continue
            max_sent_seq = item_seq
        try:
            await ws.send_text(json.dumps(item, default=str))
        except RuntimeError:
            return


# ── Receiver task ──────────────────────────────────────────────────────────


async def _send_current_card(
    conn: _ConnectionState,
    job_id: UUID | None,
    step: int | None,
    result: str,
    *,
    stop_result: str | None = None,
) -> None:
    """Send the session's current dev-job card, with the result of the owner's answer.

    The PWA turns its buttons back on when the result is not ``accepted`` (FRE-1826 review). The
    card is the job's own when the job belongs to this session, else the session's newest job.
    Never raises: the card is best effort.

    Args:
        conn: The connection that sent the answer.
        job_id: The job named by the message, or ``None`` when the message had no valid job id.
        step: The step named by the message, or ``None``.
        result: ``accepted``, a refusal reason, ``no_supervisor``, ``bad_message`` or ``error``.
        stop_result: The result of the owner's Stop request (FRE-1948), or ``None`` when the
            message was a budget answer. It goes on the card as ``stop_answer``.
    """
    from personal_agent.dev_agent.gateway import running_pool  # noqa: PLC0415
    from personal_agent.dev_agent.job_card import (  # noqa: PLC0415
        JOB_CARD_SQL,
        card_context,
        card_payload,
    )
    from personal_agent.dev_agent.jobs import END_STATES, JobState  # noqa: PLC0415
    from personal_agent.transport.agui.transport import emit_dev_job  # noqa: PLC0415

    try:
        session_id = UUID(conn.session_id)
        payload: dict[str, object] | None = None
        pool = running_pool()
        if pool is not None:
            row = None
            if job_id is not None:
                row = await pool.fetchrow(JOB_CARD_SQL + " WHERE j.id = $1", job_id)
                if row is not None and row["session_id"] != session_id:
                    row = None  # never send the card of another session's job
            if row is None:
                row = await pool.fetchrow(
                    JOB_CARD_SQL + " WHERE j.session_id = $1 ORDER BY j.created_at DESC LIMIT 1",
                    session_id,
                )
            if row is not None:
                ended = JobState(str(row["state"])) in END_STATES
                payload = card_payload(
                    row, event="end" if ended else "state", step=None, context=card_context()
                )
        else:
            async with AsyncSessionLocal() as db:
                payload = await JobCardStore(db).latest(session_id)
        if payload is None:
            return
        payload["budget_answer"] = None if step is None else {"step": step, "result": result}
        if stop_result is not None:
            payload["stop_answer"] = {"result": stop_result}
        await emit_dev_job(session_id=conn.session_id, payload=payload)
    except Exception as exc:  # noqa: BLE001 — a lost card never ends the receiver
        log.warning(
            "ws.budget_card_failed", session_id=conn.session_id, error_type=type(exc).__name__
        )


async def handle_budget_decision(conn: _ConnectionState, msg: dict[str, Any]) -> None:
    """Record the owner's Extend or Stop for a dev-agent job's budget question (ADR-0159 A1.6).

    The message names the job, the step and the decision. It names no amount: the amounts come
    from the pause row. The connection's user and session must be the job's. A refused answer
    changes nothing. Whatever happens, the job's current card goes back with the result of the
    answer, so the buttons never stay off for an answer that did not take (FRE-1826 review). The
    row lock wait is short: a busy job answers ``busy`` and the owner can try again. It never
    raises: a bad message must not end the receiver.

    Args:
        conn: The connection that sent the message.
        msg: The decoded message: ``job_id``, ``step`` (int) and ``decision`` (``extend``/``stop``).
    """
    from personal_agent.dev_agent.budget import AnswerRefused, answer_step  # noqa: PLC0415
    from personal_agent.dev_agent.gateway import running_pool  # noqa: PLC0415
    from personal_agent.dev_broker.config import load_broker_config  # noqa: PLC0415

    if conn.user.is_probe:
        # A budget answer is an owner control, and a probe starts no dev-agent job (FRE-1887).
        log.warning("ws.budget_decision_refused_for_probe", session_id=conn.session_id)
        return

    step, decision = msg.get("step"), msg.get("decision")
    job_id: UUID | None = None
    try:
        job_id = UUID(str(msg.get("job_id")))
        session_id = UUID(conn.session_id)
    except ValueError:
        log.warning("ws.budget_decision_bad_id", session_id=conn.session_id)
        await _send_current_card(conn, None, None, "bad_message")
        return
    step_no = step if isinstance(step, int) and not isinstance(step, bool) else None
    if step_no is None or not isinstance(decision, str):
        log.warning("ws.budget_decision_bad_shape", session_id=conn.session_id)
        await _send_current_card(conn, job_id, step_no, "bad_message")
        return
    pool = running_pool()
    if pool is None:
        log.warning("ws.budget_decision_no_supervisor", session_id=conn.session_id)
        await _send_current_card(conn, job_id, step_no, "no_supervisor")
        return
    result_name = "error"
    try:
        result = await answer_step(
            pool,
            job_id=job_id,
            session_id=session_id,
            user_id=conn.user.user_id,
            step=step_no,
            decision=decision,
            month_default_cap_usd=load_broker_config().month_cap_usd,
            now=datetime.now(timezone.utc),
        )
        result_name = result.reason if isinstance(result, AnswerRefused) else "accepted"
        log.info(
            "ws.budget_decision",
            session_id=conn.session_id,
            job_id=str(job_id),
            step=step_no,
            decision=decision,
            result=result_name,
        )
    except Exception as exc:  # noqa: BLE001 — a failed answer never ends the receiver
        log.error(
            "ws.budget_decision_failed",
            session_id=conn.session_id,
            error_type=type(exc).__name__,
        )
    await _send_current_card(conn, job_id, step_no, result_name)


async def handle_job_stop(conn: _ConnectionState, msg: dict[str, Any]) -> None:
    """Record the owner's Stop for a running dev-agent job (ADR-0159 Amendment 2, A6; FRE-1948).

    It uses the authentication and the ownership check of the budget answer: the connection's user
    and session must be the job's, and a probe connection is refused. The request only records the
    stop on the job's token. The supervisor owns the job and ends it. The job's current card goes
    back with the result, so the Stop button never stays off for a request that did not take. It
    never raises: a bad message must not end the receiver.

    Args:
        conn: The connection that sent the message.
        msg: The decoded message: ``job_id``.
    """
    from personal_agent.dev_agent.gateway import running_pool  # noqa: PLC0415
    from personal_agent.dev_agent.owner_stop import request_owner_stop  # noqa: PLC0415

    if conn.user.is_probe:
        # A stop is an owner control, and a probe starts no dev-agent job (FRE-1887).
        log.warning("ws.job_stop_refused_for_probe", session_id=conn.session_id)
        return

    job_id: UUID | None = None
    try:
        job_id = UUID(str(msg.get("job_id")))
        session_id = UUID(conn.session_id)
    except ValueError:
        log.warning("ws.job_stop_bad_id", session_id=conn.session_id)
        await _send_current_card(conn, None, None, "bad_message", stop_result="bad_message")
        return
    pool = running_pool()
    if pool is None:
        log.warning("ws.job_stop_no_supervisor", session_id=conn.session_id)
        await _send_current_card(conn, job_id, None, "no_supervisor", stop_result="no_supervisor")
        return
    result_name = "error"
    try:
        result_name = await request_owner_stop(
            pool,
            job_id=job_id,
            session_id=session_id,
            user_id=conn.user.user_id,
            now=datetime.now(timezone.utc),
        )
        log.info("ws.job_stop", session_id=conn.session_id, job_id=str(job_id), result=result_name)
    except Exception as exc:  # noqa: BLE001 — a failed request never ends the receiver
        log.error("ws.job_stop_failed", session_id=conn.session_id, error_type=type(exc).__name__)
    await _send_current_card(conn, job_id, None, result_name, stop_result=result_name)


async def _receiver(conn: _ConnectionState) -> None:
    """Read inbound WS messages and route to handlers."""
    ws = conn.websocket
    rate_limiter = _RateLimiter(settings.ws_rate_limit_per_second)

    while True:
        try:
            raw = await asyncio.wait_for(
                ws.receive_text(),
                timeout=float(settings.ws_ping_timeout_seconds),
            )
        except asyncio.TimeoutError:
            log.info("ws.inactivity_timeout", session_id=conn.session_id)
            try:
                await ws.close(code=1001, reason="Inactivity timeout")
            except Exception:
                pass
            return
        except WebSocketDisconnect:
            return

        if len(raw) > settings.ws_max_message_size:
            log.warning("ws.message_too_large", session_id=conn.session_id, size=len(raw))
            try:
                await ws.close(code=1008, reason="Message too large")
            except Exception:
                pass
            return

        if not rate_limiter.check():
            log.warning("ws.rate_limit_exceeded", session_id=conn.session_id)
            try:
                await ws.close(code=1008, reason="Rate limit exceeded")
            except Exception:
                pass
            return

        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue

        msg_type = msg.get("type", "")
        match msg_type:
            case "PING":
                pong = {"type": "PONG", "seq": None}
                try:
                    conn.outbound_queue.put_nowait(pong)
                except asyncio.QueueFull:
                    pass
            case "APPROVAL_DECISION" | "INTERRUPT_RESPONSE":
                request_id = msg.get("request_id", "")
                if request_id:
                    _resolve_waiter(conn, request_id, msg)
            case "DEV_JOB_BUDGET_DECISION":
                await handle_budget_decision(conn, msg)
            case "DEV_JOB_STOP":
                await handle_job_stop(conn, msg)
            case "CONSTRAINT_DECISION":
                request_id = msg.get("request_id", "")
                if request_id:
                    _resolve_constraint_decision(conn, request_id, msg)
            case "USER_CANCEL":
                # FRE-1997: the executor clears the flag when it has sent CANCELLED, so the end of
                # the turn reads this stamp to know that waiting messages stay as drafts.
                note_stop(conn.session_id)
                # FRE-2034: the app sends the id of the turn. The request of that turn may not
                # have arrived yet; the service ends it when it does. The id belongs to the user
                # of this connection, whom the connect verified for this session.
                note_stopped_message(conn.user.user_id, conn.session_id, msg.get("client_msg_id"))
                request_cancel(conn.session_id)
                cancelled = _resolve_all_waiters_user_cancel(conn)
                log.info(
                    "user_cancel_received",
                    session_id=conn.session_id,
                    pending_constraint_request_ids=cancelled,
                )
                # FRE-2034: a Stop with no turn to stop. The page may show a turn whose end it
                # never saw, so it hears the state of the server.
                if not cancelled and not session_has_live_turn(conn.session_id):
                    try:
                        conn.outbound_queue.put_nowait(_turn_state_frame(running=False))
                    except asyncio.QueueFull:
                        pass
            case _:
                log.debug("ws.unknown_message_type", msg_type=msg_type, session_id=conn.session_id)


# ── Cleanup task ───────────────────────────────────────────────────────────


async def run_event_cleanup() -> None:
    """Delete expired session_events rows. Called periodically from lifespan."""
    async with AsyncSessionLocal() as db:
        buf = SessionEventBuffer(db)
        await buf.cleanup_expired(ttl_hours=settings.ws_event_ttl_hours)
