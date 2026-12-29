"""The early read of a conversation on Splash (FRE-2033).

Glimmer on Splash reads new text at 300 to 400 tokens per second. A conversation of 60,000 tokens
that the server no longer holds takes 150 s or more to read before the first token. This module reads
the conversation in idle time, so that the next question finds it in the cache. The module docstring
of :mod:`personal_agent.orchestrator.prefix_warmup` states the rules that every read shares. Here:

* **Triggers.** After an answer (``after_answer``): once the writer of the short versions and the
  facts check of that turn ended, with an upper bound on the wait, because both can use the GPU.
  When the owner opens a conversation that has history (``open_history``): no guess is made about
  a cold cache, because a read of text that is cached costs about 0.3 s.
* **The same bytes as the next turn.** The request is the one that the next turn sends up to its new
  user message. It uses the functions of the turn: ``_history_for_orchestrator`` (which loads the
  stored exchanges and stores the marks of the removed results, so the turn finds the same form),
  ``history_with_turn_notes`` and ``stamp_replayed_turns`` (the two steps of ``step_init``),
  ``_build_start`` with the tools that the session revealed, ``_validate_and_fix_conversation_roles``
  and the one builder of the local wire request in the client. A short user message ends it, where
  the new question will stand. The next question never changes a byte before it. What can still make
  the two differ is listed in ``docs/reference/SLM_SERVER_CLIENT_SEMANTICS.md``.
* **A question wins.** Each turn calls :func:`note_turn_start`. A read that still waits or builds is
  cancelled at once. A read that was sent runs until the primary call of the turn cancels it
  (``PrefixWarmState.cancel_warmups``), because the read of the same conversation helps while the turn
  prepares. A read that finds a newer turn is not sent.
* **Few reads.** One read for each session at a time. A read at open is refused while another read of
  the session runs, and for ``prefix_warmup_window_minutes`` after the last one. A new answer cancels an
  older read of its session and always allows a new one.
* **A call in flight** (a job of the memory, for one) does not end the read: it waits, with a bound, and
  goes on when the deployment is quiet.
* **Only a Splash primary of a person.** A paid or llama.cpp primary and a probe user send nothing.
* **A fault never reaches a turn.** The task is its own. :func:`prefix_warmup._run` logs a failure or
  a cancel, with no text of the conversation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from personal_agent.config import settings
from personal_agent.config.model_loader import load_model_config, resolve_role_target
from personal_agent.config.selection import (
    get_current_selection,
    reset_current_selection,
    set_current_selection,
)
from personal_agent.config.seshat_effort import EffortLevel, hydrate_effort
from personal_agent.llm_client.prefix_warm_state import get_prefix_warm_state
from personal_agent.orchestrator.prefix_warmup import (
    _WARMUP_USER_MESSAGE,
    WarmupOutcome,
    WarmupTrigger,
    _build_start,
    _load_user,
    _local_primary_client,
    _send,
    _skip_reason,
    is_splash,
    schedule_prefix_warmup,
)
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

#: The longest wait for the writer of the short versions and the facts check of the answer. After
#: it the read goes on: the history that a late writer changes only changes at an eviction, and the
#: eviction is marked by this read first (see ``SessionRepository.add_short_version``).
_AFTER_ANSWER_WAIT_S = 300.0

#: The wait for the assistant row of the answer, and how often to look.
_ANSWER_ROW_WAIT_S = 60.0
_ANSWER_ROW_POLL_S = 0.5

#: The wait for a quiet deployment, and how often to look. A job of the memory ends in this time.
_QUIET_WAIT_S = 240.0
_QUIET_POLL_S = 10.0

#: The room that the new question and its block need before the compaction trigger of the turn.
_COMPACTION_MARGIN_TOKENS = 2000

#: The scheduling tier that the router reads from the body. The read yields to every real request.
_PRIORITY = "background"

#: The sessions that the gateway tracks for the newest turn. The oldest entry goes first.
_MAX_TRACKED_SESSIONS = 512


@dataclass
class _Entry:
    """The read of one session that runs now.

    Attributes:
        task: The task that runs it.
        sending: True once the request is on its way. A turn then leaves it to the primary call.
    """

    task: asyncio.Task[Any]
    sending: bool = False


_active: dict[str, _Entry] = {}
_latest_turn: dict[str, str] = {}


def _normal(session_id: str | UUID) -> str | None:
    """Return the canonical text of a session id, or ``None`` when it is not a UUID."""
    try:
        return str(UUID(str(session_id)))
    except ValueError:
        return None


def note_turn_start(session_id: str | UUID, trace_id: str) -> None:
    """Record that a turn of the session starts, and cancel the read that has not been sent.

    Call it at the start of every turn. It never raises and never waits.

    Args:
        session_id: The session of the turn.
        trace_id: The trace of the turn.
    """
    sid = _normal(session_id)
    if sid is None:
        return
    _latest_turn.pop(sid, None)
    _latest_turn[sid] = trace_id
    while len(_latest_turn) > _MAX_TRACKED_SESSIONS:
        _latest_turn.pop(next(iter(_latest_turn)))
    entry = _active.get(sid)
    if entry is not None and not entry.sending and not entry.task.done():
        entry.task.cancel()


def _register(sid: str, trigger: WarmupTrigger) -> _Entry | None:
    """Take the one place of the session for this task, or say that a read already runs.

    Args:
        sid: The canonical session id.
        trigger: The trigger of this read.

    Returns:
        The entry, or ``None`` when the read must not run: an open of the conversation finds a
        read that runs. A new answer cancels the older read and takes its place.
    """
    task = asyncio.current_task()
    assert task is not None  # noqa: S101 - the caller runs in a task
    old = _active.get(sid)
    if old is not None and old.task is not task and not old.task.done():
        if trigger != "after_answer":
            return None
        old.task.cancel()
    entry = _Entry(task=task)
    _active[sid] = entry
    return entry


def schedule_early_read_after_answer(
    session_id: str | UUID, user_id: UUID, trace_id: str, *, probe_turn: bool, answer_ok: bool
) -> None:
    """Start the read after an answer, when the primary of the turn is a local Splash model.

    Call it at the end of a turn, after the writer of the short versions and the facts check were
    scheduled. It never raises and never waits. A paid primary, a llama.cpp primary, a probe turn
    and a turn that ended with an error start no task, so they log nothing.

    Args:
        session_id: The session.
        user_id: The owner.
        trace_id: The trace of the turn that gave the answer.
        probe_turn: Whether the turn is a probe turn.
        answer_ok: Whether the turn ended with an answer.
    """
    try:
        if not settings.prefix_warmup_enabled or probe_turn or not answer_ok:
            return
        if not _primary_is_splash():
            return
        schedule_prefix_warmup(
            session_id=str(session_id),
            user_id=user_id,
            effort_level=None,
            trigger="after_answer",
            answer_trace_id=trace_id,
        )
    except Exception as exc:  # noqa: BLE001 - an aid never reaches the turn
        log.warning(
            "prefix_warmup_trigger_failed",
            session_id=str(session_id),
            trigger="after_answer",
            error_type=type(exc).__name__,
            trace_id=trace_id,
        )


def _primary_is_splash() -> bool:
    """Tell whether the primary of this context is a local deployment with the Splash dialect."""
    from personal_agent.llm_client.models import Dialect, Placement  # noqa: PLC0415

    config = load_model_config()
    key, definition = resolve_role_target("primary", model_key=get_current_selection("primary"))
    if definition is None or config.placement_of(key) is not Placement.LOCAL:
        return False
    provider = config.providers.get(definition.provider) if definition.provider else None
    return definition.resolve_dialect(provider) is Dialect.SPLASH_GLIMMER


async def warm_conversation(
    *,
    session_id: str,
    user_id: UUID,
    effort_level: EffortLevel | None,
    trigger: WarmupTrigger,
    trace_id: str,
    answer_trace_id: str | None,
) -> WarmupOutcome:
    """Read a conversation for its next turn, when the primary is local and served by Splash.

    Args:
        session_id: The session.
        user_id: The session's owner.
        effort_level: The level of the session, or ``None`` to read the stored level.
        trigger: ``after_answer`` or ``open_history``.
        trace_id: The read's own trace id.
        answer_trace_id: The trace of the answer, for ``after_answer``.

    Returns:
        ``SENT`` or one ``SKIPPED_*`` member.

    Raises:
        Exception: Any failure of the request. :func:`prefix_warmup._run` logs it.
        asyncio.CancelledError: A turn or a newer answer cancelled the read.
    """
    sid = _normal(session_id)
    if sid is None:
        return WarmupOutcome.SKIPPED_NO_HISTORY
    entry = _register(sid, trigger)
    if entry is None:
        return WarmupOutcome.SKIPPED_RATE_LIMITED
    try:
        return await _warm(
            session_uuid=UUID(sid),
            user_id=user_id,
            effort_level=effort_level,
            trigger=trigger,
            trace_id=trace_id,
            answer_trace_id=answer_trace_id,
            entry=entry,
        )
    finally:
        if _active.get(sid) is entry:
            del _active[sid]


async def _warm(
    *,
    session_uuid: UUID,
    user_id: UUID,
    effort_level: EffortLevel | None,
    trigger: WarmupTrigger,
    trace_id: str,
    answer_trace_id: str | None,
    entry: _Entry,
) -> WarmupOutcome:
    """Run the steps of one read. See :func:`warm_conversation`."""
    from personal_agent.service import app as service_app  # noqa: PLC0415
    from personal_agent.service.auth import is_probe_email  # noqa: PLC0415

    sid = str(session_uuid)
    # What the read stands for. A newer turn makes it old. An answer names its turn. An open
    # takes the newest turn that it sees now.
    expected_turn = answer_trace_id if answer_trace_id else _latest_turn.get(sid)

    stored = await _read_session(session_uuid, user_id)
    if stored is None or not stored[0]:
        return WarmupOutcome.SKIPPED_NO_HISTORY
    level = effort_level or stored[1]
    selection, _provenance = await service_app._resolve_session_selection(
        sid, None, user_id, trace_id=trace_id
    )
    client = _local_primary_client(selection, level)
    if isinstance(client, WarmupOutcome):
        return client
    if not is_splash(client):
        # llama.cpp keeps a slot for the session, and a read would cut its history.
        return (
            WarmupOutcome.SKIPPED_SESSION_HAS_HISTORY
            if trigger == "open_history"
            else WarmupOutcome.SKIPPED_NOT_SPLASH
        )

    window_s = settings.prefix_warmup_window_minutes * 60.0
    rows = stored[0]
    if trigger == "after_answer":
        assert answer_trace_id is not None  # noqa: S101 - the scheduler always passes it
        # A new answer always allows a new read: it clears the mark of the last one.
        get_prefix_warm_state().forget_warmed(client.model_key, client.mode_name, sid)
        await _wait_for_background_jobs(session_uuid, answer_trace_id)
        waited = await _wait_for_answer_row(session_uuid, user_id, answer_trace_id)
        if waited is None:
            return WarmupOutcome.SKIPPED_NO_HISTORY
        rows = waited
    last = rows[-1]
    if last.get("role") != "assistant" or (
        answer_trace_id is not None and last.get("trace_id") != answer_trace_id
    ):
        # A question that is stored and not answered would be merged with the next message by the
        # role fixer, so the bytes could not match.
        return WarmupOutcome.SKIPPED_HISTORY_OPEN

    email, display_name = await _load_user(user_id)
    if email and is_probe_email(email):
        return WarmupOutcome.SKIPPED_PROBE
    if (reason := await _wait_until_quiet(client, sid, window_s)) is not None:
        return reason

    built = await _build_request(
        session_uuid=session_uuid,
        user_id=user_id,
        rows=rows,
        email=email,
        display_name=display_name,
        selection=selection,
        client_window=(client.model_def.context_length, client.model_def.max_tokens or 0)
        if client.model_def is not None
        else (0, 0),
        trace_id=trace_id,
    )
    if isinstance(built, WarmupOutcome):
        return built

    # From here to the send, no await: nothing can start between the checks and the send.
    latest = _latest_turn.get(sid)
    if latest is not None and expected_turn is not None and latest != expected_turn:
        return WarmupOutcome.SKIPPED_SUPERSEDED
    if (reason := _skip_reason(client, sid, window_s)) is not None:
        return reason
    entry.sending = True
    await _send(
        client=client,
        session_id=sid,
        effort_level=level,
        trigger=trigger,
        trace_id=trace_id,
        tools=built.tools,
        system_prompt=built.system_prompt,
        messages=built.messages,
        priority=_PRIORITY,
    )
    return WarmupOutcome.SENT


async def _read_session(
    session_uuid: UUID, user_id: UUID
) -> tuple[list[dict[str, Any]], EffortLevel] | None:
    """Read the stored rows and the effort level of a session.

    Args:
        session_uuid: The session.
        user_id: The owner. The read is scoped to it.

    Returns:
        ``(rows, effort level)``, or ``None`` when the owner has no such session.
    """
    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415
    from personal_agent.service.repositories.session_repository import (  # noqa: PLC0415
        SessionRepository,
    )

    async with AsyncSessionLocal() as db:
        session = await SessionRepository(db).get(session_uuid, user_id=user_id)
    if session is None:
        return None
    level, _provenance = hydrate_effort(getattr(session, "seshat_effort", None))
    return list(session.messages or []), level


async def _wait_for_answer_row(
    session_uuid: UUID, user_id: UUID, answer_trace_id: str
) -> list[dict[str, Any]] | None:
    """Return the stored rows once the assistant row of the answer exists.

    With the event bus the row is written by a consumer, a moment after the turn ends.

    Args:
        session_uuid: The session.
        user_id: The owner.
        answer_trace_id: The trace of the answer.

    Returns:
        The rows, or ``None`` when the row did not come in time.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ANSWER_ROW_WAIT_S
    while True:
        stored = await _read_session(session_uuid, user_id)
        if stored is None:
            return None
        rows = stored[0]
        if any(r.get("role") == "assistant" and r.get("trace_id") == answer_trace_id for r in rows):
            return rows
        if loop.time() >= deadline:
            return None
        await asyncio.sleep(_ANSWER_ROW_POLL_S)


async def _wait_for_background_jobs(session_uuid: UUID, answer_trace_id: str) -> None:
    """Wait for the writer of the short versions and the facts check of the answer, with a bound.

    Neither is cancelled by this wait. A turn that starts cancels the task that waits (the caller),
    not the jobs. A check that is off or never queued is not waited for.

    Args:
        session_uuid: The session.
        answer_trace_id: The trace of the answer.
    """
    from personal_agent.fact_check.runner import pending_check  # noqa: PLC0415
    from personal_agent.service.tool_result_versions import running_version_writer  # noqa: PLC0415

    awaited: list[asyncio.Future[Any]] = []
    writer = running_version_writer(answer_trace_id)
    if writer is not None:
        awaited.append(writer)
    check = pending_check(session_uuid, answer_trace_id)
    check_wait: asyncio.Task[bool] | None = None
    if check is not None:
        check_wait = asyncio.ensure_future(check.wait())
        awaited.append(check_wait)
    if not awaited:
        return
    try:
        await asyncio.wait(awaited, timeout=_AFTER_ANSWER_WAIT_S)
    finally:
        if check_wait is not None:
            check_wait.cancel()


async def _wait_until_quiet(client: Any, sid: str, window_s: float) -> WarmupOutcome | None:
    """Wait while a call runs on the deployment, with a bound. Other skips end the read at once.

    A job of the memory holds the deployment for seconds. The rule that a call in flight skips the
    read stays, but it ends the read only when the call outlasts the bound.

    Args:
        client: The primary client.
        sid: The session id.
        window_s: The rate-limit window in seconds.

    Returns:
        ``None`` when the deployment is quiet, else the skip outcome.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _QUIET_WAIT_S
    while True:
        reason = _skip_reason(client, sid, window_s)
        if reason is not WarmupOutcome.SKIPPED_CALL_IN_FLIGHT or loop.time() >= deadline:
            return reason
        await asyncio.sleep(_QUIET_POLL_S)


@dataclass(frozen=True)
class _Built:
    """What the read sends.

    Attributes:
        messages: The history as the turn sends it, then the short user message.
        tools: The tool definitions.
        system_prompt: The static system prompt.
    """

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    system_prompt: str


async def _build_request(
    *,
    session_uuid: UUID,
    user_id: UUID,
    rows: list[dict[str, Any]],
    email: str | None,
    display_name: str | None,
    selection: str | None,
    client_window: tuple[int, int],
    trace_id: str,
) -> _Built | WarmupOutcome:
    """Build the request as the next turn builds its own, up to the new user message.

    The load of the history stores the marks of the results that the limit removes. It runs with an
    empty question, so the limit is the one of a turn that searches the removed results: the
    question only changes the size that the load reserves, never which results it removes.

    Args:
        session_uuid: The session.
        user_id: The owner.
        rows: The stored rows. The last is the answer.
        email: The owner's email.
        display_name: The owner's display name.
        selection: The primary that the session selected, or ``None`` for the role's default.
        client_window: ``(context length, output cap)`` of the deployment.
        trace_id: The read's trace id.

    Returns:
        The request, or ``SKIPPED_COMPACTION_EXPECTED`` when the first call of a turn would
        compact or evict in the turn, which no early read can predict byte for byte.
    """
    from personal_agent.orchestrator.executor import (  # noqa: PLC0415
        _validate_and_fix_conversation_roles,
    )
    from personal_agent.orchestrator.time_anchor import stamp_replayed_turns  # noqa: PLC0415
    from personal_agent.orchestrator.turn_notes import history_with_turn_notes  # noqa: PLC0415
    from personal_agent.orchestrator.within_session_compression import (  # noqa: PLC0415
        needs_hard_compression,
    )
    from personal_agent.service import app as service_app  # noqa: PLC0415

    # `history_limit_tokens` reads the primary from the selection of the context, as a turn does.
    token = set_current_selection({"primary": selection}) if selection is not None else None
    try:
        window, dropped = service_app._apply_history_window(
            rows, settings.conversation_max_history_messages
        )
        history, _dropped, _search_block = await service_app._history_for_orchestrator(
            session_uuid, rows, window, dropped, trace_id=trace_id, question=""
        )
        tools, system_prompt, _stanza = await _build_start(
            session_id=str(session_uuid),
            user_id=user_id,
            email=email,
            display_name=display_name,
            trace_id=trace_id,
            with_revealed_tools=True,
        )
    finally:
        if token is not None:
            reset_current_selection(token)

    # `step_init` loads the history so, and appends the new user message; `step_llm_call` fixes the
    # roles of the whole list.
    messages = _validate_and_fix_conversation_roles(
        [
            *stamp_replayed_turns(history_with_turn_notes(history)),
            {"role": "user", "content": _WARMUP_USER_MESSAGE},
        ]
    )
    context_length, output_cap = client_window
    if needs_hard_compression(
        messages,
        context_length,
        reserve_tokens=output_cap,
        overhead_tokens=_COMPACTION_MARGIN_TOKENS,
    ):
        return WarmupOutcome.SKIPPED_COMPACTION_EXPECTED
    return _Built(messages=messages, tools=tools, system_prompt=system_prompt)
