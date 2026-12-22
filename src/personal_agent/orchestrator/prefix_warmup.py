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
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from personal_agent.config import settings
from personal_agent.config.seshat_effort import EffortLevel, effort_spec, mode_for_spec
from personal_agent.llm_client.prefix_warm_state import get_prefix_warm_state
from personal_agent.owner_context import bind_owner_turn, is_owner_email, reset_owner_turn
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

WarmupTrigger = Literal["attach", "effort_change"]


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

    @property
    def skip_reason(self) -> str | None:
        """Return the reason of a skip, or ``None`` for a sent request."""
        return None if self is WarmupOutcome.SENT else self.value.removeprefix("skipped_")


#: The user message of a warm-up. It is short, so that the end of the warm-up prompt sits at the
#: end of the stable start. The server then keeps its checkpoint there.
_WARMUP_USER_MESSAGE = "ready"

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

    from personal_agent.brainstem import get_current_mode  # noqa: PLC0415
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
    from personal_agent.llm_client.concurrency import (  # noqa: PLC0415
        get_inference_concurrency_controller,
    )
    from personal_agent.llm_client.factory import get_llm_client  # noqa: PLC0415
    from personal_agent.llm_client.litellm_client import LiteLLMClient  # noqa: PLC0415
    from personal_agent.llm_client.models import Placement, ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.prompt_prefix import (  # noqa: PLC0415
        assemble_base_system_prompt,
        prepend_tool_prompts,
        primary_tool_definitions,
        prompt_tool_names,
    )
    from personal_agent.service import app as service_app  # noqa: PLC0415
    from personal_agent.tools import get_default_registry  # noqa: PLC0415

    # The same resolution as a turn: the session's stored selection, then the level's mode.
    selection, _provenance = await service_app._resolve_session_selection(
        session_id, None, user_id, trace_id=trace_id
    )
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

    state = get_prefix_warm_state()
    window_s = settings.prefix_warmup_window_minutes * 60.0
    key = client.model_key
    mode_name = client.mode_name

    max_slots = client.model_def.max_concurrency

    def _skip_reason() -> WarmupOutcome | None:
        """Run the four safety checks. Synchronous, so nothing can run between it and a start."""
        if state.warmed_recently(key, mode_name, session_id, window_s):
            return WarmupOutcome.SKIPPED_RATE_LIMITED
        active = get_inference_concurrency_controller().get_status()["models"].get(key, {})
        if active.get("active", 0):
            return WarmupOutcome.SKIPPED_CALL_IN_FLIGHT
        if state.prefix_recently_used(key, mode_name, window_s):
            return WarmupOutcome.SKIPPED_PREFIX_WARM
        if state.slots_held(key, window_s, excluding=session_id) >= max_slots:
            return WarmupOutcome.SKIPPED_SLOTS_HELD
        return None

    if (reason := _skip_reason()) is not None:
        return reason

    # The prefix, built as a turn builds it. The operator stanza comes from the same function.
    from personal_agent.orchestrator.channels import Channel  # noqa: PLC0415
    from personal_agent.orchestrator.executor import _populate_operator_identity  # noqa: PLC0415
    from personal_agent.orchestrator.types import ExecutionContext  # noqa: PLC0415

    email, display_name = await _load_user(user_id)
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
    # FRE-1747: a turn of the owner lists the owner-only tools, so the warm-up lists them too.
    # Else the cached prefix would differ from the prefix of the turn that it warms.
    owner_token = bind_owner_turn(is_owner_email(email))
    try:
        tools = primary_tool_definitions(registry, ctx.mode, ())
        tool_names = prompt_tool_names(registry, ctx.mode)
    finally:
        reset_owner_turn(owner_token)
    system_prompt, _ = prepend_tool_prompts(
        assemble_base_system_prompt(ctx.operator_stanza, tool_names),
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=tool_names,
    )

    # Re-check all four: the awaits above let a call or another warm-up start. No await sits
    # between this check and ``start_warmup``, so two attaches cannot both pass it.
    if (reason := _skip_reason()) is not None:
        return reason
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
    )
    return WarmupOutcome.SENT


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
