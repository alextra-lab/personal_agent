"""A silent read of the local primary's prompt before the owner asks (FRE-1815, FRE-1955, FRE-2033).

The model server reads new text slowly: a cold read of the stable prompt start (tools and system
prompt) takes about 15 s on llama.cpp, and a long conversation takes minutes on Splash. This module
reads the text first, in idle time, with one prefill-only request (``max_tokens`` 1). The request is
built by the same builders as a real turn, so the prompt matches byte for byte, and the server finds
it in its cache.

Two kinds of read:

* **The prompt start** (llama.cpp and Splash). When a session with no history opens, when its effort
  level changes, and once at gateway start when the start changed since the last version
  (``prefix_start_record``). The effort sits early in the prompt, so each level has its own start.
* **The conversation** (Splash only, ``early_read``). The history of a conversation joins the start,
  as the next turn builds it. It runs after an answer (once the writer of the short versions and the
  facts check of that turn ended) and when the owner opens a conversation that has history.

Rules for every read. It is off when ``prefix_warmup_enabled`` is false. It reads only a local
primary. It is skipped when a call is in flight on the deployment. It takes no concurrency slot, and
a real user-facing call cancels it (``PrefixWarmState``). It logs its own events (``prefix_warmup_*``)
and emits no ``model_call_completed``, so no cost row and no turn statistic counts it.

Rules that hold for llama.cpp only, because it keeps one slot for each running request and a hybrid
model cannot keep the cache after a cut. An attach of a session with history sends nothing: a warm-up
would match the slot of that session and cut its history. A read is skipped when a turn or a read used
the same start in the window (``prefix_recently_used``), and when as many other sessions used the
deployment as it has slots (``slots_held``). Splash keeps its cache by content, not by slot (measured
on 1.9.2 with Glimmer): earlier conversations stayed cached after four other reads, and a read that
a client cancels keeps the part that it read, in steps of 4,096 tokens. These two rules and the
history rule do not apply to it. Both engines keep the rule that one session and level get one read
for each window, except that a new answer always allows a new conversation read.

Gateway start (FRE-1955). A new version whose prompt start differs from the old one makes the first
question read the whole start. Shortly after start, the start of the owner's Standard level is built
as a turn builds it and hashed (``wire_start_hash``). It is compared with the hash that the last
version confirmed (``prefix_start_record``). Equal: nothing is sent. Different: one read. No record:
the hash is recorded and nothing is sent, because the live slots then probably hold that start. On
llama.cpp the read of a changed start cannot cut a live slot: the model is a hybrid, so the server
restores a saved state only at a checkpoint, and every checkpoint sits after the first byte where the
old and the new start differ. The record is confirm-only so that this holds.
"""

from __future__ import annotations

import asyncio
import contextvars
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from personal_agent.config import settings
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.config.seshat_effort import EffortLevel, effort_spec, mode_for_spec
from personal_agent.llm_client.prefix_warm_state import get_prefix_warm_state
from personal_agent.owner_context import bind_owner_turn, is_owner_email, reset_owner_turn
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from personal_agent.llm_client.litellm_client import LiteLLMClient

log = get_logger(__name__)

WarmupTrigger = Literal["attach", "effort_change", "startup", "after_answer", "open_history"]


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
    SKIPPED_NOT_SPLASH = "skipped_not_splash"
    SKIPPED_NO_HISTORY = "skipped_no_history"
    SKIPPED_HISTORY_OPEN = "skipped_history_open"
    SKIPPED_COMPACTION_EXPECTED = "skipped_compaction_expected"
    SKIPPED_SUPERSEDED = "skipped_superseded"
    SKIPPED_PROBE = "skipped_probe"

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
    effort_level: EffortLevel | None,
    trigger: WarmupTrigger,
    has_history: bool = False,
    answer_trace_id: str | None = None,
) -> None:
    """Start a warm-up in the background and return at once.

    Never raises, and never waits. A caller on the request path may call it as its last step.

    Args:
        session_id: The session that opened, changed its level or got an answer.
        user_id: The session's owner.
        effort_level: The level that applies from the next turn. ``None`` reads the stored level
            of the session, for ``after_answer``.
        trigger: Why: ``attach``, ``effort_change`` or ``after_answer``.
        has_history: True when the session already has turns. An attach of such a session is
            logged as ``open_history``. It reads the conversation on Splash and sends nothing on
            llama.cpp.
        answer_trace_id: The trace of the answer, for ``after_answer`` (FRE-2033).
    """
    if not settings.prefix_warmup_enabled:
        return
    if has_history and trigger == "attach":
        trigger = "open_history"
    try:
        task = asyncio.create_task(
            _run(
                session_id=session_id,
                user_id=user_id,
                effort_level=effort_level,
                trigger=trigger,
                has_history=has_history,
                answer_trace_id=answer_trace_id,
            ),
            # A read after an answer starts inside the turn: it must not carry the turn's trace
            # id, recorder, probe mark or place into its own log lines (FRE-2033).
            context=contextvars.Context() if trigger == "after_answer" else None,
        )
    except RuntimeError:  # no running loop
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _run(
    *,
    session_id: str,
    user_id: UUID,
    effort_level: EffortLevel | None,
    trigger: WarmupTrigger,
    has_history: bool,
    answer_trace_id: str | None = None,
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
            answer_trace_id=answer_trace_id,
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
    effort_level: EffortLevel | None,
    trigger: WarmupTrigger,
    trace_id: str,
    has_history: bool = False,
    answer_trace_id: str | None = None,
) -> WarmupOutcome:
    """Send one prefill-only request for a session's primary and effort level, when it is safe.

    Args:
        session_id: The session.
        user_id: The session's owner.
        effort_level: The level whose prompt start to read. ``None`` reads the stored level of
            the session (a conversation read).
        trigger: Why: ``attach``, ``effort_change``, ``after_answer`` or ``open_history``.
        trace_id: The warm-up's own trace id.
        has_history: True when the session already has turns. An attach is then a conversation
            read on Splash. On llama.cpp it is skipped: the session holds its own slot (the stable
            start plus its history), and a warm-up would match that slot and cut the history from
            it. A level change is still warmed, because the new level changes the start early, so it
            does not match that slot.
        answer_trace_id: The trace of the answer, for ``after_answer``.

    Returns:
        The outcome: ``SENT`` or one ``SKIPPED_*`` member.

    Raises:
        Exception: Any failure of the request. :func:`_run` logs it.
    """
    if not settings.prefix_warmup_enabled:
        return WarmupOutcome.SKIPPED_DISABLED
    if has_history and trigger == "attach":
        trigger = "open_history"
    if trigger in ("after_answer", "open_history"):
        from personal_agent.orchestrator.early_read import warm_conversation  # noqa: PLC0415

        return await warm_conversation(
            session_id=session_id,
            user_id=user_id,
            effort_level=effort_level,
            trigger=trigger,
            trace_id=trace_id,
            answer_trace_id=answer_trace_id,
        )
    assert effort_level is not None  # only a conversation read may leave the level to the row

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
        selection=selection,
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


def is_splash(client: LiteLLMClient) -> bool:
    """Tell whether the client's deployment is served by Splash with the Glimmer dialect.

    Args:
        client: A local primary client.

    Returns:
        True for ``splash_glimmer``. Splash keeps its cache by content, so the slot rules of
        llama.cpp do not apply to it (FRE-2033).
    """
    from personal_agent.llm_client.models import Dialect  # noqa: PLC0415
    from personal_agent.llm_client.types import ModelRole  # noqa: PLC0415

    return client.dialect_for_role(ModelRole.PRIMARY) is Dialect.SPLASH_GLIMMER


def _skip_reason(client: LiteLLMClient, session_id: str, window_s: float) -> WarmupOutcome | None:
    """Run the safety checks. Synchronous, so nothing can run between it and a start.

    The rate limit and the call in flight apply to every engine. The two slot rules
    (``prefix_recently_used`` and ``slots_held``) are the rules of llama.cpp: they do not apply to
    Splash, where a read of text that is cached costs about 0.3 s and no slot is held (FRE-2033).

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
    if is_splash(client):
        return None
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
    with_revealed_tools: bool = False,
    selection: str | None = None,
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
        with_revealed_tools: Read the tools that the session revealed and list them after the
            base tools, as a turn does (``ctx.revealed_tools``). A conversation read sets it. A
            session with no history has revealed none.
        selection: The primary deployment that the session selected, or ``None`` for the role's
            binding (or for a caller that already bound the selection). The text of ``web_search``
            names Glimmer's reading speed for Glimmer only (FRE-2036), so the tool array is built
            for the primary of the session, as a turn builds it.

    Returns:
        ``(tools, system_prompt, operator_stanza)``. The stanza is empty when none was resolved.
    """
    from personal_agent.brainstem import get_current_mode  # noqa: PLC0415
    from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.channels import Channel  # noqa: PLC0415
    from personal_agent.orchestrator.executor import (  # noqa: PLC0415
        _load_revealed_tools,
        _populate_operator_identity,
    )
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
    if with_revealed_tools:
        ctx.revealed_tools = await _load_revealed_tools(ctx)
    registry = get_default_registry()
    owner_token = bind_owner_turn(is_owner_email(email))
    selection_token = set_current_selection({"primary": selection}) if selection else None
    try:
        tools = primary_tool_definitions(registry, ctx.mode, ctx.revealed_tools)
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
        if selection_token is not None:
            reset_current_selection(selection_token)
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
    messages: list[dict[str, Any]] | None = None,
    priority: str | None = None,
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
        messages: The messages of the request. ``None`` sends the one short user message of a
            prompt-start read. A conversation read sends the history and that message.
        priority: The scheduling tier for the router, or ``None`` (FRE-2033).

    Raises:
        Exception: Any failure of the request. The prefix is then marked as not warm.
        asyncio.CancelledError: A real call cancelled the warm-up.
    """
    state = get_prefix_warm_state()
    key = client.model_key
    mode_name = client.mode_name
    hash_field: dict[str, str] = {} if start_hash is None else {"wire_start_hash": start_hash}
    request_messages = (
        messages if messages is not None else [{"role": "user", "content": _WARMUP_USER_MESSAGE}]
    )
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
        message_count=len(request_messages),
        trace_id=trace_id,
        **hash_field,
    )
    try:
        result = await client.prefill_only(
            messages=request_messages,
            system_prompt=system_prompt,
            tools=tools,
            trace_id=trace_id,
            timeout_s=float(settings.prefix_warmup_timeout_seconds),
            **({} if priority is None else {"priority": priority}),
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
