"""A silent warm-up of the local primary's prompt start (FRE-1815, option c).

Measured on 2026-12-05 (Qwen4-35B-A3B, llama.cpp b13000): a Fast turn that finds a cold cache takes
about 18 s, and 78% of it is the prompt read. The same turn with a warm cache takes about 2.8 s.
The cache is cold for the first turn at an effort level, because the effort sits early in the Qwen4
chat template, so each level has its own prompt start. It is also cold after a deploy that changes
the prompt. (A slot does not expire with time, so the cache of a session that has turns is not cold
because it was idle. It can be lost when another request takes the slot.)

This module reads the prompt start before the owner asks. When a session opens (the PWA attaches)
or its effort level changes, it sends one prefill-only request (``max_tokens`` 1) with the tools and
the static system prompt of that level. The request is built by the same builders as a real turn:
:mod:`personal_agent.orchestrator.prompt_prefix` for the prompt and the tools, and
``LiteLLMClient._build_local_request`` for the wire request. So the prefix matches byte for byte.

Safety rules. The warm-up is fire-and-forget, and it never delays or harms a real turn:

* it is off when ``prefix_warmup_enabled`` is false;
* it warms only a local primary;
* it is skipped when a call is in flight on the deployment;
* an attach of a session that already has turns sends nothing. That session holds its own slot,
  with the stable start and its history, and a warm-up would match that slot and cut the history
  from it. A level change is still warmed: the new level changes the start early, so it does not
  match the slot of the session;
* it is skipped when a turn or a warm-up used the same prompt start (deployment and mode) in the
  window. The server then holds that prompt start in a slot, and a new request with the same start
  would land in that slot and cut its tail (llama.cpp reuses the slot with the longest common
  prefix, and a hybrid model cannot keep the cache after the cut);
* it is skipped when as many other sessions used the deployment in the window as it has slots,
  because each of them probably holds one;
* one session gets one warm-up per mode and window;
* it takes no concurrency slot, and a real user-facing call cancels it (``PrefixWarmState``);
* it logs its own events (``prefix_warmup_*``), and it emits no ``model_call_completed``, so no cost
  or turn statistic counts it.

Gateway start (FRE-1955). The attach rule above never fired in production: an attach nearly always
finds a session with turns, so every one of 886 attaches was skipped. The case that it left open is
a new gateway version whose prompt start differs from the old one (a changed system prompt or tool
text): the first owner question then pays the full read of about 15 s. Shortly after start, in the
background, :func:`schedule_startup_warmup` builds the start of the owner's Standard level with the
same builders as a turn, hashes the built wire request (``wire_start_hash``), and compares it with
the hash that the last version confirmed (``llm_client.prefix_start_record``). Equal: nothing is
sent. Different: one prefill-only request. No record: the hash is recorded and nothing is sent,
because the start is then probably the one that the live slots hold.

Why this cannot cut the slot of a live chat. The attach rule skips a session with history because the
warm-up request would match that session's slot: same start, then the warm-up's short tail replaces
the history. At gateway start the warm-up is sent only when the new start N differs from the last
confirmed start O. Say N and O first differ at token d. The model is a hybrid, so the server can
restore a saved state only at a checkpoint, and it makes checkpoints at user messages and near the
end of the prompt. All of them sit after the end of O, which is after d. So no state of an O slot is
usable for a request that begins with N. And every request of this version begins with N, so the
warm-up can overwrite only state that no later request can use. When N equals O, the warm-up would
match the live slots, and it is not sent. A record that holds anything other than the owner's own
start would break this, so the record is confirm-only (see ``prefix_start_record``).

Only the Standard level is warmed at start. In the 30 days to 2026-12-23 the owner started 574
Standard, 21 Deep and 6 Fast sessions; the last Deep one was on 2026-12-13 and the last Fast one on
2026-12-05. Each more level costs one read of about 15 s on the Mac and one of about 23 saved states
of its store for each deploy that changes the start. The level list is a constant: a setting would
need an inventory row, a class and a menu entry for a case that did not occur in 10 days.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from personal_agent.config import settings
from personal_agent.config.seshat_effort import EffortLevel, effort_spec, mode_for_spec
from personal_agent.llm_client.prefix_warm_state import get_prefix_warm_state
from personal_agent.owner_context import bind_owner_turn, is_owner_email, reset_owner_turn
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from personal_agent.llm_client.litellm_client import LiteLLMClient

log = get_logger(__name__)

WarmupTrigger = Literal["attach", "effort_change", "startup"]


class WarmupOutcome(StrEnum):
    """What one warm-up attempt did. A ``skipped_*`` member means no request left the process."""

    SENT = "sent"
    SKIPPED_DISABLED = "skipped_disabled"
    SKIPPED_SESSION_HAS_HISTORY = "skipped_session_has_history"
    SKIPPED_NOT_LOCAL = "skipped_not_local"
    SKIPPED_TOOL_STRATEGY = "skipped_tool_strategy"
    SKIPPED_RATE_LIMITED = "skipped_rate_limited"
    SKIPPED_CALL_IN_FLIGHT = "skipped_call_in_flight"
    SKIPPED_PREFIX_WARM = "skipped_prefix_warm"
    SKIPPED_SLOTS_HELD = "skipped_slots_held"
    SKIPPED_START_UNCHANGED = "skipped_start_unchanged"
    SKIPPED_START_RECORDED = "skipped_start_recorded"
    SKIPPED_NO_OWNER = "skipped_no_owner"
    SKIPPED_IDENTITY_UNAVAILABLE = "skipped_identity_unavailable"

    @property
    def skip_reason(self) -> str | None:
        """Return the reason of a skip, or ``None`` for a sent request."""
        return None if self is WarmupOutcome.SENT else self.value.removeprefix("skipped_")


#: The user message of a warm-up. It is short, so that the end of the warm-up prompt sits at the
#: end of the stable start. The server then keeps its checkpoint there.
_WARMUP_USER_MESSAGE = "ready"

#: The session name that the warm-up at gateway start uses for its own marks (FRE-1955).
_STARTUP_SESSION = "gateway_start"

#: The levels that the warm-up at gateway start reads. See the module docstring for the reason.
_STARTUP_LEVELS: tuple[EffortLevel, ...] = ("standard",)

#: The gateway answers its first requests before the warm-up begins. The wait also lets a first
#: question of the owner come first: its call cancels the warm-up, or the checks skip it.
_STARTUP_DELAY_S = 20.0

#: The one later try, after a failure (the Mac is off) or a transient skip. No loop.
_STARTUP_RETRY_DELAY_S = 300.0

#: The outcomes after which the one later try is worth it: the identity was not ready, or a call
#: was in flight.
_RETRY_OUTCOMES = frozenset(
    {WarmupOutcome.SKIPPED_IDENTITY_UNAVAILABLE, WarmupOutcome.SKIPPED_CALL_IN_FLIGHT}
)

#: References to the running tasks. Without them the event loop may drop a task.
_tasks: set[asyncio.Task[None]] = set()


def schedule_prefix_warmup(
    *,
    session_id: str,
    user_id: UUID,
    effort_level: EffortLevel,
    trigger: WarmupTrigger,
    has_history: bool = False,
) -> None:
    """Start a warm-up in the background and return at once.

    Never raises, and never waits. A caller on the request path may call it as its last step.

    Args:
        session_id: The session that opened or changed its level.
        user_id: The session's owner.
        effort_level: The level that applies from the next turn.
        trigger: Why: ``attach`` or ``effort_change``.
        has_history: True when the session already has turns. An attach then sends nothing.
    """
    if not settings.prefix_warmup_enabled:
        return
    try:
        task = asyncio.create_task(
            _run(
                session_id=session_id,
                user_id=user_id,
                effort_level=effort_level,
                trigger=trigger,
                has_history=has_history,
            )
        )
    except RuntimeError:  # no running loop
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _run(
    *,
    session_id: str,
    user_id: UUID,
    effort_level: EffortLevel,
    trigger: WarmupTrigger,
    has_history: bool,
) -> None:
    """Run one warm-up and log its outcome. Every failure is caught and logged."""
    trace_id = uuid4().hex
    try:
        outcome = await warm_primary_prefix(
            session_id=session_id,
            user_id=user_id,
            effort_level=effort_level,
            trigger=trigger,
            trace_id=trace_id,
            has_history=has_history,
        )
    except asyncio.CancelledError:
        log.info(
            "prefix_warmup_cancelled",
            session_id=session_id,
            seshat_effort=effort_level,
            trigger=trigger,
            trace_id=trace_id,
        )
        raise
    except Exception as exc:
        log.warning(
            "prefix_warmup_failed",
            session_id=session_id,
            seshat_effort=effort_level,
            trigger=trigger,
            error_type=type(exc).__name__,
            error=str(exc)[:200],
            trace_id=trace_id,
        )
        return
    if (reason := outcome.skip_reason) is not None:
        log.info(
            "prefix_warmup_skipped",
            reason=reason,
            session_id=session_id,
            seshat_effort=effort_level,
            trigger=trigger,
            trace_id=trace_id,
        )


async def warm_primary_prefix(
    *,
    session_id: str,
    user_id: UUID,
    effort_level: EffortLevel,
    trigger: WarmupTrigger,
    trace_id: str,
    has_history: bool = False,
) -> WarmupOutcome:
    """Send one prefill-only request for a session's primary and effort level, when it is safe.

    Args:
        session_id: The session.
        user_id: The session's owner.
        effort_level: The level whose prompt start to read.
        trigger: Why: ``attach`` or ``effort_change``.
        trace_id: The warm-up's own trace id.
        has_history: True when the session already has turns. An attach is then skipped: the
            session holds its own slot (the stable start plus its history), and a warm-up would
            match that slot and cut the history from it. A level change is still warmed, because
            the new level changes the start early, so it does not match that slot.

    Returns:
        The outcome: ``SENT`` or one ``SKIPPED_*`` member.

    Raises:
        Exception: Any failure of the request. :func:`_run` logs it.
    """
    if not settings.prefix_warmup_enabled:
        return WarmupOutcome.SKIPPED_DISABLED
    if has_history and trigger == "attach":
        return WarmupOutcome.SKIPPED_SESSION_HAS_HISTORY

    from personal_agent.service import app as service_app  # noqa: PLC0415

    # The same resolution as a turn: the session's stored selection, then the level's mode.
    selection, _provenance = await service_app._resolve_session_selection(
        session_id, None, user_id, trace_id=trace_id
    )
    client = _local_primary_client(selection, effort_level)
    if isinstance(client, WarmupOutcome):
        return client

    window_s = settings.prefix_warmup_window_minutes * 60.0
    if (reason := _skip_reason(client, session_id, window_s)) is not None:
        return reason

    email, display_name = await _load_user(user_id)
    tools, system_prompt, _stanza = await _build_start(
        session_id=session_id,
        user_id=user_id,
        email=email,
        display_name=display_name,
        trace_id=trace_id,
    )

    # Re-check all four: the awaits above let a call or another warm-up start. No await sits
    # between this check and ``start_warmup``, so two attaches cannot both pass it.
    if (reason := _skip_reason(client, session_id, window_s)) is not None:
        return reason
    await _send(
        client=client,
        session_id=session_id,
        effort_level=effort_level,
        trigger=trigger,
        trace_id=trace_id,
        tools=tools,
        system_prompt=system_prompt,
    )
    return WarmupOutcome.SENT


def _local_primary_client(
    selection: str | None, effort_level: EffortLevel
) -> LiteLLMClient | WarmupOutcome:
    """Return the level's local primary client, or the reason that it cannot be warmed.

    Args:
        selection: The primary deployment that the session selected, or ``None`` for the
            role's binding default.
        effort_level: The level whose mode the client requests.

    Returns:
        The client, or ``SKIPPED_NOT_LOCAL`` / ``SKIPPED_TOOL_STRATEGY``.
    """
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
    from personal_agent.llm_client.factory import get_llm_client  # noqa: PLC0415
    from personal_agent.llm_client.litellm_client import LiteLLMClient  # noqa: PLC0415
    from personal_agent.llm_client.models import Placement, ToolCallingStrategy  # noqa: PLC0415

    deployment_key, _ = resolve_role_target("primary", model_key=selection)
    mode = mode_for_spec(effort_spec(effort_level), deployment_key)
    client = get_llm_client(role_name="primary", selection_key=selection, mode=mode)
    if (
        not isinstance(client, LiteLLMClient)
        or client.placement is not Placement.LOCAL
        or client.model_def is None
    ):
        return WarmupOutcome.SKIPPED_NOT_LOCAL
    if client.model_def.effective_tool_strategy is not ToolCallingStrategy.NATIVE:
        return WarmupOutcome.SKIPPED_TOOL_STRATEGY
    return client


def _skip_reason(client: LiteLLMClient, session_id: str, window_s: float) -> WarmupOutcome | None:
    """Run the four safety checks. Synchronous, so nothing can run between it and a start.

    Args:
        client: The local primary client of the level.
        session_id: The session that is warmed (a fixed name for the warm-up at gateway start).
        window_s: The window in seconds.

    Returns:
        The skip outcome, or ``None`` when the warm-up may go ahead.
    """
    from personal_agent.llm_client.concurrency import (  # noqa: PLC0415
        get_inference_concurrency_controller,
    )

    state = get_prefix_warm_state()
    key = client.model_key
    mode_name = client.mode_name
    assert client.model_def is not None  # a local client always has its definition
    if state.warmed_recently(key, mode_name, session_id, window_s):
        return WarmupOutcome.SKIPPED_RATE_LIMITED
    active = get_inference_concurrency_controller().get_status()["models"].get(key, {})
    if active.get("active", 0):
        return WarmupOutcome.SKIPPED_CALL_IN_FLIGHT
    if state.prefix_recently_used(key, mode_name, window_s):
        return WarmupOutcome.SKIPPED_PREFIX_WARM
    if state.slots_held(key, window_s, excluding=session_id) >= client.model_def.max_concurrency:
        return WarmupOutcome.SKIPPED_SLOTS_HELD
    return None


async def _build_start(
    *,
    session_id: str,
    user_id: UUID,
    email: str | None,
    display_name: str | None,
    trace_id: str,
) -> tuple[list[dict[str, Any]], str, str]:
    """Build the tools and the static system prompt of a turn, as a turn builds them.

    The operator stanza comes from the same function as a turn's. The owner mark is bound for the
    tool list (FRE-1747): a turn of the owner lists the owner-only tools, so the warm-up lists them
    too. Else the cached prefix would differ from the prefix of the turn that it warms.

    Args:
        session_id: The session, or a fixed name at gateway start.
        user_id: The user whose identity the stanza names.
        email: The user's email.
        display_name: The user's display name.
        trace_id: The warm-up's trace id.

    Returns:
        ``(tools, system_prompt, operator_stanza)``. The stanza is empty when none was resolved.
    """
    from personal_agent.brainstem import get_current_mode  # noqa: PLC0415
    from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.channels import Channel  # noqa: PLC0415
    from personal_agent.orchestrator.executor import _populate_operator_identity  # noqa: PLC0415
    from personal_agent.orchestrator.prompt_prefix import (  # noqa: PLC0415
        assemble_base_system_prompt,
        prepend_tool_prompts,
        primary_tool_definitions,
        prompt_tool_names,
    )
    from personal_agent.orchestrator.types import ExecutionContext  # noqa: PLC0415
    from personal_agent.service import app as service_app  # noqa: PLC0415
    from personal_agent.tools import get_default_registry  # noqa: PLC0415

    ctx = ExecutionContext(
        session_id=session_id,
        trace_id=trace_id,
        user_message="",
        mode=get_current_mode(),
        channel=Channel.CHAT,
        user_id=user_id,
        user_email=email,
        user_display_name=display_name,
    )
    await _populate_operator_identity(ctx, service_app.memory_service)
    registry = get_default_registry()
    owner_token = bind_owner_turn(is_owner_email(email))
    try:
        tools = primary_tool_definitions(registry, ctx.mode, ())
        tool_names = prompt_tool_names(registry, ctx.mode)
        # FRE-2007: the tool list of the prompt reads the registry, which lists by identity, so
        # it is built under the same mark as the tool array. The first call of the owner must
        # match this start, byte for byte.
        system_prompt, _ = prepend_tool_prompts(
            assemble_base_system_prompt(ctx.operator_stanza, tool_names),
            tool_strategy=ToolCallingStrategy.NATIVE,
            prompt_injected_tool_text=None,
            tool_names=tool_names,
        )
    finally:
        reset_owner_turn(owner_token)
    return tools, system_prompt, ctx.operator_stanza


async def _send(
    *,
    client: LiteLLMClient,
    session_id: str,
    effort_level: EffortLevel,
    trigger: WarmupTrigger,
    trace_id: str,
    tools: list[dict[str, Any]],
    system_prompt: str,
    start_hash: str | None = None,
) -> None:
    """Register the warm-up, send the prefill-only request and log it.

    Args:
        client: The local primary client of the level.
        session_id: The session, or a fixed name at gateway start.
        effort_level: The level whose start is read.
        trigger: Why the warm-up runs.
        trace_id: The warm-up's trace id.
        tools: The tool definitions.
        system_prompt: The static system prompt.
        start_hash: The ``wire_start_hash`` of the request, logged on the events (gateway start).

    Raises:
        Exception: Any failure of the request. The prefix is then marked as not warm.
        asyncio.CancelledError: A real call cancelled the warm-up.
    """
    state = get_prefix_warm_state()
    key = client.model_key
    mode_name = client.mode_name
    hash_field: dict[str, str] = {} if start_hash is None else {"wire_start_hash": start_hash}
    task = asyncio.current_task()
    if task is not None:
        state.start_warmup(key, mode_name, session_id, task)
    log.info(
        "prefix_warmup_started",
        session_id=session_id,
        seshat_effort=effort_level,
        mode=mode_name,
        deployment=key,
        trigger=trigger,
        tool_count=len(tools),
        trace_id=trace_id,
        **hash_field,
    )
    try:
        result = await client.prefill_only(
            messages=[{"role": "user", "content": _WARMUP_USER_MESSAGE}],
            system_prompt=system_prompt,
            tools=tools,
            trace_id=trace_id,
            timeout_s=float(settings.prefix_warmup_timeout_seconds),
        )
    except asyncio.CancelledError:
        # A real call cancelled this task. ``cancel_warmups`` already dropped the mark, and the
        # real call has set its own mark since: do not erase it.
        raise
    except BaseException:
        state.forget_prefix(key, mode_name)
        if trigger == "startup":
            # Nothing was read, and the one later try must not meet its own rate-limit mark.
            state.forget_warmed(key, mode_name, session_id)
        raise
    log.info(
        "prefix_warmup_completed",
        session_id=session_id,
        seshat_effort=effort_level,
        mode=mode_name,
        deployment=key,
        trigger=trigger,
        input_tokens=result.prompt_tokens,
        cache_read_tokens=result.cached_tokens,
        trace_id=trace_id,
        **hash_field,
    )


async def _load_user(user_id: UUID) -> tuple[str | None, str | None]:
    """Read the user's email and display name, as the request path resolves them.

    Args:
        user_id: The user.

    Returns:
        ``(email, display_name)``, or ``(None, None)`` when the row is missing.
    """
    from sqlalchemy import select  # noqa: PLC0415

    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415
    from personal_agent.service.models import UserModel  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(UserModel.email, UserModel.display_name).where(UserModel.user_id == user_id)
            )
        ).first()
    return (row[0], row[1]) if row is not None else (None, None)


# --------------------------------------------------------------------------------------------
# Warm-up at gateway start (FRE-1955)
# --------------------------------------------------------------------------------------------

_startup_task: asyncio.Task[None] | None = None


def schedule_startup_warmup() -> asyncio.Task[None] | None:
    """Start the warm-up at gateway start in the background and return at once.

    Call it as the last step of the gateway's start, so that it never slows the start. It does
    nothing in a test, in the eval stack, or with ``prefix_warmup_enabled`` off. It never raises.

    Returns:
        The task, or ``None`` when a gate stopped it. A caller that shuts down cancels the task.
    """
    global _startup_task
    from personal_agent.config.env_loader import Environment  # noqa: PLC0415

    if not settings.prefix_warmup_enabled:
        return None
    if settings.environment == Environment.TEST:
        return None
    if settings.deployment_profile == "eval":
        # The eval gateway shares the model server with production: it must never read a prompt.
        log.info(
            "prefix_warmup_skipped",
            reason="eval_stack",
            trigger="startup",
        )
        return None
    try:
        _startup_task = asyncio.create_task(_run_startup())
    except RuntimeError:  # no running loop
        return None
    return _startup_task


async def cancel_startup_warmup() -> None:
    """Cancel the warm-up at gateway start, if it still runs. For the gateway's shutdown."""
    global _startup_task
    task, _startup_task = _startup_task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _run_startup() -> None:
    """Warm each start-up level once, and try once more after a failure. No loop.

    A real call that cancels the warm-up ends this task, and no later try follows: the call has
    used the start itself. Every failure is caught and logged.
    """
    await asyncio.sleep(_STARTUP_DELAY_S)
    retry = await _startup_pass(first_try=True)
    if retry:
        await asyncio.sleep(_STARTUP_RETRY_DELAY_S)
        await _startup_pass(first_try=False)


async def _startup_pass(*, first_try: bool) -> bool:
    """Run the start-up warm-up for each level once.

    Args:
        first_try: True for the first pass. Its failure is the one warning line of this start.
            The failure of the later try goes to the debug log.

    Returns:
        True when the one later try is worth it.
    """
    retry = False
    for level in _STARTUP_LEVELS:
        trace_id = uuid4().hex
        details: dict[str, str] = {}
        try:
            outcome = await warm_at_gateway_start(
                effort_level=level, trace_id=trace_id, details=details
            )
        except asyncio.CancelledError:
            log.info(
                "prefix_warmup_cancelled",
                session_id=_STARTUP_SESSION,
                seshat_effort=level,
                trigger="startup",
                trace_id=trace_id,
                **details,
            )
            raise
        except Exception as exc:
            # The Mac being off lands here. One warning line per gateway start, then the one
            # later try. The failure of that try is logged at debug level.
            emit = log.warning if first_try else log.debug
            emit(
                "prefix_warmup_failed",
                session_id=_STARTUP_SESSION,
                seshat_effort=level,
                trigger="startup",
                error_type=type(exc).__name__,
                error=str(exc)[:200],
                trace_id=trace_id,
                **({"retry_in_s": _STARTUP_RETRY_DELAY_S} if first_try else {}),
                **details,
            )
            retry = True
            continue
        if (reason := outcome.skip_reason) is not None:
            log.info(
                "prefix_warmup_skipped",
                reason=reason,
                session_id=_STARTUP_SESSION,
                seshat_effort=level,
                trigger="startup",
                trace_id=trace_id,
                **details,
            )
        retry = retry or outcome in _RETRY_OUTCOMES
    return retry


async def warm_at_gateway_start(
    *, effort_level: EffortLevel, trace_id: str, details: dict[str, str] | None = None
) -> WarmupOutcome:
    """Read the owner's prompt start of one level once, when it changed since the last version.

    The start is built as a turn of the owner builds it (:func:`_build_start`) and hashed from
    the built wire request. It is compared with the record of the last confirmed start. See the
    module docstring for why this cannot cut the slot of a live chat.

    Args:
        effort_level: The level whose start to read.
        trace_id: The warm-up's own trace id.
        details: A dict that the function fills for the caller's log line, once it knows them:
            ``wire_start_hash`` (the start that it computed) and ``recorded_start_hash`` (the
            hash that the record held, when it held one).

    Returns:
        The outcome: ``SENT``, or one ``SKIPPED_*`` member. ``SKIPPED_START_RECORDED`` means that
        there was no record: the hash is now recorded and nothing was sent.

    Raises:
        Exception: Any failure of the request. :func:`_startup_pass` logs it.
    """
    if not settings.prefix_warmup_enabled:
        return WarmupOutcome.SKIPPED_DISABLED
    from personal_agent.llm_client.prefix_start_record import (  # noqa: PLC0415
        get_prefix_start_record,
    )
    from personal_agent.service import app as service_app  # noqa: PLC0415

    owner = await _load_owner()
    if owner is None:
        return WarmupOutcome.SKIPPED_NO_OWNER
    user_id, email, display_name = owner
    # No session at start: the role's binding default, as a new session gets it.
    client = _local_primary_client(None, effort_level)
    if isinstance(client, WarmupOutcome):
        return client
    # A stanza that is empty because the memory service is down is not the form that a turn of
    # the owner sends. Read nothing then. (An empty stanza from a connected service is that form.)
    memory = service_app.memory_service
    if memory is None or not memory.connected:
        return WarmupOutcome.SKIPPED_IDENTITY_UNAVAILABLE
    tools, system_prompt, _stanza = await _build_start(
        session_id=_STARTUP_SESSION,
        user_id=user_id,
        email=email,
        display_name=display_name,
        trace_id=trace_id,
    )
    key = client.model_key
    mode_name = client.mode_name
    start_hash = client.wire_start_hash(
        messages=[{"role": "user", "content": _WARMUP_USER_MESSAGE}],
        system_prompt=system_prompt,
        tools=tools,
        trace_id=trace_id,
    )
    # From here, an owner's call that sends this very start confirms it in the record.
    get_prefix_warm_state().expect_start(key, mode_name, start_hash)
    record = get_prefix_start_record()
    stored = await asyncio.to_thread(record.get, key, mode_name)
    if details is not None:
        details["wire_start_hash"] = start_hash
        if stored is not None:
            details["recorded_start_hash"] = stored
    if stored is None:
        # The first start with this record (or a lost file). The live slots probably hold this
        # very start, and a warm-up would then cut their history. Record it and send nothing.
        await asyncio.to_thread(record.put, key, mode_name, start_hash)
        return WarmupOutcome.SKIPPED_START_RECORDED
    if stored == start_hash:
        return WarmupOutcome.SKIPPED_START_UNCHANGED
    window_s = settings.prefix_warmup_window_minutes * 60.0
    if (reason := _skip_reason(client, _STARTUP_SESSION, window_s)) is not None:
        return reason
    await _send(
        client=client,
        session_id=_STARTUP_SESSION,
        effort_level=effort_level,
        trigger="startup",
        trace_id=trace_id,
        tools=tools,
        system_prompt=system_prompt,
        start_hash=start_hash,
    )
    await asyncio.to_thread(record.put, key, mode_name, start_hash)
    return WarmupOutcome.SENT


async def _load_owner() -> tuple[UUID, str, str | None] | None:
    """Read the owner's user row by the configured owner email.

    Returns:
        ``(user_id, email, display_name)``, or ``None`` when no owner email is set or no row
        matches.
    """
    from sqlalchemy import func, select  # noqa: PLC0415

    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415
    from personal_agent.service.models import UserModel  # noqa: PLC0415

    owner_email = settings.agent_owner_email
    if not owner_email:
        return None
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(UserModel.user_id, UserModel.email, UserModel.display_name).where(
                    func.lower(UserModel.email) == owner_email.lower()
                )
            )
        ).first()
    return (row[0], row[1], row[2]) if row is not None else None
