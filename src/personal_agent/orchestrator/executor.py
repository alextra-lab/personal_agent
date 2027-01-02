"""Orchestrator execution loop and state machine.

This module implements the core orchestrator state machine with step functions.
The executor coordinates task execution through explicit state transitions.
"""

import asyncio
import contextlib
import functools
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import Token
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID, uuid4

from opentelemetry.context.context import Context
from opentelemetry.trace import Span

from personal_agent.brainstem import get_mode_manager
from personal_agent.captains_log.turn_evidence import (
    CandidatePopulation,
    GroundingRecord,
    InlineOutcome,
    MemoryItemKind,
    build_recall_candidates,
    build_turn_evidence,
    derive_evidence_presence,
    mark_truncated,
    memory_item_identity,
)
from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.config.governance_loader import LiveGovernanceConfig
from personal_agent.fact_check.conversation_note import note_text
from personal_agent.geo.turn_place import TurnPlaceRecord
from personal_agent.grounding.citations import (
    count_near_miss_markers,
    find_malformed_markers,
    link_citation_markers,
    parse_citations,
    strip_citation_markers,
)
from personal_agent.grounding.enforcement import (
    TurnDecision,
    build_retry_directive,
    decide,
)
from personal_agent.grounding.enforcement_selection import (
    EnforcementBand,
    EnforcementLevel,
    EnforcementSelection,
    SelectionReason,
)
from personal_agent.grounding.source_registry import (
    ENTRY_SOURCE_TOOLS,
    SourceRegistry,
    url_entries,
)
from personal_agent.grounding.verification import (
    TurnEvidenceClass,
    TurnShape,
    TurnVerification,
    apply_entailment,
    build_grounding_record,
    classify_turn_evidence,
    classify_turn_shape,
    unavailable,
    verify_turn,
)
from personal_agent.llm_client import ModelRole
from personal_agent.llm_client.message_content import (
    MessageContent,
    get_text_content,
    merge_content,
)
from personal_agent.llm_client.models import (
    Placement,
    synthesis_retains_tools,
)
from personal_agent.llm_client.tool_call_parser import (
    BROKEN_TOOL_CALL_NOTE,
    is_only_tool_call_markup,
)
from personal_agent.llm_client.types import (
    LLMBrokenToolCall,
    LLMOutputCapReached,
    ToolCall,
    is_context_window_error,
)
from personal_agent.observability.topology import observe_topology
from personal_agent.orchestrator.context_window import (
    apply_context_window,
    estimate_messages_tokens,
)
from personal_agent.orchestrator.expansion_types import (
    SKIP_REASON_TEXT,
    MemoryItemKey,
    PlannerMemoryDigest,
    SkipReason,
)
from personal_agent.orchestrator.loop_gate import (
    GateDecision,
    GateResult,
    ToolLoopPolicy,
    call_failed,
    stable_hash,
)
from personal_agent.orchestrator.routing import is_memory_recall_query
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.session_history import EVICTED_PREFIX
from personal_agent.orchestrator.skills import skills_for_tools, tools_revealed_by
from personal_agent.orchestrator.time_anchor import (
    format_utc_minute,
    seen_clause,
    stamp_replayed_turns,
)
from personal_agent.orchestrator.tool_dispatch import (
    announce_failed_call,
    deliver_mid_turn_note,
    dispatch_tool_call,
    emit_tool_event,
    failure_detail,
    not_revealed_error,
    tool_exception_error,
    undispatched_failure,
)
from personal_agent.orchestrator.turn_notes import clean_note_text, history_with_turn_notes
from personal_agent.orchestrator.types import (
    ConstraintResolutionRecord,
    ExecutionContext,
    OrchestratorResult,
    OrchestratorStep,
    TaskState,
)
from personal_agent.orchestrator.unmeasured_claim import detect_unmeasured_claim
from personal_agent.orchestrator.untrusted_channel import (
    EARLIER_RESULTS_TOOL,
    MEMORY_RECALL_TOOL,
    USER_CORRECTIONS_TOOL,
    WORKER_REPORTS_TOOL,
    earlier_results_result,
    harness_call_id,
    harness_tool_exchange,
    is_harness_tool_result,
    recalled_memory_result,
    user_corrections_result,
)
from personal_agent.probe_context import is_probe_turn
from personal_agent.request_gateway.budget import estimate_tokens
from personal_agent.request_gateway.memory_status import (
    MemoryStatusReport,
    RecallOutcome,
    RecallStageReport,
    RenderStageReport,
    classify_recall_admission,
    memory_state_line,
)
from personal_agent.telemetry import (
    BROKEN_TOOL_CALL_REPLY,
    LLM_STEP_COMPLETED,
    MODEL_CALL_ERROR,
    ORCHESTRATOR_FATAL_ERROR,
    PRIMARY_CONTEXT_WINDOW_TRIMMED,
    PRIMARY_GENERATION_HIT_BOUND,
    PRIMARY_OUTPUT_CAP_REACHED,
    PRIMARY_TOOL_CALL_CUT_AT_BOUND,
    REPLY_READY,
    STATE_TRANSITION,
    STEP_EXECUTED,
    STEP_PLANNING_COMPLETED,
    STEP_PLANNING_STARTED,
    TASK_COMPLETED,
    TASK_FAILED,
    TASK_STARTED,
    UNKNOWN_STATE,
    get_logger,
)
from personal_agent.telemetry.redaction import round_coordinates
from personal_agent.telemetry.spans import close_step_span, open_step_span
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import ToolExecutionLayer, get_default_registry
from personal_agent.tools.argument_aliases import canonical_arguments
from personal_agent.tools.contract import DispatchCode, dispatch_error, render_json
from personal_agent.tools.executor import argument_length, mode_refusal
from personal_agent.tools.private_arguments import (
    mask_arguments,
    mask_value,
    private_names,
    scrub_text,
)
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolErrorDetail

log = get_logger(__name__)

# ── Tool loop gate helpers ─────────────────────────────────────────────────

_live_governance_config: LiveGovernanceConfig | None = None


def _get_cached_governance_config() -> object:
    """Module-level governance config. It reloads when the stored overrides change (FRE-1724)."""
    global _live_governance_config
    if _live_governance_config is None:
        from personal_agent.config import load_governance_config  # noqa: PLC0415

        _live_governance_config = LiveGovernanceConfig(load_governance_config)
    return _live_governance_config.get()


def _get_tool_loop_policy(tool_name: str) -> ToolLoopPolicy:
    """Returns loop policy for tool_name, or ToolLoopPolicy() defaults if not configured.

    Args:
        tool_name: The name of the tool to look up in governance config.

    Returns:
        ToolLoopPolicy with values from governance config, or defaults if not found.
    """
    try:
        gov_config = _get_cached_governance_config()
        tool_policy = gov_config.tools.get(tool_name)  # type: ignore[attr-defined]
        if tool_policy is None:
            return ToolLoopPolicy()
        return ToolLoopPolicy(
            loop_max_per_signature=tool_policy.loop_max_per_signature,
            loop_max_consecutive=tool_policy.loop_max_consecutive,
            loop_output_sensitive=tool_policy.loop_output_sensitive,
            loop_consecutive_terminal=tool_policy.loop_consecutive_terminal,
        )
    except Exception:  # noqa: BLE001
        return ToolLoopPolicy()


def _answering_is_local(ctx: "ExecutionContext") -> bool:
    """Return True when the deployment that answers this turn is local and free (FRE-1863).

    A fact of the deployment (local provider, no price in ``config/models.yaml``), never a
    model name. It is the deployment that answers, which is not always the primary's: an image
    or a Tier-2 PDF pins the turn to the ``vision`` role. An unresolvable deployment reads as
    not local, which keeps the paid limits.
    """
    active = _resolve_answering_deployment(ctx)
    return active is not None and active.is_local


def _base_tool_iterations(ctx: "ExecutionContext") -> int:
    """Return the tool-iteration ceiling before any grant: 50 on a local model, else 25."""
    if _answering_is_local(ctx):
        return settings.orchestrator_max_tool_iterations_local
    return settings.orchestrator_max_tool_iterations


def _resolve_max_iterations(ctx: "ExecutionContext") -> int:
    """Return the effective max-tool-iterations ceiling for this request.

    The base ceiling is ``orchestrator_max_tool_iterations`` for every turn: the
    task type does not allocate capability (ADR-0142 D1, FRE-1394). The one exception is
    the deployment that answers: a turn answered by a local model (local provider, no price)
    reads ``orchestrator_max_tool_iterations_local`` instead, because a local round costs
    nothing per token (FRE-1863). A paid model keeps the base, also when the session's
    primary is local and an image sent the turn to the vision model. Any
    ``tool_iteration_bonus`` granted by a user "Continue" decision at a
    constraint pause (ADR-0076) is added on top, since the user explicitly
    opted to proceed past the original limit.

    ``grounding_retrieval_grant`` (FRE-1282) is added on the same footing. Since ADR-0151
    D3 and D5 (FRE-1509) nothing adds to it: the grounding retry cites and cannot call a
    tool, and pre-generation forcing is withdrawn, so it stays 0.
    """
    resolved = _base_tool_iterations(ctx) + ctx.tool_iteration_bonus + ctx.grounding_retrieval_grant
    # ADR-0142 (FRE-1391): stamp the post-grant value actually used, so the route-trace
    # ledger records what ran rather than what was configured (AC-1). Re-stamped on
    # every call — including the reflection-cadence check on a tool-free turn — so the
    # last call before turn end reflects any bonus granted mid-turn.
    ctx.effective_tool_iteration_ceiling = resolved
    return resolved


def _tool_budget_message(remaining: int) -> str:
    """Build the tool-budget countdown message for the given rounds remaining (ADR-0149 D1).

    Args:
        remaining: Tool rounds left before the primary loses tool access this turn.

    Returns:
        The warning text. ``deliver_mid_turn_note`` adds it to the transcript.
    """
    if remaining == 0:
        return (
            "⚠️ Tool budget: this is your last round. Your next reply will have no tools available. "
            "Gather what you still need now, in parallel, and be ready to write your answer."
        )
    return (
        f"⚠️ Tool budget: {remaining} tool round(s) remaining "
        "(a round may hold several parallel calls). Prioritize synthesis — "
        "start another round only if it is strictly necessary to answer the user's question."
    )


def _turn_deadline_remaining(ctx: "ExecutionContext") -> float:
    """Seconds left in this turn's work budget (FRE-973, credited per ADR-0142 D4a).

    May be negative once the budget is exhausted. Checked at the LLM-call seam
    in step_llm_call (bounds an in-flight call to whatever remains) and in
    step_tool_execution's iteration-limit gate (skips the interactive
    "continue?" pause once there is no time left to spend asking).

    ``credited_pause_seconds`` is added back so a human's wait on a pause card
    does not itself consume the work budget — otherwise
    ``orchestrator_task_timeout_seconds`` would be spent partly on generation
    and partly on however long the user took to answer a prompt. Bounded
    separately by :func:`_turn_lifetime_remaining`, which this credit can
    never push past.
    """
    return (
        ctx.turn_started_monotonic
        + settings.orchestrator_task_timeout_seconds
        + ctx.credited_pause_seconds
    ) - time.monotonic()


def _turn_lifetime_remaining(ctx: "ExecutionContext") -> float:
    """Seconds left in this turn's absolute lifetime cap (ADR-0142 D4a).

    Unlike :func:`_turn_deadline_remaining`, never extended by anything —
    not a credited pause, not an iteration-limit grant. Bounds the clock;
    ``_turn_deadline_remaining`` bounds the work. A pause already waiting
    when this reaches zero is preempted to its safe default
    (``_maybe_pause_for_constraint``); an in-flight LLM call is bounded by
    the lesser of the two (step_llm_call); the driver loop in
    :func:`execute_task` checks it before dispatching every step except
    ``SYNTHESIS`` (ADR-0143 D4).
    """
    return (
        ctx.turn_started_monotonic + settings.orchestrator_turn_lifetime_seconds
    ) - time.monotonic()


# ── Constraint governance (ADR-0076 / FRE-389) ─────────────────────────────


def _is_turn_cancelled(session_id: str) -> bool:
    """Return whether the user requested cancellation for this session (ADR-0076)."""
    from personal_agent.transport.agui.ws_endpoint import is_cancel_requested

    return is_cancel_requested(session_id)


def _get_cancel_event(session_id: str) -> asyncio.Event | None:
    """Return the session's cancel event, or None if it has never connected (FRE-1375).

    ``get_cancel_event`` is deliberately non-creating: only a session that has
    connected over WebSocket at least once (a fact that is stable once true — it
    does not flip back on a later disconnect) has any possible source of a
    ``USER_CANCEL``. Racing against a freshly-created Event that can never be set
    would be a no-op in production, but pytest-asyncio's per-test event loops make
    a *reused* ``asyncio.Event`` object from a prior test's closed loop resolve as
    spuriously "done" the instant it's raced again — surfacing as a phantom cancel
    on a completely unrelated test that happens to reuse the same session_id.
    """
    from personal_agent.transport.agui.ws_endpoint import get_cancel_event

    return get_cancel_event(session_id)


async def _emit_turn_cancelled(*, session_id: str, trace_id: str) -> None:
    """Emit a ``CANCELLED`` event and clear the cancel flag (ADR-0076)."""
    from personal_agent.transport.agui.transport import emit_cancelled
    from personal_agent.transport.agui.ws_endpoint import clear_cancel_flag

    log.info("user_cancel_synthesis", trace_id=trace_id, session_id=session_id)
    await emit_cancelled(session_id=session_id, trace_id=trace_id)
    clear_cancel_flag(session_id)


async def _run_expansion_unless_cancelled(
    ctx: "ExecutionContext", expansion: "Awaitable[ExpansionResult]"
) -> "ExpansionResult | None":
    """Await the expansion, or return ``None`` the moment the user cancels (FRE-1776).

    FRE-1375 raced the cancel event against the primary's own model call only, so a
    Stop pressed during a sub-agent fan-out waited for every sub-agent to finish.
    Racing the whole expansion here covers the planner call, every in-flight
    sub-agent and every task not yet started: cancelling the expansion task
    propagates into the serial ``await`` or the side-by-side ``TaskGroup`` in
    ``ExpansionController._run_dispatch``, and each cancelled ``run_sub_agent`` writes
    its audit record and re-raises. Same two-task ``asyncio.wait`` pattern as
    :func:`_call_primary_llm`.

    Args:
        ctx: The turn's context, for ``session_id`` and ``trace_id``.
        expansion: The ``ExpansionController.execute`` coroutine, not yet awaited.

    Returns:
        The expansion's result, or ``None`` if the cancel event fired first. With no
        cancel event for the session (``_get_cancel_event`` is non-creating), the
        expansion is awaited directly, exactly as before.
    """
    cancel_event = _get_cancel_event(ctx.session_id) if ctx.session_id else None
    if cancel_event is None:
        return await expansion

    expansion_task = asyncio.ensure_future(expansion)
    cancel_wait_task = asyncio.ensure_future(cancel_event.wait())
    race_tasks = (expansion_task, cancel_wait_task)
    try:
        done, _pending = await asyncio.wait(race_tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Unconditional, as in _call_primary_llm: an outside cancellation of this
        # await must never orphan sub-agents still generating.
        for task in race_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*race_tasks, return_exceptions=True)

    # Cancel checked first: Stop wins a tie, as on the primary path.
    if cancel_wait_task in done:
        log.info(
            "user_cancel_during_sub_agents",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return None
    return expansion_task.result()


async def _emit_classified_error(ctx: "ExecutionContext", classified: "ClassifiedError") -> None:
    """Push a ``RUN_ERROR`` event so the PWA renders the classified failure (FRE-398).

    Best-effort: transport failures must never mask the real error or crash
    the executor.

    Args:
        ctx: Execution context providing ``session_id`` and ``trace_id``.
        classified: The structured error description to surface.
    """
    if not ctx.session_id:
        return
    try:
        from personal_agent.transport.agui.transport import emit_classified_error

        await emit_classified_error(
            session_id=ctx.session_id,
            trace_id=ctx.trace_id,
            classified=classified,
        )
    except Exception:
        log.debug(
            "classified_error_emit_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )


def _resolve_context_max() -> int:
    """Return the active primary model's context window.

    Resolves the profile-active primary model's ``context_length`` (e.g. 200K
    for cloud Sonnet, 131K for local Qwen) so both the PWA status meter
    (FRE-414) and the in-turn compaction/consent gate (FRE-972) measure
    pressure against the real window instead of the static local budget.
    Falls back to the configured budget when the model config can't be
    resolved. Delegates to the shared resolver (FRE-978) also used by the
    pre-LLM gateway's Stage 7 budget trim.

    Returns:
        The active model's context length, or ``settings.context_window_max_tokens``.
    """
    from personal_agent.config.model_loader import resolve_active_context_length  # noqa: PLC0415

    return resolve_active_context_length("primary", fallback=settings.context_window_max_tokens)


def _resolve_answering_deployment(ctx: "ExecutionContext") -> "ActiveDeployment | None":
    """Return the facts of the deployment that answers this turn (FRE-1863).

    After the turn's first model call that is ``ctx.answering_model_key``. Before it, the key
    is resolved the way ``step_llm_call`` resolves it: the pinned ``vision`` role for an image
    or a Tier-2 PDF, else the session's selection for the role. ``None`` when the deployment
    cannot be resolved: callers then keep the cautious, paid-model limits.

    Args:
        ctx: Execution context.

    Returns:
        The answering deployment, or ``None``.
    """
    from personal_agent.config.model_loader import resolve_active_deployment  # noqa: PLC0415

    key = ctx.answering_model_key
    if key is None:
        role = (ctx.selected_model_role or ModelRole.PRIMARY).value
        try:
            key = _effective_attachment_routing_key(ctx, role)
        except Exception:  # noqa: BLE001 - a routing fault reaches step_llm_call; here it is "unknown"
            return None
    return resolve_active_deployment(model_key=key)


def _mark_turn_request(ctx: "ExecutionContext") -> None:
    """Record where the user's request sits in ``ctx.messages`` (FRE-1863).

    Called once, before the turn's first model call. The request is then the last user
    message, because the harness has added none of its own yet. A HYBRID turn marks it in
    :func:`_append_synthesis_exchange`, before its synthesis instruction goes in.

    Args:
        ctx: Execution context.
    """
    if ctx.turn_request_index is not None:
        return
    for i in range(len(ctx.messages) - 1, -1, -1):
        if ctx.messages[i].get("role") == "user":
            ctx.turn_request_index = i
            return


# ── Messages that the owner sends while the turn runs (FRE-1997, stage 2) ────


def _owner_words(ctx: "ExecutionContext") -> str:
    """Return what the owner said in this turn: the request, then each message taken mid-turn.

    The capture, the memory extraction and the reflection read this as the owner's words.
    ``ctx.user_message`` stays the request alone, because the code at the start of the turn reads
    it (the confirmation check, the page range, the recall).

    Args:
        ctx: Execution context.

    Returns:
        The request when no message was taken; else the texts joined by a blank line.
    """
    return "\n\n".join([ctx.user_message, *ctx.midturn_texts])


def _template_drops_reasoning(llm_client: Any) -> bool:
    """Tell whether a local model's chat template would drop the reasoning of earlier rounds.

    A user message after a tool result becomes the last user turn. A Qwen-family template that
    does not keep the reasoning (``preserve_thinking`` not sent as true) then drops the reasoning
    of every earlier assistant message, the rendered prefix changes, and the server prefills the
    whole turn again. With thinking off there is no reasoning to drop. A paid model is not a
    local template: it returns ``False``.

    Args:
        llm_client: The client built for this call.

    Returns:
        ``True`` when the take must wait for the end of the turn.
    """
    from personal_agent.llm_client.litellm_client import (  # noqa: PLC0415
        declared_chat_template_kwargs,
    )
    from personal_agent.llm_client.models import Dialect, ModelDefinition  # noqa: PLC0415

    if getattr(llm_client, "placement", None) is not Placement.LOCAL:
        return False
    model_def = getattr(llm_client, "model_def", None)
    if not isinstance(model_def, ModelDefinition):
        return True  # a local client of unknown mode: the cautious answer
    try:
        dialect = llm_client.dialect_for_role(ModelRole.PRIMARY)
        mode = model_def.resolve_mode()
        if dialect is Dialect.LLAMACPP_QWEN:
            thinking = mode.enable_thinking is not False
        elif dialect is Dialect.LLAMACPP_QWEN4:
            thinking = mode.enable_thinking is True
        elif dialect is Dialect.LLAMACPP_NEMOCHONK:
            thinking = True  # the model cannot turn reasoning off
        elif dialect is Dialect.SPLASH_GLIMMER:
            # FRE-2020: the Glimmer template renders the reasoning of every assistant message in
            # place, whatever follows it, and has no switch to drop it. A user message after a tool
            # result leaves every earlier byte as it was.
            return False
        else:
            return False
        kept = (declared_chat_template_kwargs(dialect, mode) or {}).get("preserve_thinking")
    except Exception:  # noqa: BLE001 - a mode the wire builder refuses: do not take
        return True
    return thinking and kept is not True


def _midturn_block_reason(ctx: "ExecutionContext", llm_client: Any = None) -> str | None:
    """Name the reason why the turn takes no message now, or ``None`` when it may.

    The states of the ticket: a forced or retried answer is decided by the caller, which never asks.
    Here: no taker, the kept results are off, the no-think suffix is on, a local template that
    drops the reasoning, Stop is asked or the turn ended early, the compaction gave up, no time is
    left, or the block of the turn is not inlined yet (the inline step would then target the new
    message).

    Args:
        ctx: Execution context.
        llm_client: The client of the call that follows, or ``None`` when the caller has none.

    Returns:
        A short code for the log, or ``None``.
    """
    if ctx.midturn_take is None:
        return "no_taker"
    if not settings.conversation_keep_tool_results:
        return "kept_results_off"
    if llm_client is not None and _template_drops_reasoning(llm_client):
        return "template_drops_reasoning"
    if settings.llm_append_no_think_to_tool_prompts:
        # The suffix goes on the last user message of each request. A message that joins later
        # would take it from the request, and every byte after the history would change.
        return "no_think_suffix"
    if ctx.turn_stopped_early or (ctx.session_id and _is_turn_cancelled(ctx.session_id)):
        return "stop"
    if ctx.compaction_gave_up or ctx.force_synthesis_from_context:
        return "compaction_gave_up"
    if min(_turn_deadline_remaining(ctx), _turn_lifetime_remaining(ctx)) <= 0:
        return "no_time"
    if not ctx.turn_context_inlined:
        return "context_not_inlined"
    return None


def _midturn_headroom_tokens(ctx: "ExecutionContext") -> int:
    """Return how many tokens the prompt can still take before the hard trigger of the compaction.

    A take adds text after the gate of the compaction has measured the prompt. Up to 20 messages of
    20,000 characters can wait, so the take is bounded here. A message that does not fit stays
    waiting and starts the next turn, as in stage 1.

    Args:
        ctx: Execution context.

    Returns:
        The headroom in estimated tokens. 0 or less when nothing fits or the window is unknown.
    """
    from personal_agent.orchestrator.within_session_compression import (  # noqa: PLC0415
        hard_compression_trigger,
    )

    active = _resolve_answering_deployment(ctx)
    window = active.context_length if active is not None else _resolve_context_max()
    reserve = (active.max_tokens or 0) if active is not None and active.is_local else 0
    trigger = hard_compression_trigger(window, reserve)
    if trigger <= 0:
        return 0
    return trigger - (ctx.prompt_overhead_tokens + estimate_messages_tokens(ctx.messages))


async def _take_midturn_messages(ctx: "ExecutionContext", llm_client: Any = None) -> None:
    """Take the messages that the owner sent while the turn ran, at the safe point.

    The injected taker stores the messages in the conversation and marks them taken in one
    transaction. Only then does the text join ``ctx.messages`` as the newest ``user`` message, so
    every earlier byte of the request stays as it was sent and the prefix cache holds. A fault
    never fails the turn: the messages stay waiting and start the next turn.

    Args:
        ctx: Execution context. ``messages``, ``midturn_texts`` and ``midturn_unread`` change.
        llm_client: The client of the call that follows. Its template decides whether a message
            after a tool result keeps the cache prefix whole.
    """
    reason = _midturn_block_reason(ctx, llm_client)
    if reason is not None:
        if reason != "no_taker":
            log.info("midturn_take_skipped", trace_id=ctx.trace_id, reason=reason)
        return
    take = ctx.midturn_take
    assert take is not None  # _midturn_block_reason returned None
    headroom = _midturn_headroom_tokens(ctx)
    if headroom <= 0:
        log.info("midturn_take_skipped", trace_id=ctx.trace_id, reason="no_headroom")
        return
    try:
        batch = await take(headroom)
    except Exception:
        log.warning("midturn_take_failed", trace_id=ctx.trace_id, exc_info=True)
        return
    if batch is None:
        return
    ctx.messages.append({"role": "user", "content": batch.text})
    ctx.midturn_texts.append(batch.text)
    ctx.midturn_unread = batch
    if ctx.source_registry is not None:
        ctx.source_registry.register_user_message(batch.text)
    log.info("midturn_taken", trace_id=ctx.trace_id, count=len(batch.ids))


async def _confirm_midturn_read(ctx: "ExecutionContext") -> None:
    """Tell the client that the model call which held the taken messages has returned.

    Args:
        ctx: Execution context. ``midturn_unread`` is cleared.
    """
    batch, ctx.midturn_unread = ctx.midturn_unread, None
    if batch is None or ctx.midturn_confirm is None:
        return
    try:
        await ctx.midturn_confirm(batch)
    except Exception:
        log.warning("midturn_confirm_failed", trace_id=ctx.trace_id, exc_info=True)


async def _report_turn_progress(ctx: "ExecutionContext") -> None:
    """Report live turn progress to the ADR-0088 spine (FRE-513).

    Publishes a best-effort ``turn.progress`` event carrying the executor-side live fields
    (tool iteration, context-window occupancy) the cost boundary cannot see. The live
    projector relays these onto ``turn_status`` (ADR-0076 sink); topologies never emit
    ``turn_status`` directly (ADR-0088 D4). Live cost is carried separately on
    ``turn.model_call_completed`` from the cost boundary (D3).

    FRE-1326: ``context_tokens`` is ``ctx.last_prompt_tokens`` — the real,
    provider-reported input-token count of the latest completed primary model call.
    FRE-1547: before the turn's first primary call resolves it is ``None``, never the
    pre-call ``estimate_messages_tokens`` heuristic, which excludes the assembled system
    prompt and under-counts by an order of magnitude. On a HYBRID/DECOMPOSE turn the
    planner and sub-agent calls never touch ``last_prompt_tokens``, so the reports sent
    around the expansion carry ``None`` until the primary's synthesis call resolves, and
    the session lane keeps its last real reading meanwhile.

    Best-effort: a telemetry emission must never break the execution loop.

    Args:
        ctx: Execution context whose live metrics are reported.
    """
    if not ctx.session_id or not ctx.trace_id:
        return
    try:
        from personal_agent.events import get_event_bus
        from personal_agent.events.models import STREAM_TURN_OBSERVED, TurnProgressEvent

        await get_event_bus().publish(
            STREAM_TURN_OBSERVED,
            TurnProgressEvent(
                trace_id=str(ctx.trace_id),
                session_id=str(ctx.session_id),
                tool_iteration=ctx.tool_iteration_count,
                tool_iteration_max=_resolve_max_iterations(ctx),
                context_tokens=ctx.last_prompt_tokens or None,
                context_max=_resolve_context_max(),
                topology=ctx.topology,
            ),
            maxlen=settings.turn_observed_stream_maxlen,
        )
    except Exception:
        log.debug("turn_progress_publish_failed", trace_id=ctx.trace_id, session_id=ctx.session_id)


async def _load_constraint_preference(
    user_id: UUID | None,
    constraint_name: str,
    *,
    trace_id: str,
    session_id: str,
) -> str | None:
    """Load a user's standing preference for a constraint, if any.

    Args:
        user_id: Owning user UUID, or None for headless/API usage.
        constraint_name: Constraint name (e.g. ``tool_iteration_limit``).
        trace_id: Trace context identifier for telemetry correlation.
        session_id: Active session identifier for telemetry correlation.

    Returns:
        The stored ``action_id`` / ``always_pause`` string, or None when no
        preference exists or the lookup fails.
    """
    if user_id is None:
        return None
    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.constraint_preferences_repository import (
        ConstraintPreferencesRepository,
    )

    try:
        async with AsyncSessionLocal() as db:
            repo = ConstraintPreferencesRepository(db)
            return await repo.get_preferred_action(user_id, constraint_name)
    except Exception:
        log.exception(
            "constraint_preference_load_failed",
            constraint=constraint_name,
            trace_id=trace_id,
            session_id=session_id,
        )
        return None


async def _save_constraint_preference(
    user_id: UUID | None,
    constraint_name: str,
    action_id: str,
    *,
    trace_id: str,
    session_id: str,
) -> None:
    """Persist a standing constraint preference (the "Remember this choice" path).

    Args:
        user_id: Owning user UUID, or None for headless/API usage (no-op).
        constraint_name: Constraint name the preference applies to.
        action_id: Stable ``action_id`` chosen by the user.
        trace_id: Trace context identifier for telemetry correlation.
        session_id: Session where the preference was set (audit trail).
    """
    if user_id is None:
        return
    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.constraint_preferences_repository import (
        ConstraintPreferencesRepository,
    )

    source: UUID | None = None
    try:
        source = UUID(session_id)
    except ValueError, AttributeError:
        source = None
    try:
        async with AsyncSessionLocal() as db:
            repo = ConstraintPreferencesRepository(db)
            await repo.upsert(
                user_id=user_id,
                constraint_name=constraint_name,
                preferred_action=action_id,
                source_session_id=source,
            )
    except Exception:
        log.exception(
            "constraint_preference_save_failed",
            constraint=constraint_name,
            trace_id=trace_id,
            session_id=session_id,
        )


# ---------------------------------------------------------------------------
# Durable pending cloud-attachment confirmation (FRE-749 / ADR-0101 §8b)
#
# When the pre-flight cloud-vision cost gate pauses on turn 1, the pending
# attachment refs must survive to turn 2 — a *separate HTTP request* served by a
# fresh Orchestrator + in-memory SessionManager (app.py builds one per request).
# The in-memory Session.metadata is therefore useless across the boundary; these
# helpers persist to the durable ``sessions.metadata`` JSONB column via
# ``AsyncSessionLocal`` + ``SessionRepository`` — the same executor→service
# idiom used by ``_save_constraint_preference`` above. Keyed off ``session_id``;
# best-effort with telemetry (invalid UUID / zero-row saves are logged, never
# raised) so the gate never fails a turn on a persistence hiccup.
# ---------------------------------------------------------------------------


def _pending_is_expired(pending: dict[str, Any], now: float) -> bool:
    """Return True when a pending confirmation payload has outlived its TTL.

    Args:
        pending: The stored payload (carries ``created_at`` + ``ttl_seconds``).
        now: Current Unix timestamp to compare against.

    Returns:
        True when ``now - created_at >= ttl_seconds`` (treats missing fields as
        expired, so a malformed record is dropped rather than replayed).
    """
    created_at = pending.get("created_at")
    ttl_seconds = pending.get("ttl_seconds")
    if created_at is None or ttl_seconds is None:
        return True
    return (now - float(created_at)) >= float(ttl_seconds)


async def _save_pending_state(
    session_id: str,
    pending: dict[str, Any],
    *,
    trace_id: str,
    save_repo_method: Callable[["SessionRepository", UUID, dict[str, Any]], Awaitable[int]],
    log_prefix: str,
) -> None:
    """Durably persist a pending-state payload via ``save_repo_method`` (FRE-749 / FRE-685).

    Shared body for the cloud-attachment-confirmation and document-continuation
    pending-state trios — they differ only in which ``SessionRepository``
    method they call and which log-event prefix they use.

    Args:
        session_id: Active session identifier (UUID string).
        pending: JSON-serializable pending-state payload.
        trace_id: Trace context identifier for telemetry correlation.
        save_repo_method: The ``SessionRepository`` save method to invoke.
        log_prefix: Event-name prefix for this pending-state kind's logs.
    """
    try:
        sid = UUID(session_id)
    except ValueError, AttributeError:
        log.warning(f"{log_prefix}_save_bad_session", trace_id=trace_id, session_id=session_id)
        return

    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.session_repository import SessionRepository

    try:
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            rows = await save_repo_method(repo, sid, pending)
        if rows == 0:
            log.warning(f"{log_prefix}_save_no_row", trace_id=trace_id, session_id=session_id)
    except Exception:
        log.exception(f"{log_prefix}_save_failed", trace_id=trace_id, session_id=session_id)


async def _load_pending_state(
    session_id: str,
    *,
    trace_id: str,
    load_repo_method: Callable[["SessionRepository", UUID], Awaitable[dict[str, Any] | None]],
    log_prefix: str,
    clear_fn: Callable[..., Awaitable[None]],
) -> dict[str, Any] | None:
    """Load a durable pending-state payload via ``load_repo_method``, applying TTL.

    Args:
        session_id: Active session identifier (UUID string).
        trace_id: Trace context identifier for telemetry correlation.
        load_repo_method: The ``SessionRepository`` load method to invoke.
        log_prefix: Event-name prefix for this pending-state kind's logs.
        clear_fn: This pending-state kind's own clear function, invoked on
            an expired record.

    Returns:
        The pending payload when present and unexpired; None otherwise. An
        expired record is cleared as a side effect before returning None.
    """
    try:
        sid = UUID(session_id)
    except ValueError, AttributeError:
        return None

    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.session_repository import SessionRepository

    try:
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            pending = await load_repo_method(repo, sid)
    except Exception:
        log.exception(f"{log_prefix}_load_failed", trace_id=trace_id, session_id=session_id)
        return None

    if pending is None:
        return None
    if _pending_is_expired(pending, time.time()):
        await clear_fn(session_id, trace_id=trace_id)
        return None
    return pending


async def _clear_pending_state(
    session_id: str,
    *,
    trace_id: str,
    clear_repo_method: Callable[["SessionRepository", UUID], Awaitable[None]],
    log_prefix: str,
) -> None:
    """Clear a durable pending-state record via ``clear_repo_method``.

    Args:
        session_id: Active session identifier (UUID string).
        trace_id: Trace context identifier for telemetry correlation.
        clear_repo_method: The ``SessionRepository`` clear method to invoke.
        log_prefix: Event-name prefix for this pending-state kind's logs.
    """
    try:
        sid = UUID(session_id)
    except ValueError, AttributeError:
        return

    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.session_repository import SessionRepository

    try:
        async with AsyncSessionLocal() as db:
            repo = SessionRepository(db)
            await clear_repo_method(repo, sid)
    except Exception:
        log.exception(f"{log_prefix}_clear_failed", trace_id=trace_id, session_id=session_id)


# ---------------------------------------------------------------------------
# Skill-provided tools revealed in the session (ADR-0156 A5.3–A5.5, FRE-1595)
#
# A skill-provided tool reaches the primary only after read_skill loads a skill that
# provides it. The reveal lasts for the session: it is added to ctx.revealed_tools at
# once and to sessions.revealed_tools next, and step_init reads that record once per
# turn. The service passes no session state to the orchestrator, so the executor reads
# and writes the record itself, as the pending-state helpers above do. Neither helper
# raises: a failed load gives an empty set, and a failed add keeps the reveal for the
# current turn only. Both log the failure.
# ---------------------------------------------------------------------------


def _session_owner(ctx: ExecutionContext) -> tuple[UUID, UUID] | None:
    """Return ``(session_id, user_id)`` of a session that has a durable record, or None."""
    if ctx.user_id is None:
        return None
    try:
        return UUID(ctx.session_id), ctx.user_id
    except ValueError, AttributeError:
        return None


def _skill_provided_names() -> frozenset[str]:
    """Return the registered tools that are skill-provided."""
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    return frozenset(
        t.name
        for t in _tool_registry.list_tools(include_worker_only=True, revealed=None)
        if t.skill_provided
    )


async def _load_revealed_tools(ctx: ExecutionContext) -> set[str]:
    """Read the session's revealed tools from ``sessions.revealed_tools``.

    A name that is no longer a registered skill-provided tool (for example after a rename)
    is dropped, with a log event.

    Args:
        ctx: The turn's execution context.

    Returns:
        The revealed tool names; empty when the session has no durable record or the read
        fails.
    """
    owner = _session_owner(ctx)
    if owner is None:
        return set()
    session_id, user_id = owner

    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.session_repository import SessionRepository

    try:
        async with AsyncSessionLocal() as db:
            names = await SessionRepository(db).load_revealed_tools(session_id, user_id)
    except Exception:
        log.exception(
            "revealed_tools_load_failed", trace_id=ctx.trace_id, session_id=ctx.session_id
        )
        return set()

    known = set(names & _skill_provided_names())
    stale = sorted(names - known)
    if stale:
        log.info(
            "revealed_tools_stale_names_ignored",
            names=stale,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
    return known


async def _load_outline_block(ctx: ExecutionContext) -> str:
    """Build the turn-context block of the outline of this conversation (FRE-2015).

    Args:
        ctx: The turn's execution context.

    Returns:
        The block, or ``""`` when the conversation has no outline or it cannot be read. A conversation
        with no outline gets an empty block, so its request is the same as before. A failure never
        stops the turn, and the log carries no item text.
    """
    owner = _session_owner(ctx)
    if owner is None:
        return ""
    from personal_agent.conversation_outline import turn_block  # noqa: PLC0415
    from personal_agent.service import session_outline  # noqa: PLC0415

    try:
        outline = await session_outline.read(*owner)
    except session_outline.NoSession:
        return ""  # a new conversation has no row yet
    except Exception as exc:  # noqa: BLE001 - the outline is an aid; a turn goes on without it
        log.warning("outline_load_failed", trace_id=ctx.trace_id, error_type=type(exc).__name__)
        return ""
    return turn_block(outline) if outline else ""


async def _load_fact_decisions(ctx: ExecutionContext) -> tuple[DecidedItem, ...]:
    """Read the decisions of the person on the facts check of this conversation (FRE-2016).

    Args:
        ctx: The turn's execution context.

    Returns:
        The decided items, or ``()`` when the check is off, the turn is a probe turn, the conversation has
        no record, or the read failed. A failed read never stops the turn, and the log carries no text.
    """
    owner = _session_owner(ctx)
    if owner is None or ctx.probe_turn or is_probe_turn() or not settings.fact_check_enabled:
        return ()
    from personal_agent.fact_check import store as fact_store  # noqa: PLC0415

    try:
        return tuple(await fact_store.decided_items(owner[1], owner[0]))
    except Exception as exc:  # noqa: BLE001 - the note is an aid; a turn goes on without it
        log.warning(
            "fact_decisions_load_failed", trace_id=ctx.trace_id, error_type=type(exc).__name__
        )
        return ()


async def _persist_revealed_tools(ctx: ExecutionContext, names: frozenset[str]) -> None:
    """Add newly revealed tools to ``sessions.revealed_tools``; log a failure, never raise.

    Args:
        ctx: The turn's execution context.
        names: The tool names to add.
    """
    owner = _session_owner(ctx)
    if owner is None:
        log.info(
            "revealed_tools_add_skipped",
            reason="no_durable_session",
            names=sorted(names),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return
    session_id, user_id = owner

    from personal_agent.service.database import AsyncSessionLocal
    from personal_agent.service.repositories.session_repository import SessionRepository

    try:
        async with AsyncSessionLocal() as db:
            rows = await SessionRepository(db).add_revealed_tools(session_id, user_id, names)
    except Exception:
        log.exception(
            "revealed_tools_add_failed",
            names=sorted(names),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return
    if rows == 0:
        log.warning(
            "revealed_tools_add_no_row",
            names=sorted(names),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )


async def _reveal_skill_tools(ctx: ExecutionContext, output: object) -> None:
    """Reveal the tools of a skill whose body ``read_skill`` returned (ADR-0156 A5.3).

    Args:
        ctx: The turn's execution context.
        output: The ``read_skill`` result payload.
    """
    if not isinstance(output, dict) or "body" not in output:
        return
    skill_name = str(output.get("skill_name", ""))
    # The primary sees every skill in its catalog (assemble_skill_catalog(None)).
    new = tools_revealed_by(skill_name) - ctx.revealed_tools
    if not new:
        return
    ctx.revealed_tools |= new
    log.info(
        "skill_tools_revealed",
        skill_name=skill_name,
        tools=sorted(new),
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
    )
    await _persist_revealed_tools(ctx, frozenset(new))


def _primary_tool_definitions(ctx: ExecutionContext) -> list[dict[str, Any]]:
    """Return the primary's tool definitions: the mode's tools plus the revealed ones.

    Per ADR-0063 §D1 (FRE-260), governance is mode-only. A skill-provided tool is listed only
    after this session revealed it (ADR-0156 A5.8, the simple form chosen by FRE-1594). It comes
    after the base tools, so a session that revealed one keeps the base array that every other
    session sends, and the prompt cache holds across them (FRE-1815).

    Args:
        ctx: The turn's execution context.

    Returns:
        The tool definitions in OpenAI function-calling format.
    """
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    from personal_agent.orchestrator.prompt_prefix import primary_tool_definitions

    return primary_tool_definitions(
        _tool_registry, ctx.mode, ctx.revealed_tools, _probe_allow_list(ctx)
    )


def _probe_allow_list(ctx: ExecutionContext) -> list[str] | None:
    """Return the probe allow-list for a probe turn, ``None`` for any other turn (FRE-1886)."""
    if not ctx.probe_turn:
        return None
    return _get_cached_governance_config().probe_tools  # type: ignore[attr-defined,no-any-return]


def _prompt_tool_names(ctx: ExecutionContext) -> tuple[str, ...]:
    """Return the tools that the turn's static prompt may name (FRE-1892).

    The list is the one of :func:`_primary_tool_definitions` without the revealed tools, so a
    reveal never changes the prompt start (ADR-0156 A5.8, FRE-1594).

    Args:
        ctx: The turn's execution context.

    Returns:
        The tool names, in registry order.
    """
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    from personal_agent.orchestrator.prompt_prefix import prompt_tool_names

    return prompt_tool_names(_tool_registry, ctx.mode, _probe_allow_list(ctx))


def _catalog_tool_names(ctx: ExecutionContext) -> frozenset[str] | None:
    """Return the tools that a probe turn can hold after a reveal, ``None`` otherwise (FRE-1900).

    The skill catalog of a probe turn lists only the skills whose tools these include.

    Args:
        ctx: The turn's execution context.

    Returns:
        The tool names for a probe turn; ``None`` for any other turn.
    """
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    from personal_agent.orchestrator.prompt_prefix import catalog_tool_names

    return catalog_tool_names(_tool_registry, ctx.mode, _probe_allow_list(ctx))


def _skill_provided_refusal(ctx: ExecutionContext, tool_name: str) -> ToolErrorDetail | None:
    """Refuse a primary call to a skill-provided tool, before the loop gate (ADR-0156 A5.5).

    Step 2: the session must have revealed the tool. Step 3: the live mode must allow it, on
    every round, so a recorded reveal never overrides a later mode change.

    Args:
        ctx: The turn's execution context.
        tool_name: The called tool.

    Returns:
        The model-facing failure, or ``None`` when the call goes on to the loop gate.
    """
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    tool_info = _tool_registry.get_tool(tool_name)
    if tool_info is None or not tool_info[0].skill_provided:
        return None
    if tool_name not in ctx.revealed_tools:
        detail = not_revealed_error(tool_name)
    else:
        refused = mode_refusal(
            tool_name,
            tool_info[0],
            get_mode_manager().get_current_mode(),
            _get_cached_governance_config(),  # type: ignore[arg-type]
        )
        if refused is None:
            return None
        detail = refused.error
    log.info(
        "skill_provided_tool_refused",
        tool_name=tool_name,
        error_code=detail.code,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
    )
    return detail


def _read_skill_refusal(
    ctx: ExecutionContext, tool_name: str, arguments: object
) -> ToolErrorDetail | None:
    """Refuse a probe turn's ``read_skill`` call for a skill outside the turn's set (FRE-1900).

    The set is the one of the turn's catalog and of its ``read_skill`` enum. The refusal reads as
    an unknown name and lists no skill, so it leaks no name that the turn does not hold. Any other
    turn serves every skill, as before.

    Args:
        ctx: The turn's execution context.
        tool_name: The called tool.
        arguments: The parsed arguments of the call.

    Returns:
        The model-facing failure, or ``None`` when the call may go on.
    """
    if tool_name != "read_skill" or not isinstance(arguments, dict):
        return None
    # Imported here: tools.read_skill imports orchestrator.skills, which runs this module's
    # package __init__, so a top-level import is a cycle when tools.read_skill loads first.
    from personal_agent.tools.read_skill import ReadSkillError  # noqa: PLC0415

    held = _catalog_tool_names(ctx)
    if held is None:
        return None
    requested = str(arguments.get("name", ""))
    if requested in skills_for_tools(held):
        return None
    log.info(
        "read_skill_refused_outside_turn_set",
        requested_name=requested[:80],
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
    )
    return ReadSkillError(
        "unknown_skill",
        f"Unknown skill '{requested[:80]}'.",
        retryable=False,
        next_action="Go on without it, or load a skill that the skill catalog lists.",
    ).detail


async def _save_pending_cloud_confirmation(
    session_id: str, pending: dict[str, Any], *, trace_id: str
) -> None:
    """Durably persist a paused turn's pending cloud-attachment confirmation."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    await _save_pending_state(
        session_id,
        pending,
        trace_id=trace_id,
        save_repo_method=SessionRepository.save_pending_confirmation,
        log_prefix="pending_cloud_confirmation",
    )


async def _load_pending_cloud_confirmation(
    session_id: str, *, trace_id: str
) -> dict[str, Any] | None:
    """Load a durable pending cloud-attachment confirmation, applying TTL."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    return await _load_pending_state(
        session_id,
        trace_id=trace_id,
        load_repo_method=SessionRepository.load_pending_confirmation,
        log_prefix="pending_cloud_confirmation",
        clear_fn=_clear_pending_cloud_confirmation,
    )


async def _clear_pending_cloud_confirmation(session_id: str, *, trace_id: str) -> None:
    """Clear the durable pending cloud-attachment confirmation for a session."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    await _clear_pending_state(
        session_id,
        trace_id=trace_id,
        clear_repo_method=SessionRepository.clear_pending_confirmation,
        log_prefix="pending_cloud_confirmation",
    )


async def _save_pending_document_continuation(
    session_id: str, pending: dict[str, Any], *, trace_id: str
) -> None:
    """Durably persist a turn's PDF page-budget continuation offer(s) (ADR-0102 §4 / FRE-685)."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    await _save_pending_state(
        session_id,
        pending,
        trace_id=trace_id,
        save_repo_method=SessionRepository.save_pending_document_continuation,
        log_prefix="pending_document_continuation",
    )


async def _load_pending_document_continuation(
    session_id: str, *, trace_id: str
) -> dict[str, Any] | None:
    """Load a durable pending PDF page-budget continuation, applying TTL (ADR-0102 §4 / FRE-685)."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    return await _load_pending_state(
        session_id,
        trace_id=trace_id,
        load_repo_method=SessionRepository.load_pending_document_continuation,
        log_prefix="pending_document_continuation",
        clear_fn=_clear_pending_document_continuation,
    )


async def _clear_pending_document_continuation(session_id: str, *, trace_id: str) -> None:
    """Clear the durable pending document-continuation record for a session."""
    from personal_agent.service.repositories.session_repository import SessionRepository

    await _clear_pending_state(
        session_id,
        trace_id=trace_id,
        clear_repo_method=SessionRepository.clear_pending_document_continuation,
        log_prefix="pending_document_continuation",
    )


async def _maybe_pause_for_constraint(
    *,
    session_id: str,
    trace_id: str,
    user_id: UUID | None,
    constraint: "ConstraintName",
    context: str,
    timeout_seconds: float | None = None,
    allow_preference: bool = True,
    ctx: "ExecutionContext | None" = None,
) -> "ConstraintDecision":
    """Pause and ask the user, or apply a stored preference (ADR-0076).

    Checks the user's standing preference first; if one is set (and not
    ``always_pause``) it is applied silently. Otherwise a ``CONSTRAINT_PAUSE``
    event is pushed over the WS transport and the executor blocks until the user
    responds, the user presses Stop, or the timeout fires.

    A momentary absence of a socket is **not** treated as a permanent one
    (FRE-928): the pause is persisted and registered even with no connection
    attached, so a client reconnecting inside the timeout is replayed the card and
    can still answer. A caller that genuinely has no client — headless, CLI — falls
    back to the safe default when the timeout expires.

    Args:
        session_id: Active session identifier.
        trace_id: Trace context identifier for telemetry correlation.
        user_id: Owning user UUID (None for headless usage).
        constraint: Constraint name (must be a key of ``CONSTRAINT_OPTIONS``).
        context: Human-readable description of the situation for the card.
        timeout_seconds: Seconds before the default option auto-applies. Defaults
            to ``settings.constraint_pause_timeout_seconds`` when omitted.
        allow_preference: When ``False``, a stored preference is neither read nor
            written for this pause — the user is always asked and no "remember"
            choice is persisted. Used for the ``attachment_cost`` (spend)
            confirmation so a remembered "always proceed" can never silently spend
            (ADR-0101 §8b / FRE-691). Defaults to ``True`` (all other constraints).
        ctx: The turn's execution context, for ADR-0142 pause accounting (FRE-1391)
            and the D4a lifetime cap (FRE-1392) — ``pause_count``,
            ``credited_pause_seconds`` and ``constraint_resolutions`` are updated
            for a genuine pause only, never for a preference bypass (which never
            waits); the pause's own ``timeout_seconds`` is also capped to the
            turn's remaining lifetime, and the turn is stopped early
            (``ctx.turn_stopped_early``) if the cap binds before or during the
            wait. ``None`` skips both — a caller with no ctx in scope.

    Returns:
        A :class:`~personal_agent.orchestrator.constraint_options.ConstraintDecision`
        — a ``str`` subclass equal to the resolved ``action_id`` (existing callers
        that pattern-match a bare string are unaffected), carrying ``.resolution``
        for callers that must route differently for a genuine decision versus a
        no-decision fallback (ADR-0122 §4).
    """
    from personal_agent.orchestrator.constraint_options import (
        ConstraintDecision,
        resolve_options_and_default,
    )
    from personal_agent.transport.agui.transport import (
        emit_constraint_resolved,
        phase_span,
        register_and_push_constraint,
    )
    from personal_agent.transport.agui.ws_endpoint import WaiterMetadata
    from personal_agent.transport.events import ConstraintPauseEvent, Phase

    if timeout_seconds is None:
        timeout_seconds = settings.constraint_pause_timeout_seconds

    # 1. Stored preference bypasses the pause entirely (telemetry-only record).
    #    Checked before resolving options so a preference hit never pays for the
    #    catalog projection a computed constraint (artifact_builder) would build.
    pref = (
        await _load_constraint_preference(
            user_id, constraint, trace_id=trace_id, session_id=session_id
        )
        if allow_preference
        else None
    )
    if pref and pref != "always_pause":
        log.info(
            "constraint_preference_applied",
            constraint=constraint,
            preferred_action=pref,
            trace_id=trace_id,
            session_id=session_id,
        )
        return ConstraintDecision(pref, "preference_applied")

    # 2. Resolve options + safe default — computed from the ADR-0121 catalog for a
    #    computed-options constraint (artifact_builder, ADR-0122 §3) rather than
    #    KeyError-ing the static registry — then register the waiter and push.
    opts, default_id = resolve_options_and_default(constraint)

    # ADR-0142 D4a (FRE-1392): a pause is bounded by the lesser of its own
    # timeout and the turn's remaining lifetime — the lifetime cap is never
    # extended, so it must win when it is the tighter bound. If the cap is
    # already reached, don't open a pause with nothing left to spend (same
    # precedent as FRE-973's existing deadline auto-decline).
    _lifetime_remaining = _turn_lifetime_remaining(ctx) if ctx is not None else None
    _effective_timeout = (
        timeout_seconds
        if _lifetime_remaining is None
        else min(timeout_seconds, max(_lifetime_remaining, 0.0))
    )
    if _effective_timeout <= 0:
        log.info(
            "constraint_lifetime_cap_already_exceeded",
            constraint=constraint,
            default_option=default_id,
            trace_id=trace_id,
            session_id=session_id,
        )
        if ctx is not None:
            _stop_turn_for_lifetime_cap(ctx)
        return ConstraintDecision(default_id, "lifetime_cap_exceeded")

    request_id = str(uuid4())
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=_effective_timeout)).isoformat()
    log.info(
        "constraint_pause_emitted",
        constraint=constraint,
        request_id=request_id,
        options=opts,
        trace_id=trace_id,
        session_id=session_id,
    )

    # ADR-0123 §1 (FRE-934): the turn is blocked on the user here, not working —
    # surface an explicit WAITING_FOR_CHOICE phase so the wait is honest and its
    # interval is excludable from the AC-2 silence clock. Only the actual pause is
    # wrapped; a stored-preference bypass returns above and never reaches this.
    _pause_started_monotonic = time.monotonic()
    async with phase_span(session_id=session_id, phase=Phase.WAITING_FOR_CHOICE, detail=constraint):
        payload = await register_and_push_constraint(
            session_id=session_id,
            request_id=request_id,
            event=ConstraintPauseEvent(
                request_id=request_id,
                session_id=session_id,
                trace_id=trace_id,
                constraint=constraint,
                context=context,
                options=opts,
                default_option=default_id,
                expires_at=expires_at,
            ),
            metadata=WaiterMetadata(
                constraint=constraint,
                options=opts,
                default_option=default_id,
                created_at=time.monotonic(),
            ),
            timeout_seconds=_effective_timeout,
        )
    _pause_duration_seconds = time.monotonic() - _pause_started_monotonic

    action_id = str(payload.get("decision", default_id))
    resolution = str(payload.get("resolution", "user_choice"))
    remember = bool(payload.get("remember", False))

    # Defensive: since FRE-928 the constraint waiter no longer returns connection_lost
    # (a disconnect leaves the waiter pending to ride its timeout), so this path is
    # unreachable via the pause transport. Kept because the resolution Literal still
    # admits it — but it is no longer "the no-WS path", which now times out instead.
    # ADR-0142 (FRE-1391): checked before pause accounting — this branch stands for an
    # immediate no-client default, not a resolved wait, so it must not be credited as
    # one if it is ever reached.
    if resolution == "connection_lost":
        log.info(
            "constraint_no_ws_default_applied",
            constraint=constraint,
            default_option=default_id,
            trace_id=trace_id,
            session_id=session_id,
        )
        return ConstraintDecision(default_id, "connection_lost")

    # ADR-0142 D4a (FRE-1392): detect a lifetime-cap preemption two ways.
    # (a) The logical signal — this wait's timeout was capped below its own
    #     timeout_seconds AND it resolved via that (shortened) timeout, rather
    #     than a genuine answer. (b) A direct clock recheck — the waiter's
    #     timeout and a landing user answer race independently
    #     (ws_endpoint.py), so a decision can arrive as "user_choice"
    #     microseconds after the cap; (a) alone would miss that. The wait was
    #     already bounded to at most _effective_timeout, so (b) only fires at
    #     (or a hair past) the cap.
    if ctx is not None and (
        (_effective_timeout < timeout_seconds and resolution == "timeout_default")
        or _turn_lifetime_remaining(ctx) <= 0
    ):
        _stop_turn_for_lifetime_cap(ctx)

    # ADR-0142 (FRE-1391): a pause happened here, whatever it resolves to — record it
    # before any further early return so accounting cannot be short-circuited. A
    # preference bypass never reaches this line (it returns above), so this is
    # pause-only by construction.
    if ctx is not None:
        # ADR-0142 D4a (FRE-1392): only the first orchestrator_creditable_pause_limit
        # pauses this turn credit their wait back to the work budget — checked
        # before incrementing so the limit is turn-wide (every constraint draws on
        # the same counter), not per-constraint. Pauses beyond it still function
        # and are still offered; their wait is simply not credited.
        if ctx.pause_count < settings.orchestrator_creditable_pause_limit:
            ctx.credited_pause_seconds += _pause_duration_seconds
        ctx.pause_count += 1
        ctx.constraint_resolutions.append(
            ConstraintResolutionRecord(constraint=constraint, action_id=action_id)
        )

    log.info(
        "constraint_decision_received",
        constraint=constraint,
        action_id=action_id,
        resolution=resolution,
        request_id=request_id,
        trace_id=trace_id,
        session_id=session_id,
    )

    await emit_constraint_resolved(
        request_id=request_id,
        session_id=session_id,
        constraint=constraint,
        action_id=action_id,
        resolution=resolution,
    )
    log.info(
        "constraint_resolved_emitted",
        constraint=constraint,
        action_id=action_id,
        resolution=resolution,
        request_id=request_id,
        trace_id=trace_id,
        session_id=session_id,
    )

    if resolution == "timeout_default":
        log.info(
            "constraint_timeout_applied",
            constraint=constraint,
            default_option=default_id,
            request_id=request_id,
            trace_id=trace_id,
            session_id=session_id,
        )

    if remember and allow_preference:
        await _save_constraint_preference(
            user_id, constraint, action_id, trace_id=trace_id, session_id=session_id
        )

    return ConstraintDecision(action_id, resolution)


def _withhold_history(ctx: "ExecutionContext", reader: str, model_key: str | None = None) -> bool:
    """Give a reader that may not see kept tool results the history of before FRE-1990.

    The service loads the history for the local model that the session binds, up to the history
    limit. A turn with an image or a PDF answers from the vision role, which can be paid. The
    compressor and a helper read the history too. Each of them gets the user text and the
    answers, cut to ``conversation_max_history_messages``, and no replayed tool exchange. With the
    switch off nothing was loaded, so nothing changes.

    Args:
        ctx: Execution context. ``messages`` and ``turn_request_index`` change when it cuts.
        reader: Who reads the history, for the log.
        model_key: The deployment key that answers. ``None`` means the reader is paid by rule
            (the compressor, whichever deployment it binds: FRE-2029 made it local, and it still
            gets the cut history, so its input stays small). A deployment that cannot be resolved
            counts as paid.

    Returns:
        True when messages were removed.
    """
    from personal_agent.config.model_loader import resolve_active_deployment  # noqa: PLC0415
    from personal_agent.orchestrator.session_history import withhold_history  # noqa: PLC0415

    if not settings.conversation_keep_tool_results:
        return False
    if model_key is not None:
        deployment = resolve_active_deployment(model_key=model_key)
        if deployment is not None and deployment.is_local:
            return False
    removed = withhold_history(
        ctx.messages, ctx.turn_request_index, settings.conversation_max_history_messages
    )
    if removed and ctx.turn_request_index is not None:
        ctx.turn_request_index -= removed
    if removed:
        log.info(
            "kept_tool_results_withheld",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            reader=reader,
            model_key=model_key,
            messages_removed=removed,
        )
    return removed > 0


def _reads_stored_results(model_key: str | None) -> bool:
    """True when the deployment of ``model_key`` is local, so it may read a stored result.

    Args:
        model_key: The deployment key that answers, or ``None``.

    Returns:
        False for a paid deployment and for one that cannot be resolved.
    """
    from personal_agent.config.model_loader import resolve_active_deployment  # noqa: PLC0415

    if model_key is None:
        return False
    deployment = resolve_active_deployment(model_key=model_key)
    return deployment is not None and deployment.is_local


def _withhold_pieces(ctx: "ExecutionContext", model_key: str | None) -> bool:
    """Take the pieces of earlier results out of the turn when the answering model is not local.

    The pieces are text of stored results (FRE-1990). Only a local model reads a stored result.
    The check runs at each request, so a turn that moves to another deployment after its first
    call (an image, a document) does not send them there.

    Args:
        ctx: Execution context. ``messages`` changes when the exchange is removed.
        model_key: The deployment key that answers this request.

    Returns:
        True when the exchange was removed.
    """
    if _reads_stored_results(model_key):
        return False
    call_id = harness_call_id("fnd", ctx.trace_id)
    kept = [
        m
        for m in ctx.messages
        if m.get("tool_call_id") != call_id
        and not any(c.get("id") == call_id for c in m.get("tool_calls") or ())
    ]
    if len(kept) == len(ctx.messages):
        return False
    ctx.messages = kept
    log.info(
        "earlier_results_withheld",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        model_key=model_key,
    )
    return True


def _evict_replayed_results(
    ctx: "ExecutionContext", target_tokens: int, trigger_tokens: int
) -> bool:
    """Replace the results of earlier turns by stubs, oldest first, one result at a time.

    Runs before the in-turn compaction. It stops at the first result after which the prompt is
    under the target, so the stubs stay as few as the size needs. The newest replayed result
    stays.

    Args:
        ctx: Execution context. ``messages`` changes in place, and ``evicted_results`` grows.
        target_tokens: The size to reach.
        trigger_tokens: The size under which no compaction is needed.

    Returns:
        True when the prompt is under the trigger now, so the compaction is not needed.
    """
    from personal_agent.orchestrator.session_history import evict_replayed_results  # noqa: PLC0415

    def _size() -> int:
        return ctx.prompt_overhead_tokens + estimate_messages_tokens(ctx.messages)

    done = evict_replayed_results(
        ctx.messages, ctx.turn_request_index, fits=lambda: _size() < target_tokens
    )
    if not done:
        return False
    ctx.evicted_results.extend(mark for mark in done if mark not in ctx.evicted_results)
    log.info(
        "replayed_tool_results_evicted",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        # Not ``results``: agent-logs maps that name as an object (FRE-2032).
        evicted_result_count=len(done),
        estimated_prompt_tokens=_size(),
        trigger_tokens=trigger_tokens,
    )
    return _size() < trigger_tokens


def _record_retained_calls(
    ctx: "ExecutionContext",
    tool_calls: list[dict[str, Any]],
    raw_contents: dict[str, str],
    registry: ToolRegistry,
) -> None:
    """Note the calls of one round whose results a later turn may read (FRE-1990).

    A call is kept when its tool declares ``result_retention="session"`` (``read`` only for a
    ``/workspace`` path), the tool layer ran it, and its arguments are a JSON object. A call that
    the gate blocked or that failed before dispatch has no raw result here and is left out.

    Args:
        ctx: Execution context. ``turn_tool_rounds`` gets one list for the round.
        tool_calls: The tool calls of the assistant message.
        raw_contents: The result of each dispatched call, by call id, as the tool layer returned it.
        registry: The registry that holds the tool definitions.
    """
    from personal_agent.orchestrator.session_history import (  # noqa: PLC0415
        RetainedCall,
        is_retained,
    )

    kept: list[RetainedCall] = []
    for tool_call in tool_calls:
        content = raw_contents.get(tool_call.get("id", ""))
        function = tool_call.get("function", {})
        name = function.get("name", "")
        if content is None or not name:
            continue
        try:
            arguments = json.loads(function.get("arguments", "{}"))
        except json.JSONDecodeError:
            continue
        found = registry.get_tool(name)
        definition = found[0] if found else None
        if not isinstance(arguments, dict):
            continue
        if not is_retained(definition, name, arguments):
            # A read tool whose result is not kept leaves the call and one line (FRE-1990). The
            # arguments of a tool that writes are never stored.
            if definition is not None and definition.category == "read_only":
                kept.append(
                    RetainedCall(
                        name=name,
                        arguments=arguments,
                        content="",
                        call_id=str(tool_call.get("id", "")),
                        kept=False,
                    )
                )
            continue
        kept.append(
            RetainedCall(
                name=name,
                arguments=arguments,
                content=content,
                call_id=str(tool_call.get("id", "")),
            )
        )
    if kept:
        ctx.turn_tool_rounds.append(kept)


def _build_assistant_tool_calls(
    response_tool_calls: list[Any],
    turn_id: int,
) -> list[dict[str, Any]]:
    """Build the OpenAI-format ``tool_calls`` list for an assistant message.

    Prefixes the server-provided ``id`` with the request-local ``turn_id`` so
    ids are unique across turns within a single request. Server-side parsers
    (e.g. ``tool_call_parser="qwen3"``) typically regenerate ids starting
    from ``call_0`` on each turn; without a per-turn prefix those ids collide
    across rounds and the history sanitiser drops the resulting tool results
    as orphaned, which traps the agent in an unrecoverable re-discovery loop.

    Args:
        response_tool_calls: ToolCall objects from ``LLMResponse["tool_calls"]``.
        turn_id: Monotonically increasing counter for this request — typically
            ``ctx.tool_iteration_count`` taken at assistant-build time.

    Returns:
        List of OpenAI-format tool_call dicts (``id``, ``type``, ``function``,
        ``index``) suitable for assignment to ``assistant_message["tool_calls"]``.
    """
    return [
        {
            "id": f"call_t{turn_id}_{idx}_{tc['id']}" if tc.get("id") else f"call_t{turn_id}_{idx}",
            "type": "function",
            "function": {"name": tc["name"], "arguments": tc["arguments"]},
            "index": idx,  # Required by MLX backend per OpenAI API spec
        }
        for idx, tc in enumerate(response_tool_calls)
    ]


def _gate_blocked_result(
    tool_call_id: str,
    tool_name: str,
    gate_result: GateResult,
    *,
    trace_id: str,
) -> dict[str, Any]:
    """Formats a tool result dict for gate-blocked calls.

    Args:
        tool_call_id: The tool call ID from the LLM response.
        tool_name: The name of the blocked tool.
        gate_result: The GateResult that triggered the block.
        trace_id: Request trace identifier.

    Returns:
        A tool result dict suitable for appending to ctx.messages.
    """
    hints: dict[GateDecision, str] = {
        GateDecision.BLOCK_IDENTITY: (
            "Already retrieved these results. Use the previous tool output to answer."
        ),
        GateDecision.BLOCK_OUTPUT: (
            "Retrieved the same result before. Use the previous tool output to answer."
        ),
        GateDecision.BLOCK_CONSECUTIVE: (
            f"Do not call {tool_name} again in this turn. Read its last errors, use another "
            "tool, or tell the user what failed."
        ),
    }
    hint = hints.get(gate_result.decision, "Tool call blocked by loop gate.")
    message = f"{tool_name} was not run: the loop gate blocked it ({gate_result.decision.value})."
    if gate_result.decision == GateDecision.BLOCK_CONSECUTIVE:
        # FRE-1956: what was refused, why, and that the rest still works.
        message = (
            f"{tool_name} was refused by the loop guard ({gate_result.decision.value}). "
            f"The last {gate_result.consecutive_failures} calls in a row failed, "
            f"and that is the limit. {tool_name} stays refused for the rest of this turn. "
            "Other tools still work."
        )
    return {
        "tool_call_id": tool_call_id,
        "role": "tool",
        "name": tool_name,
        "content": undispatched_failure(
            tool_name,
            dispatch_error(
                "loop_blocked",
                message,
                retryable=False,
                next_action=hint,
            ),
            trace_id=trace_id,
        ),
    }


def _capture_view(
    tool_name: str, arguments: Any, output: Any, error: str | None
) -> tuple[Any, Any, str | None]:
    """Return what the turn capture holds of one tool call (FRE-2004).

    The capture is written to Postgres and indexed in Elasticsearch, and its text is searchable. A
    tool with a private parameter, such as the two outline tools, carries the words of a person in
    its arguments and in its result. For such a tool the capture holds each private argument as a
    mask (type and length), the result as a mask, and an error text without the private values.
    Name, status and latency stay. The model reads ``content`` of the tool message, not this copy,
    so it still gets the full result. ``ctx.tool_results`` has no other reader that needs the text:
    the fallback reply uses name, status and error, and the provenance step reads the argument of a
    tool that declares a referent parameter (the outline tools declare none).

    Args:
        tool_name: The tool that was called.
        arguments: The parsed arguments, or the raw argument text when parsing failed.
        output: The result of the tool layer, or ``None``.
        error: The error text, or ``None``.

    Returns:
        ``(arguments, output, error)`` as the capture holds them. A tool with no private parameter
        keeps all three as they are.
    """
    registered = (_tool_registry or get_default_registry()).get_tool(tool_name)
    names = private_names(registered[0]) if registered is not None else frozenset[str]()
    if not names:
        return arguments, output, error
    if isinstance(arguments, Mapping):
        if error:
            error = scrub_text(error, arguments, names)
        arguments = mask_arguments(arguments, names)
    else:
        arguments = mask_value(arguments)
    return arguments, None if output is None else mask_value(output), error


def _record_undispatched_invocation(
    ctx: ExecutionContext,
    *,
    tool_name: str,
    arguments: dict[str, Any] | str,
    error: str,
) -> None:
    """Record a tool invocation that never reached dispatch (ADR-0124 AC-8, FRE-947).

    Three paths abandon a tool call before it is dispatched — malformed argument
    JSON, a loop-gate block, and an exception escaping the dispatcher. Each already
    appends a hint to the *transcript* so the model can recover, but before FRE-947
    none of them touched ``ctx.tool_results``, which is what
    ``TaskCapture.tool_results`` is built from. A blocked or malformed invocation
    was therefore invisible to the capture, and to everything reading it.

    ADR-0124 AC-8 requires the summariser's prompt to carry **every** tool
    invocation with its name, arguments, status and error. An invocation the
    capture never recorded cannot be recovered later, so it is recorded here.

    The one behavioural consumer of ``ctx.tool_results`` is
    :func:`_fallback_reply_from_tool_results`, which renders these as
    ``- <tool>: failed (<error>)`` — correct under its existing contract, and
    strictly better than the previous silence.

    Args:
        ctx: Execution context whose ``tool_results`` list is appended to.
        tool_name: The tool that was invoked.
        arguments: Parsed arguments, or the raw argument string when parsing is
            what failed.
        error: Why the invocation never ran.
    """
    captured_arguments, _, captured_error = _capture_view(tool_name, arguments, None, error)
    ctx.tool_results.append(
        {
            "tool_name": tool_name,
            "success": False,
            "output": None,
            "error": captured_error,
            "latency_ms": 0.0,
            "arguments": captured_arguments,
        }
    )


# Entity type keywords for recall intent (ADR-0025) — map words to graph entity_type.
# Values are the ADR-0109 V2 10-type taxonomy (FRE-794); location/person/organization are
# stable across V1->V2, the rest were remapped from the retired Technology/Topic/Concept.
_ENTITY_TYPE_KEYWORDS: dict[str, str] = {
    "location": "Location",
    "locations": "Location",
    "place": "Location",
    "places": "Location",
    "city": "Location",
    "cities": "Location",
    "country": "Location",
    "countries": "Location",
    "person": "Person",
    "people": "Person",
    "someone": "Person",
    "organization": "Organization",
    "org": "Organization",
    "company": "Organization",
    "companies": "Organization",
    "tool": "TechnicalArtifact",
    "tools": "TechnicalArtifact",
    "technology": "TechnicalArtifact",
    "topic": "DomainOrTopic",
    "topics": "DomainOrTopic",
    "concept": "MethodOrConcept",
    "concepts": "MethodOrConcept",
    "phenomenon": "Phenomenon",
    "phenomena": "Phenomenon",
    "quantity": "QuantityMeasure",
    "quantities": "QuantityMeasure",
    "measurement": "QuantityMeasure",
    "measurements": "QuantityMeasure",
}


def _extract_entity_type_hints(user_message: str) -> list[str]:
    """Map words in the query to entity_type values (ADR-0025).

    e.g. "What Greek locations" -> ["Location"]
         "What tools have I used" -> ["TechnicalArtifact"]
         "What have I discussed" -> []
    """
    words = (user_message or "").lower().split()
    types: set[str] = set()
    for w in words:
        clean = w.strip('",.:;!?')
        if clean in _ENTITY_TYPE_KEYWORDS:
            types.add(_ENTITY_TYPE_KEYWORDS[clean])
    return list(types)


def _format_broad_recall(broad: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert query_memory_broad result to memory_context format (ADR-0025).

    The list is injected into the system prompt; keep it concise.
    """
    items: list[dict[str, Any]] = []
    for e in broad.get("entities", []):
        items.append(
            {
                "type": "entity",
                "name": e.get("name", ""),
                "entity_type": e.get("type", ""),
                "mentions": e.get("mentions", 0),
                "description": e.get("description") or "",
                "first_seen": e.get("first_seen"),
                "last_seen": e.get("last_seen"),
            }
        )
    for s in broad.get("sessions", []):
        items.append(
            {
                "type": "session",
                "session_id": s.get("session_id", ""),
                "dominant_entities": s.get("dominant_entities") or [],
                "turn_count": s.get("turn_count", 0),
            }
        )
    return items


# Global tool registry instance (initialized on first use)
_tool_registry: ToolRegistry | None = None
_tool_execution_layer: ToolExecutionLayer | None = None

if TYPE_CHECKING:  # pragma: no cover
    from personal_agent.config.model_loader import ActiveDeployment
    from personal_agent.error_classification import ClassifiedError
    from personal_agent.fact_check.conversation_note import DecidedItem
    from personal_agent.grounding.entailment import ModelEntailmentJudge
    from personal_agent.llm_client.litellm_client import LiteLLMClient
    from personal_agent.llm_client.models import ToolCallingStrategy
    from personal_agent.llm_client.types import LLMResponse
    from personal_agent.memory.service import MemoryService
    from personal_agent.orchestrator.cache_reset_scheduler import ResetDecision
    from personal_agent.orchestrator.constraint_options import ConstraintDecision
    from personal_agent.orchestrator.expansion_controller import ExpansionResult
    from personal_agent.orchestrator.sub_agent_types import SubAgentResult
    from personal_agent.service.repositories.session_repository import SessionRepository
    from personal_agent.transport.events import ConstraintName
    from personal_agent.transport.turn_summary import TurnNote


def _normalize_no_think_suffix(suffix: str) -> str:
    """Normalize the no-think suffix to a single token-like string.

    Args:
        suffix: Raw configured suffix (e.g., "/no_think" or " /no_think").

    Returns:
        Normalized suffix string, without trailing whitespace.
    """
    return suffix.strip()


def _validate_and_fix_conversation_roles(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate conversation role alternation and fix if needed for strict models like Mistral.

    Mistral models require:
    - Optional system message at position 0
    - After system (or from start), strict user/assistant alternation
    - Tool messages don't break alternation

    The OpenAI tool-calling pattern is::

        user → assistant{tool_calls} → tool → tool → … → assistant{tool_calls or content} → …

    Two assistants separated by tool messages are a *valid* multi-turn tool flow,
    not a duplicate. Merging them would drop the second assistant's
    ``tool_calls`` (the bug we hit when the agent looped re-calling tools because
    each turn lost the prior turn's tool_calls). Only merge when the immediate
    prior user/assistant message is the same role with NO tool messages between.

    This function:
    1. Preserves system message at start
    2. Ensures user/assistant alternation when truly consecutive
    3. Merges true duplicates (no intervening tools), preserving any tool_calls
    4. Preserves tool messages

    **Pure (FRE-1489).** This is request shaping: it returns a new list and never
    mutates an input message. The merge branch builds a merged copy rather than writing
    into the message it merges onto, because the returned list shares the caller's dicts
    and the caller's list is the turn's own history. Mutating there made the merge
    cumulative across a tool loop — one more copy of the merged message per iteration —
    which breaks ADR-0081 D2's byte-identical replay and with it local KV reuse.

    Args:
        messages: Original message list. Not mutated.

    Returns:
        Fixed message list with proper alternation.
    """
    if not messages:
        return messages

    fixed: list[dict[str, Any]] = []
    system_msg: dict[str, Any] | None = None

    # First pass: extract system message and build alternating sequence
    for msg in messages:
        role = msg.get("role")

        # Extract system message (only first one, keep at position 0)
        if role == "system":
            if system_msg is None:
                system_msg = msg
            continue

        # Tool messages: preserve them but don't affect alternation
        if role == "tool":
            fixed.append(msg)
            continue

        # For user/assistant: detect *true* consecutive duplicates.
        # A true duplicate is a same-role message immediately preceded by
        # another same-role user/assistant in `fixed` with no tool messages
        # between them. Tool messages reset the duplicate detector — that's
        # the valid OpenAI tool flow, not a duplicate.
        if role in ("user", "assistant"):
            # Walk fixed in reverse, skip tool messages, find the first
            # user/assistant. If it has the same role AND no tool sat
            # between, treat as a real duplicate.
            prior_idx: int | None = None
            saw_tool_between = False
            for i in range(len(fixed) - 1, -1, -1):
                prior_role = fixed[i].get("role")
                if prior_role == "tool":
                    saw_tool_between = True
                    continue
                if prior_role in ("user", "assistant"):
                    prior_idx = i
                    break

            is_true_duplicate = (
                prior_idx is not None
                and not saw_tool_between
                and fixed[prior_idx].get("role") == role
            )

            if is_true_duplicate:
                # Merge content into the prior message AND preserve tool_calls
                # if the incoming message had any (otherwise we silently
                # disarm a tool round, which is the failure we just fixed).
                assert prior_idx is not None  # narrowed by is_true_duplicate
                prior = fixed[prior_idx]
                old_content = prior.get("content", "")
                new_content = msg.get("content", "")
                # FRE-1489: merge into a COPY. Writing through `prior` reached the
                # caller's own message, because `fixed` holds the caller's dicts and
                # `request_messages` IS `ctx.messages` on the default configuration
                # (llm_append_no_think_to_tool_prompts=False; a heavy turn's new outer
                # list copies no inner dict either). A HYBRID turn therefore re-merged
                # its synthesis message — with the whole ADR-0081 volatile block inlined
                # into it — into the user's own turn on every tool-loop iteration,
                # appending another copy each time. That rewrites a message the previous
                # call already sent, which is exactly the mid-sequence change the local
                # backend cannot reuse a cache across (ADR-0081 D2), and it is the
                # interaction D2 point 2 warned an adjacent user message would cause.
                merged: dict[str, Any] = {**prior}
                # Block-aware merge (ADR-0101 §2, FRE-664): string-interpolating a
                # block list would corrupt it (embeds its Python repr). merge_content
                # concatenates blocks in order instead when either side is a list.
                merged["content"] = merge_content(old_content, new_content)
                # Preserve incoming tool_calls — concatenate when both sides have them.
                incoming_tool_calls = msg.get("tool_calls") or []
                if incoming_tool_calls:
                    existing_tool_calls = prior.get("tool_calls") or []
                    # A new list, never an append to the caller's own.
                    merged["tool_calls"] = list(existing_tool_calls) + list(incoming_tool_calls)
                fixed[prior_idx] = merged
                log.warning(
                    "conversation_role_duplicate_merged",
                    role=role,
                    message_chars=len(str(new_content)),
                    preserved_tool_calls=len(incoming_tool_calls),
                )
            else:
                fixed.append(msg)

    # Rebuild with system at start
    result: list[dict[str, Any]] = []
    if system_msg:
        result.append(system_msg)
    result.extend(fixed)

    # Final validation: only flag as a fault when two same-role user/assistant
    # messages are immediately adjacent with no tool message between them. Tool
    # messages between same-role assistants are the valid OpenAI tool-call
    # pattern (assistant{tool_calls} → tool → assistant{synthesis}).
    saw_tool_between = False
    prev_user_or_asst: str | None = None
    for i, msg in enumerate(result):
        role = msg.get("role")
        if role == "system":
            continue
        if role == "tool":
            saw_tool_between = True
            continue
        if role in ("user", "assistant"):
            if role == prev_user_or_asst and not saw_tool_between:
                log.error(
                    "conversation_role_alternation_failed",
                    position=i,
                    role=role,
                    message="Failed to fix conversation alternation - consecutive same roles remain",
                )
            prev_user_or_asst = role
            saw_tool_between = False

    return result


def _no_think_applies() -> bool:
    """Whether the ``/no_think`` suffix should be injected for the active model.

    ``/no_think`` is a Qwen control token (FRE-417); it is meaningless noise for
    non-Qwen models such as cloud Sonnet, where it just pollutes the prompt.
    Gate injection to the active primary model being a Qwen model. Defaults to
    ``True`` when the model can't be resolved (preserves prior behaviour).

    Returns:
        True when the active primary model is a Qwen-family model.
    """
    try:
        from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

        _, model_def = resolve_role_target("primary", model_key=get_current_selection("primary"))
        if model_def is not None:
            return "qwen" in model_def.id.lower()
    except Exception:
        log.debug("no_think_applies_resolve_failed")
    return True


def _append_no_think_to_last_user_message(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append the configured no-think suffix to the last user message.

    This is used for tool-request prompts where the last message is typically the user request.
    The original message list is not mutated.
    """
    suffix = _normalize_no_think_suffix(settings.llm_no_think_suffix)
    if not settings.llm_append_no_think_to_tool_prompts or not suffix or not _no_think_applies():
        return messages

    out = deepcopy(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") != "user":
            continue
        content = out[i].get("content")
        if not isinstance(content, str):
            # Block-list content (e.g. an image attachment, ADR-0101 §2) — do not
            # stringify it, and do not fall through to an OLDER user message
            # either (that would misapply the suffix to an unrelated turn).
            return out
        trimmed = content.rstrip()
        if trimmed.endswith(suffix):
            return out
        # Append /no_think on a new line to clearly separate it from user query
        # This prevents models from misinterpreting it as a directory path
        out[i]["content"] = f"{trimmed}\n{suffix}"
        return out
    return out


_TURN_CONTEXT_OPEN = "<turn_context>"
_TURN_CONTEXT_CLOSE = "</turn_context>"


def _deliver_note(ctx: ExecutionContext, note: str) -> None:
    """Add a harness note to the turn and remember which tool result carries it (FRE-1990)."""
    call_id = deliver_mid_turn_note(ctx.messages, note)
    if call_id:
        ctx.noted_call_ids.add(call_id)


def build_wire_messages(
    messages: list[dict[str, Any]],
    system_prompt: str | None,
    trace_id: str,
) -> list[dict[str, Any]]:
    """Return the provider-neutral message list the LLM clients will dispatch.

    Both clients perform this identical pre-flight before serializing a request —
    prepend the system prompt, then sanitise (``llm_client/client.py`` and
    ``llm_client/litellm_client.py``). It is not cosmetic: ``sanitise_messages`` strips
    ``<tool_code>`` blocks, drops orphaned tool messages, can truncate the history, and
    can append a synthetic continuation. A turn-evidence record built from the
    pre-client pair could therefore describe messages that never reached the provider.

    Provider-specific decoration downstream of this (the Anthropic ``cache_control``
    copy) is additive metadata and never removes content, so this form is the correct
    basis for the evidence record and the record does not vary by provider.

    Args:
        messages: The message list the executor hands to ``respond()``.
        system_prompt: The system prompt for the same call.
        trace_id: Trace identifier, for the sanitiser's logging.

    Returns:
        The wire-form message list, system message included.
    """
    from personal_agent.llm_client.history_sanitiser import sanitise_messages  # noqa: PLC0415

    wire = list(messages)
    if system_prompt:
        wire.insert(0, {"role": "system", "content": system_prompt})
    # emit_telemetry=False: this is an observation of the wire form, not a dispatch.
    # The real call sanitises again inside the client, and ``history_sanitised`` is
    # documented as counting real-world occurrence rates — double-emitting would
    # inflate that series on exactly the turns that reach the admission point.
    return sanitise_messages(wire, trace_id=trace_id, emit_telemetry=False)[0]


def _rendered_candidate_positions(ctx: ExecutionContext) -> tuple[int, ...] | None:
    """Indices into ``ctx.recall_candidates`` of the candidates the memory renderer emitted.

    The offered candidates are the first ``len(ctx.memory_context)`` of
    ``ctx.recall_candidates``, built from that list in its order; the producer-discarded
    ones follow. So an item's index in the memory context is its candidate's index, and the
    renderer's selection (:func:`_select_renderable_memory`, the one the renderer uses)
    names the candidates that rendered. That holds on every path that builds the
    candidates, but it is an alignment the types do not enforce, so it is checked here
    against the identities. When it does not hold, no position is reported and the caller
    falls back to matching by identity (FRE-1014).

    Args:
        ctx: Execution context after the memory section was rendered.

    Returns:
        The positions, or None when the candidates do not line up with the memory context.
    """
    items = ctx.memory_context or []
    candidates = ctx.recall_candidates
    aligned = len(candidates) >= len(items) and all(
        candidates[index].pre_drop_reason is None
        and (candidates[index].kind, candidates[index].identity) == memory_item_identity(item)
        for index, item in enumerate(items)
    )
    if not aligned:
        log.warning(
            "recall_candidates_misaligned_with_memory_context",
            trace_id=ctx.trace_id,
            candidate_count=len(candidates),
            memory_item_count=len(items),
        )
        return None
    return tuple(selected.position for selected in _select_renderable_memory(items))


def _record_turn_evidence(
    ctx: ExecutionContext,
    *,
    system_prompt: str,
    request_messages: list[dict[str, Any]],
    rendered_memory_ids: tuple[str, ...],
    inline_outcome: InlineOutcome,
    skill_body_names: tuple[str, ...],
    prompt_component_ids: tuple[str, ...] = (),
) -> None:
    """Build and store this turn's evidence record (ADR-0125 D3 items 5 and 6).

    Best-effort: a failure here must never break the turn, but it is logged rather than
    swallowed, because a silently missing record is exactly the ambiguity the evidence
    contract exists to remove — and ``TaskCapture`` will mark it ``not_recorded``.

    Args:
        ctx: Execution context. ``ctx.turn_evidence`` is set on success.
        system_prompt: System prompt for this call.
        request_messages: Message list handed to the client for this call.
        rendered_memory_ids: Identities the memory renderer actually emitted.
        inline_outcome: What the volatile-block inliner did.
        skill_body_names: Names of the skill bodies loaded into the prompt.
        prompt_component_ids: Components spliced into this call, in assembly order.
    """
    try:
        gw_context = ctx.gateway_output.context if ctx.gateway_output is not None else None
        ctx.turn_evidence = build_turn_evidence(
            candidates=ctx.recall_candidates,
            memory_context_present=bool(ctx.memory_context),
            rendered_identities=rendered_memory_ids,
            # FRE-1014: which candidates rendered, by position; identity cannot say.
            rendered_positions=_rendered_candidate_positions(ctx) if rendered_memory_ids else (),
            inline_outcome=inline_outcome,
            wire_messages=build_wire_messages(request_messages, system_prompt, ctx.trace_id),
            system_prompt=system_prompt,
            user_message=ctx.user_message,
            # FRE-1360: memory rides its own tool result, so it is admitted on that
            # result reaching the wire, not on the fence.
            memory_result_call_id=ctx.memory_result_call_id,
            skill_bodies=skill_body_names,
            call_index=0,
            # FRE-1060: read from the assembler, never assumed here. The gateway path
            # reports its producers' discards, so its records name the population; the
            # legacy in-executor recall paths below do not, and their records must keep
            # saying so rather than inheriting a claim they cannot support.
            candidate_population=(
                gw_context.candidate_population
                if gw_context is not None
                else CandidatePopulation.POST_SELECTION
            ),
            # FRE-1150: what the prompt actually carried, and the identity it asserted.
            # Both read from the same values the model was given, never re-derived.
            prompt_component_ids=prompt_component_ids,
            operator_identity=ctx.operator_name or None,
            operator_assertion=ctx.operator_assertion or None,
            # ADR-0148 D1/D2 (FRE-1478): the rendered state, and the cause the rendered
            # vocabulary collapses — an arm failure and an unwired turn both render
            # "unavailable" and must not read back as the same cause here. Checked in
            # the same precedence order `MemoryStatusReport.status` composes in: a
            # recall-stage cause names an UNAVAILABLE turn, a render-stage cause names a
            # WITHHELD-by-renderer turn, and the budget flag names a WITHHELD-by-budget
            # one when neither of the others fired.
            memory_state=ctx.memory_status.status.value,
            memory_state_cause=(
                ctx.memory_status.recall.cause
                or ctx.memory_status.render.cause
                or (
                    "budget_dropped_recall_items"
                    if ctx.memory_status.budget_dropped_recall_items
                    else None
                )
            ),
        )
    except Exception:
        log.exception(
            "turn_evidence_build_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )

    # ADR-0138 D2 item 1 (FRE-1280): the memory half of the source registry, resolved
    # from the record just built so admission is decided once for both surfaces.
    _register_admitted_memory_sources(ctx)


def _register_admitted_memory_sources(ctx: ExecutionContext) -> None:
    """Register the memory items this turn actually admitted (ADR-0138 D2 item 1).

    Reads admission from ``ctx.turn_evidence`` — the ADR-0125 record built moments earlier
    at the same admission point — rather than forming a second opinion about what reached
    the model. An item the evidence record says was dropped is not a source the turn can
    cite, and two surfaces disagreeing about that is exactly the ambiguity ADR-0125 exists
    to remove.

    Best-effort: a registry that fails to populate must never break the turn.

    Args:
        ctx: Execution context. Requires ``ctx.source_registry`` and ``ctx.turn_evidence``.
    """
    registry = ctx.source_registry
    if registry is None or ctx.turn_evidence is None or not ctx.memory_context:
        return

    admitted = set(ctx.turn_evidence.assembled_context.memory_identities)
    if not admitted:
        return

    try:
        for item in ctx.memory_context:
            if not isinstance(item, Mapping):
                continue
            _, identity = memory_item_identity(item)
            if identity in admitted:
                registry.register_memory_item(item)
    except Exception:
        log.exception(
            "source_registry_memory_registration_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )


def _register_tool_source(
    ctx: ExecutionContext,
    *,
    tool_name: str,
    arguments: Mapping[str, object],
    content: str,
    success: bool,
) -> str | None:
    """Offer one tool result to this turn's source registry (ADR-0138 D2).

    The registry decides admissibility; this only carries the call across. The arguments
    matter as much as the content — D2 admits a tool result only to the extent it is not
    the model's own arguments returning.

    Best-effort, for the same reason as the memory half: an unregistered source costs a
    citation, an exception here would cost the turn.

    Args:
        ctx: Execution context.
        tool_name: The tool that ran.
        arguments: The model's own arguments to the call.
        content: The result as recorded for the model.
        success: Whether the call succeeded.

    Returns:
        The registered source's identifier (ADR-0138 D3(a), FRE-1296), so the caller
        can splice it into the content the model reads. None when nothing was
        admissible or no registry is attached to this turn.
    """
    registry = ctx.source_registry
    if registry is None:
        return None

    try:
        registration = registry.register_tool_result(
            tool_name=tool_name,
            arguments=arguments,
            content=content,
            success=success,
        )
    except Exception:
        log.exception(
            "source_registry_tool_registration_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tool_name=tool_name,
        )
        return None

    if registration.source is None:
        log.debug(
            "source_registry_tool_inadmissible",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tool_name=tool_name,
            admissibility=registration.admissibility.value,
            reason=registration.reason,
        )
        return None

    return registration.source.identifier


def _with_citation_marker(content: str, identifier: str) -> str:
    """Splice a citation marker into tool content the model is about to read.

    JSON object content gets the marker as a top-level field — the same shape the
    ``_gate_warning`` advisory injection already uses a few lines above this
    function's call site — so a structured result stays valid JSON rather than
    gaining trailing prose after its closing brace. Anything else (plain text, a
    JSON array, an unparseable string) gets the marker appended as text.

    Args:
        content: The tool result as the executor recorded it.
        identifier: This result's registered source identifier (ADR-0138 D3(a)).

    Returns:
        ``content`` with the ``[S{n}@{digest}]`` marker spliced in.
    """
    marker = f"[{identifier}]"
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError, TypeError, ValueError:
        parsed = None
    if isinstance(parsed, dict):
        parsed["_citation"] = marker
        return render_json(parsed)
    return f"{content}\n\n{marker}" if content else marker


def _with_entry_sources(
    ctx: ExecutionContext,
    *,
    tool_name: str,
    arguments: Mapping[str, object],
    content: str,
    call_identifier: str,
) -> str:
    """Give each result entry its own source and marker, then place the call's (FRE-1662).

    A ``web_search`` call registers as one source with no referent, so a citation of it
    renders no link. Each entry with a ``url`` now registers too, and its marker goes inside
    the entry, beside the snippet the model reads. When an entry carries a marker, the call's
    marker goes only on the objects no entry covers (the tool's ``ENTRY_SOURCE_TOOLS`` keys;
    ``web_search`` has none since FRE-1770). So a result
    fact has one marker to copy: its entry's.

    Each entry is marked as soon as it registers. A failure part way through keeps the
    markers already written, because their sources are already admitted and a source the
    model cannot see would still count as citable (ADR-0139 D1). Best-effort, like
    :func:`_register_tool_source`.

    Args:
        ctx: Execution context.
        tool_name: The tool that ran.
        arguments: The model's own arguments to the call.
        content: The tool result as recorded for the model.
        call_identifier: The identifier the call itself registered under.

    Returns:
        The content with the markers spliced in. It is the result of
        :func:`_with_citation_marker` when the tool registers no entries, the content is not
        a JSON object, or no entry registered.
    """
    registry = ctx.source_registry
    call_keys = ENTRY_SOURCE_TOOLS.get(tool_name)
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError, TypeError, ValueError:
        parsed = None
    if registry is None or call_keys is None or not isinstance(parsed, dict):
        return _with_citation_marker(content, call_identifier)

    marked = 0
    try:
        for entry in url_entries(parsed):
            registration = registry.register_result_entry(
                tool_name=tool_name, arguments=arguments, entry=entry
            )
            if registration.source is not None:
                entry["_citation"] = f"[{registration.source.identifier}]"
                marked += 1
    except Exception:
        log.exception(
            "source_registry_entry_registration_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tool_name=tool_name,
        )
    if not marked:
        return _with_citation_marker(content, call_identifier)

    for key in call_keys:
        items = parsed.get(key)
        for item in items if isinstance(items, list) else ():
            # setdefault: an object that is also an entry keeps its own, admitted marker.
            if isinstance(item, dict):
                item.setdefault("_citation", f"[{call_identifier}]")
    return render_json(parsed)


def _entailment_judge() -> "ModelEntailmentJudge":
    """Build the D3(d) judge, bound to its own role and its own timeout.

    Returns:
        The judge. The timeout is the latency budget: it is the actual bound on what this
        can add to a turn, since the measurement taken afterwards cannot shorten a call
        that already ran long.
    """
    from personal_agent.grounding.entailment import ModelEntailmentJudge  # noqa: PLC0415
    from personal_agent.llm_client.factory import get_llm_client  # noqa: PLC0415

    return ModelEntailmentJudge(
        get_llm_client(role_name=ModelRole.ENTAILMENT.value),
        timeout_s=settings.grounding_entailment_latency_budget_ms / 1000,
        max_excerpt_chars=settings.grounding_entailment_max_excerpt_chars,
    )


async def _apply_inline_entailment(
    ctx: ExecutionContext, verification: TurnVerification, trace_ctx: TraceContext
) -> TurnVerification:
    """Settle D3(d)'s escalated class, if this turn has one (FRE-1286).

    Args:
        ctx: Execution context, carrying the cumulative check count.
        verification: What the deterministic gates decided.
        trace_ctx: The turn's trace context.

    Returns:
        The verification, unchanged when nothing escalated — which is the common turn, and
        which is why the judge is built lazily rather than per call.
    """
    registry = ctx.source_registry
    if registry is None or not verification.awaits_judge:
        # A None registry cannot reach here — ``_verify_grounding`` returns ``unavailable``
        # before verifying — so this narrows rather than handles. Written as a guard rather
        # than an ``assert`` or a type: ignore because the escalated spans would otherwise
        # resolve their sources against nothing, and silently failing them closed is a
        # refusal built on our own bug.
        return verification

    settled = await apply_entailment(
        verification,
        registry,
        _entailment_judge(),
        max_checks=settings.grounding_entailment_max_inline_checks,
        budget_ms=settings.grounding_entailment_latency_budget_ms,
        checks_already_used=ctx.grounding_entailment_checks,
        max_partial_miss_checks=settings.grounding_entailment_max_partial_miss_checks,
        partial_miss_checks_already_used=ctx.grounding_partial_miss_checks,
        trace_ctx=trace_ctx,
    )
    # Two counters, so neither class can spend the other's cap across D4 attempts (FRE-1508).
    ctx.grounding_entailment_checks += settled.entailment_checks - settled.partial_miss_checks
    ctx.grounding_partial_miss_checks += settled.partial_miss_checks
    return settled


def _schedule_offline_entailment(
    ctx: ExecutionContext, verification: TurnVerification, trace_ctx: TraceContext
) -> None:
    """Hand this turn's sampled spans to the offline arm (ADR-0087, FRE-1286).

    Called on the **delivery** branch only. D4's retry branch returns to ``LLM_CALL``
    before this point, so a turn that retried is sampled once, against its final reply,
    rather than once per generation.

    Args:
        ctx: Execution context, for the registry and the answering model.
        verification: What the inline checks decided.
        trace_ctx: The turn's trace context.
    """
    from personal_agent.captains_log.background import run_in_background  # noqa: PLC0415
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
    from personal_agent.config.selection import get_current_selection  # noqa: PLC0415
    from personal_agent.grounding.entailment_sampling import (  # noqa: PLC0415
        score_offline_samples,
        select_offline_samples,
    )

    registry = ctx.source_registry
    if registry is None:
        return
    samples = select_offline_samples(verification, rate=settings.grounding_entailment_sample_rate)
    if not samples:
        return

    answering_role = (ctx.selected_model_role or ModelRole.PRIMARY).value
    answering_model, _ = resolve_role_target(
        answering_role, model_key=get_current_selection(answering_role)
    )
    judge_model, _ = resolve_role_target(ModelRole.ENTAILMENT.value)

    run_in_background(
        score_offline_samples(
            samples,
            registry,
            _entailment_judge(),
            answering_model=answering_model,
            judge_model=judge_model,
            max_excerpt_chars=settings.grounding_entailment_max_excerpt_chars,
            trace_ctx=trace_ctx,
        )
    )


async def _verify_grounding(ctx: ExecutionContext, trace_ctx: TraceContext) -> TurnVerification:
    """Run ADR-0138 D3's inline checks over this turn's reply (FRE-1282).

    Span extraction is a model call, so it is the one part of the pass that can fail for
    reasons having nothing to do with the claim — a denied budget reservation, a provider
    error. Those return :func:`~personal_agent.grounding.verification.unavailable` rather
    than a verdict, and D4 delivers such a turn while recording it as unverified. A budget
    denial is a fact about Seshat's accounting; refusing the user's turn over it would
    punish them for our bookkeeping, and passing it silently would hide the malfunction.

    Args:
        ctx: Execution context, carrying the reply and this turn's source registry.
        trace_ctx: The turn's trace context, threaded into the extractor call.

    Returns:
        The verification result, or an unavailable verdict naming what stopped it.
    """
    from personal_agent.grounding.extractor import ModelSpanExtractor  # noqa: PLC0415
    from personal_agent.llm_client.factory import get_llm_client  # noqa: PLC0415

    registry = ctx.source_registry
    if registry is None or not ctx.final_reply:
        return unavailable("no source registry or no reply on this turn")

    try:
        extractor = ModelSpanExtractor(get_llm_client(role_name=ModelRole.SPAN_EXTRACTION.value))
        extraction = await extractor.extract(
            ctx.final_reply, user_message=_owner_words(ctx), trace_ctx=trace_ctx
        )
    except Exception as exc:
        log.warning(
            "grounding_span_extraction_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return unavailable(f"span extraction failed: {type(exc).__name__}")

    try:
        verification = verify_turn(extraction, parse_citations(ctx.final_reply), registry)
        return await _apply_inline_entailment(ctx, verification, trace_ctx)
    except Exception as exc:
        # The checks themselves parse attacker-influenced content — a fetched page's
        # numeric tokens, its Unicode. A defect there must degrade to "unverified", never
        # to a failed turn: this runs on the turn path for every reply, and the user's
        # answer is not ours to lose over our own bug (security review).
        log.exception(
            "grounding_verification_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error_type=type(exc).__name__,
        )
        return unavailable(f"verification failed: {type(exc).__name__}")


async def _select_enforcement(ctx: ExecutionContext) -> None:
    """Choose this turn's enforcement level, before generation (ADR-0138 D5, FRE-1285).

    Runs once per turn and then holds: ``ctx.grounding_enforcement`` is both the result
    and the guard. Placed immediately after the answering deployment key is stamped
    because that is the first moment the model is known.

    **The selection changes no request** (ADR-0151 D5, FRE-1509). Pre-generation forcing
    is withdrawn: no directive, no ``tool_choice`` pin, no iteration grant, and the level
    never sets ``retrieval_forced``. The selector, its standing state and its log line are
    retained, inert, so the state survives for any later decision about it.

    **Everything fails to heavy.** A missing key, an unreadable window, a misconfigured
    band: all resolve to heavy and log. Unmeasured means heavy is D5's bootstrap, and a
    broken instrument is at most as trustworthy as no instrument.

    One known imprecision, recorded rather than papered over: selection reads the key
    stamped by the *first* pass, while the compliance observation is credited to the key
    stamped by the last (FRE-1284's existing behaviour — the last generation is the one
    whose reply is verified). The two differ only when a turn re-routes mid-flight, which
    today means vision escalation. The selected key is on the log line so the divergence
    is visible rather than silent.

    Args:
        ctx: Execution context.
    """
    if ctx.grounding_enforcement is not None:
        return
    if settings.grounding_verification_mode != "enforce":
        # In `observe` nothing blocks and nothing is forced, so every turn is
        # unconfounded — which is the bootstrap the mode exists to provide. Forcing
        # retrieval in a mode that promises not to change behaviour would be a lie
        # about the mode.
        return

    from personal_agent.grounding.enforcement_selection import (  # noqa: PLC0415
        configured_band,
        initial_state,
    )

    model_key = ctx.answering_model_key
    selection = None
    try:
        band = configured_band()
        if not model_key:
            raise ValueError("no answering model key to select enforcement for")
        selection = await _resolve_enforcement(ctx, model_key, band=band)
    except Exception:
        log.exception(
            "grounding_enforcement_selection_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            model_key=model_key,
        )

    if selection is None:
        # The fail-safe, built here rather than by re-entering the selection that just
        # failed: heavy, standing unchanged on disk, and never persisted — a reading we
        # could not take must not overwrite the one we have.
        selection = EnforcementSelection(
            applied=EnforcementLevel.HEAVY,
            standing=initial_state(),
            reason=SelectionReason.UNMEASURED,
        )

    ctx.grounding_enforcement = selection
    log.info(
        "grounding_enforcement_selected",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        model_key=model_key,
        applied_level=selection.applied.value,
        standing=selection.standing.level.value,
        reason=selection.reason.value,
        probation=selection.probation,
        changed=selection.changed,
        demoted_at=selection.standing.demoted_at.isoformat()
        if selection.standing.demoted_at
        else None,
    )


async def _resolve_enforcement(
    ctx: ExecutionContext, model_key: str, *, band: EnforcementBand
) -> EnforcementSelection:
    """Read the window and the standing state, select, and persist any transition.

    The write is **awaited**, unlike the compliance observation write. A transition
    happens on the order of once per hundreds of turns, so the cost is negligible — and a
    lost demotion is the one loss no later turn repairs, because the next turn re-demotes
    with a *later* stamp and hands the model a cooldown it has already partly served.

    **``now`` is taken after the read, not before it.** The repository's guard orders
    concurrent writers by this value, so it has to mean "the state I saw" and not "the
    moment my turn began". Acquiring the pool can block (``pool_size=5``,
    ``max_overflow=10``, ``pool_timeout=30``), and a turn that waited on a connection
    holds a pre-read timestamp older than a turn that read *later* — so it would win the
    guard while carrying the staler view, and a demotion's cooldown stamp would be
    erased by a write that never saw it. Taking the instant after the read collapses
    that window to the gap between reading and stamping.

    Args:
        ctx: Execution context, for telemetry identity on the rejected-write path.
        model_key: The catalog deployment key that will answer.
        band: The pre-registered thresholds.

    Returns:
        The selection.
    """
    from personal_agent.grounding.compliance import classify, configured_window  # noqa: PLC0415
    from personal_agent.grounding.enforcement_selection import (  # noqa: PLC0415
        initial_state,
        select_enforcement,
    )
    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415
    from personal_agent.service.repositories.grounding_compliance_repository import (  # noqa: PLC0415
        GroundingComplianceRepository,
    )
    from personal_agent.service.repositories.grounding_enforcement_repository import (  # noqa: PLC0415
        GroundingEnforcementRepository,
    )

    window = configured_window()
    async with AsyncSessionLocal() as db:
        observations = await GroundingComplianceRepository(db).recent(model_key, limit=window.size)
        stored = await GroundingEnforcementRepository(db).get(model_key)

    # After the read — see the docstring. This instant both ages the window and orders
    # this writer against concurrent ones, so it must date the state actually observed.
    now = datetime.now(timezone.utc)

    reading = classify(model_key, observations, window=window, now=now)
    selection = select_enforcement(
        rate=reading.rate, standing=stored or initial_state(), band=band, now=now
    )

    if selection.changed:
        async with AsyncSessionLocal() as db:
            applied = await GroundingEnforcementRepository(db).upsert(
                model_key, selection.standing, updated_at=now
            )
        if not applied:
            # A concurrent turn wrote a newer transition, so the guard correctly kept
            # theirs. Logged because the alternative is telemetry that lies: this turn is
            # about to report `changed=True` on a transition that is not in the store, and
            # on a demotion that means a cooldown stamp nobody can see went missing.
            log.warning(
                "grounding_enforcement_transition_not_persisted",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                model_key=model_key,
                level=selection.standing.level.value,
                reason=selection.reason.value,
                demoted_at=selection.standing.demoted_at.isoformat()
                if selection.standing.demoted_at
                else None,
                detail=(
                    "a concurrent turn stored a newer transition; this selection still "
                    "governs the current turn but was not persisted"
                ),
            )
    return selection


_TURN_SHAPE_SENTENCE: dict[TurnShape, str] = {
    TurnShape.A: "Tools or sub-agents ran this turn, and Seshat cannot cite their output.",
    TurnShape.B: "The sources this turn retrieved do not back these statements.",
    TurnShape.C: "No tool and no sub-agent ran this turn.",
}
"""ADR-0151 D4: why the statements are unsourced, one sentence per shape."""


def _unsourced_assertion_disclosure(
    verification: TurnVerification, shape: TurnShape | None
) -> str | None:
    """Return the reader-facing line for a delivered answer with unsourced assertions.

    FRE-1325: ``observe`` recorded a 0-of-9 turn correctly and served it identically to a
    fully-cited one — nothing consumed the verdict at the moment it mattered. This line is
    that consumer. It is built from the turn's own verification, never generated, and it
    surfaces rather than blocks: a reader can still ignore it.

    It says "not backed by a source Seshat verified", never "wrong". Under ADR-0138 D2 a
    tool result is not an admissible source (FRE-1328), so a correct answer reasoned from
    ``bash`` output carries this line too — and the sentence is true of it.

    ADR-0151 (FRE-1507) narrows the count to **settled** failures (D2) and adds the turn's
    shape (D1), so the reader learns why the statements are unsourced. Statements the
    verifier could not settle are stated apart, and never alone trigger the line.

    Args:
        verification: What the inline checks decided about the reply being delivered.
        shape: This turn's shape, as ``grounding_verification_completed`` records it.

    Returns:
        The disclosure, or None when the turn has no shape (verification did not run, or no
        non-exempt span) or no settled failure.
    """
    settled = verification.settled_failures
    if shape is None or not settled:
        return None
    parts = [
        f"{len(settled)} of {len(verification.spans)} factual statements in this answer are "
        "not backed by a source Seshat verified this turn.",
        _TURN_SHAPE_SENTENCE[shape],
    ]
    unsettled = len(verification.unverifiable)
    if unsettled:
        noun = "statement" if unsettled == 1 else "statements"
        parts.append(f"Seshat could not check {unsettled} other {noun}.")
    parts.append("Check them before you rely on them.")
    return " ".join(parts)


def _record_grounding(
    ctx: ExecutionContext, verification: TurnVerification, mode: str
) -> TurnShape | None:
    """Attach and emit the output side of the evidence contract (AC-6).

    The two failure families are counted apart on the record and on the log line, because
    ADR-0138 D3 requires a normalizer limit and an honest no-source outcome never to blur:
    a blended counter would let a wave of false refusals read as the model becoming candid.

    Args:
        ctx: Execution context.
        verification: What the checks decided.
        mode: The verification mode this turn ran under.

    Returns:
        The turn shape this line recorded (ADR-0151 D1), so the note is built from the
        same value the event carries.
    """
    # ADR-0151 D5 (FRE-1509): `retrieval_forced` reads the attempt count only. Nothing
    # forces retrieval before generation any more, so the enforcement selection level
    # never sets it. A retried generation is still confounded, and compliance.py
    # excludes it from the metric.
    record = build_grounding_record(
        verification,
        mode=mode,
        attempts=max(1, ctx.grounding_attempts),
        retrieval_forced=ctx.grounding_attempts >= 2,
    )
    ctx.grounding_record = record

    # ADR-0139 D1 (FRE-1332): the compliance metric's denominator. Putting these on this
    # event rather than a second one removes the join `passed_count: 0` used to require —
    # `source_registry_tool_inadmissible` (DEBUG) against this line (INFO) by `trace_id` —
    # a join nobody ran. Gated on `verification.available`: a turn verification did not
    # run on has no span list these fields could trust, and the ADR scopes the whole
    # table to "on every turn where verification ran".
    #
    # ADR-0139 D8 (FRE-1359) adds the two refusal fields below. D1 says *which turns* went
    # uncitable; it cannot say *which source* they wanted, because an `uncitable` turn
    # admitted nothing and `source_registry_snapshot` holds only admitted sources. They are
    # ungated for the same reason the two counters are: both describe the registry, not the
    # span list. `refused_origin_admissibility` carries the rule alongside the origin because
    # `DERIVED_FROM_TURN_WRITE` and `NO_CONTENT` are reachable only by a tool that already
    # passed the policy table — so an origin-only field would rank an existing typed tool as
    # wrapper demand, and recovering the reason means the DEBUG join D1 abolished.
    #
    # Emitted once per generation attempt, like this whole line: a D4 retry writes a second
    # document carrying the first attempt's origins, so a reader counting documents as turns
    # double-counts. FRE-1359's preregistered unit of analysis collapses by `trace_id`.
    registry = ctx.source_registry
    tool_results_offered = registry.tool_results_offered if registry is not None else 0
    tool_results_admitted = registry.tool_results_admitted if registry is not None else 0
    refused_tool_origins = list(registry.refused_tool_origins) if registry is not None else []
    refused_origin_admissibility = (
        list(registry.refused_origin_admissibility) if registry is not None else []
    )
    turn_evidence_class: TurnEvidenceClass | None = None
    near_miss_markers: dict[str, int] | None = None
    observed_span_outcomes: dict[str, int] | None = None
    invocation_checked_span_outcomes: dict[str, int] | None = None
    if verification.available:
        turn_evidence_class = classify_turn_evidence(
            verification,
            tool_results_offered=tool_results_offered,
            tool_results_admitted=tool_results_admitted,
        )
        near_miss_markers = {"unresolved": count_near_miss_markers(ctx.final_reply or "")}
        # Neither `Entitlement.OBSERVED` nor `RegisteredSource.invocation_check_required`
        # exists yet (ADR-0139 D2/D3, FRE-1334), so no span can qualify for either map.
        # Emitted empty rather than omitted so a consumer built against this ticket does
        # not have to special-case a missing key once D2/D3 populate them by construction.
        observed_span_outcomes = {}
        invocation_checked_span_outcomes = {}

    # ADR-0151 D1 (FRE-1507). The two counts are ungated, like the registry counts: they
    # describe what the turn did, not the span list. The shape is None when verification
    # did not run or the turn has no non-exempt span.
    tool_rounds = ctx.tool_iteration_count
    turn_shape = classify_turn_shape(
        verification,
        tool_results_admitted=tool_results_admitted,
        tool_rounds=tool_rounds,
        sub_agents_dispatched=ctx.sub_agents_dispatched,
    )

    observation = _record_compliance_observation(ctx, record, turn_evidence_class)
    log.info(
        "grounding_verification_completed",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        mode=mode,
        available=record.available,
        unavailable_reason=record.unavailable_reason,
        non_exempt_spans=record.non_exempt_count,
        passed_spans=record.passed_count,
        unverifiable_by_containment=record.unverifiable_count,
        no_source=record.no_source_count,
        degraded_extraction=record.degraded_extraction,
        entailment_checks=record.entailment_checks,
        entailment_latency_ms=record.entailment_latency_ms,
        entailment_budget_exceeded=record.entailment_budget_exceeded,
        attempts=record.attempts,
        first_generation_compliant=record.first_generation_compliant,
        outcomes=[span.outcome for span in record.spans],
        # ADR-0138 D5 (FRE-1284). Carried on this line rather than a second one so the
        # per-model exclusion rate is derivable from the record every turn already writes.
        # It has to stay derivable: excluding turns verification could not run on is not
        # obviously missing-at-random — a model whose output breaks the extractor may also
        # be a model that cites poorly — and an exclusion nobody can see is one nobody can
        # audit.
        compliance_observation=observation,
        answering_model_key=ctx.answering_model_key,
        # ADR-0139 D1 (FRE-1332).
        turn_evidence_class=turn_evidence_class.value if turn_evidence_class else None,
        tool_results_offered=tool_results_offered,
        tool_results_admitted=tool_results_admitted,
        # ADR-0139 D8 / ADR-0140 AC-3 (FRE-1359) — the roadmap's ordering signal.
        refused_tool_origins=refused_tool_origins,
        refused_origin_admissibility=refused_origin_admissibility,
        observed_span_outcomes=observed_span_outcomes,
        invocation_checked_span_outcomes=invocation_checked_span_outcomes,
        near_miss_markers=near_miss_markers,
        # ADR-0151 D1 (FRE-1507): shape C is not observable from existing instrumentation.
        turn_shape=turn_shape.value if turn_shape else None,
        tool_rounds=tool_rounds,
        sub_agents_dispatched=ctx.sub_agents_dispatched,
    )
    return turn_shape


def _record_compliance_observation(
    ctx: ExecutionContext, record: GroundingRecord, turn_evidence_class: TurnEvidenceClass | None
) -> str:
    """Append this turn to D5's compliance window, when it is an unconfounded observation.

    **Why here and not at capture time.** ``ctx.grounding_record`` is replaced on every D4
    attempt, so a turn that retried has already lost attempt 1's record by the time the
    capture is written. Attempt 1 is the only eligible attempt, so the observation has to
    be taken as it happens — which is what this call site is.

    A failed write is logged at ERROR and never raised into the turn. Not fail-closed: a
    database error is uncorrelated with whether the turn complied, so a dropped observation
    is missing-at-random and cannot bias the rate, while failing a user's turn over our own
    bookkeeping is the reasoning ADR-0138 D4 already rejects for verification itself. A
    *wave* of these is a malfunction, and the ERROR line is what makes it visible.

    Args:
        ctx: Execution context.
        record: This attempt's grounding record.
        turn_evidence_class: ADR-0139 D1's classification of this turn, or ``None`` when
            verification did not run. An ``uncitable`` turn is excluded on the same
            footing as a pre-forced one (AC-5): the system offered nothing to cite from,
            which is not evidence about the model.

    Returns:
        What happened, for the caller's log line: ``recorded``, ``confounded`` (pre-forced
        retrieval, no non-exempt span, uncitable, or verification unavailable), or
        ``unattributable``.
    """
    from personal_agent.captains_log.background import run_in_background  # noqa: PLC0415
    from personal_agent.grounding.compliance import is_unconfounded_observation  # noqa: PLC0415

    if not is_unconfounded_observation(
        record, citable=(turn_evidence_class is TurnEvidenceClass.CITABLE)
    ):
        return "confounded"

    model_key = ctx.answering_model_key
    if not model_key or not ctx.trace_id:
        # No key means no observation, rather than an observation on a guessed one:
        # crediting a compliant turn to a default model buys a promotion nothing earned.
        log.warning(
            "grounding_compliance_observation_unattributable",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            model_key=model_key,
        )
        return "unattributable"

    run_in_background(
        _write_compliance_observation(
            model_key=model_key,
            compliant=record.first_generation_compliant,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
    )
    return "recorded"


async def _write_compliance_observation(
    *, model_key: str, compliant: bool, trace_id: str, session_id: str
) -> None:
    """Write one compliance observation, off the turn's critical path.

    Args:
        model_key: The deployment key that answered.
        compliant: Whether every non-exempt span passed on first generation.
        trace_id: The turn's trace identifier, and the store's idempotency key.
        session_id: For telemetry only.
    """
    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415
    from personal_agent.service.repositories.grounding_compliance_repository import (  # noqa: PLC0415
        GroundingComplianceRepository,
    )

    try:
        async with AsyncSessionLocal() as db:
            inserted = await GroundingComplianceRepository(db).record(
                model_key=model_key,
                compliant=compliant,
                trace_id=trace_id,
                observed_at=datetime.now(timezone.utc),
            )
    except Exception:
        log.exception(
            "grounding_compliance_observation_write_failed",
            trace_id=trace_id,
            session_id=session_id,
            model_key=model_key,
        )
        return

    log.info(
        "grounding_compliance_observation_recorded",
        trace_id=trace_id,
        session_id=session_id,
        model_key=model_key,
        compliant=compliant,
        inserted=inserted,
    )


def _strip_markers_from_turn(ctx: ExecutionContext) -> None:
    """Remove citation markers from everything this turn will hand on (ADR-0138, FRE-1282).

    Markers are protocol, not content: verification has consumed them by the time this
    runs, and every path they survive into is a leak. There are **two**, and closing only
    the obvious one leaves the worse one open:

    - ``ctx.final_reply`` is what the user reads and what ``capture.py`` persists as
      ``assistant_response``.
    - ``ctx.messages`` is the session history, appended by ``step_llm_call`` *before*
      ``final_reply`` is set and persisted by ``step_synthesis``. A marker left here comes
      back on the next turn as conversation context, where — identifiers being turn-scoped
      by construction (D3(a)) — it resolves to nothing and would manufacture a refusal on
      a turn that did nothing wrong.

    Runs in every verification mode, including ``off``: the leak exists because FRE-1283
    instructs the model to emit markers and FRE-1296 gives it real ones to copy, which is
    true whether or not anything verifies them.

    FRE-442: a marker that resolves in this turn's registry to a source with a web URL
    becomes a link to that URL instead of nothing (owner decision, 2026-10-23: the link
    shows provenance, it does not certify the claim). Both surfaces get the same text, so
    the persisted history equals the delivered reply.

    Args:
        ctx: Execution context.
    """
    registry = ctx.source_registry
    logged_malformed: set[str] = set()

    def _finish(text: str) -> str:
        # FRE-1873: a marker with the wrong hex length is removed (or linked when the
        # registry proves its source) like any other. Each is logged once per turn, by
        # index and length only, because both surfaces carry the same text.
        for broken in find_malformed_markers(text):
            if broken.text in logged_malformed:
                continue
            logged_malformed.add(broken.text)
            log.warning(
                "citation_marker_malformed",
                trace_id=ctx.trace_id,
                marker_index=broken.index[:12],
                marker_hex_length=broken.hex_length,
            )
        if registry is None:
            return strip_citation_markers(text)
        return link_citation_markers(text, registry)

    if ctx.final_reply:
        ctx.final_reply = _finish(ctx.final_reply)

    for message in ctx.messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            message["content"] = _finish(content)


def _logged_referent(origin: str, referent: str | None) -> str | None:
    """Return the referent as the snapshot log holds it (FRE-1941).

    A tool with a private parameter, such as ``weather``, has a url whose query is the private
    value (a position). The log copy has no query. The registry and the citation keep the url.
    An origin that is no registered tool keeps its referent.

    Args:
        origin: The source's origin, normally a tool name.
        referent: The source's referent.

    Returns:
        The referent for the log.
    """
    registered = (_tool_registry or get_default_registry()).get_tool(origin)
    if referent is None or registered is None or not private_names(registered[0]):
        return referent
    return referent.partition("?")[0]


def _log_source_registry_snapshot(ctx: ExecutionContext) -> None:
    """Emit what this turn could have cited, once, at the end of the turn.

    Identifiers, kinds, labels and referents only — never content, which would put retrieved
    text and any PII it carries into a text-indexed store. This is the surface that makes the
    registry observable before anything consumes it (FRE-1280 AC-1). A referent is the URL a
    citation links to (FRE-1662), an address and not retrieved text.
    The log copy of a tool with a private parameter has no query string (FRE-1941).

    Best-effort like its two siblings, and more load-bearing than either: this runs from
    the turn-scoped ``finally`` in :func:`execute_task`, so an exception escaping here
    would propagate past ``return ctx`` and be caught by ``execute_task_safe``, reporting a
    turn that actually *succeeded* as failed. An unwritten observability line is worth
    nothing next to that.

    Args:
        ctx: Execution context.
    """
    registry = ctx.source_registry
    if registry is None:
        return

    try:
        sources = registry.sources()
        log.info(
            "source_registry_snapshot",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            source_count=len(sources),
            sources=[
                {
                    "identifier": s.identifier,
                    "kind": s.kind.value,
                    "label": s.label,
                    "origin": s.origin,
                    # FRE-1662: the url a citation of this source links to, or None.
                    "referent": _logged_referent(s.origin, s.referent),
                }
                for s in sources
            ],
        )
    except Exception:
        log.exception(
            "source_registry_snapshot_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )


async def _populate_operator_identity(
    ctx: ExecutionContext, memory_service: "MemoryService | None"
) -> None:
    """Resolve the connected user's identity onto ``ctx`` (FRE-213 / ADR-0052).

    Sets ``ctx.operator_stanza`` and ``ctx.operator_name`` from a single resolution, so
    the prompt and the turn's capture record cannot name the user differently.

    Every path that produces no stanza is logged (FRE-1150). Before this, the guard's
    false branches were silent, so nothing distinguished "never ran" from "ran and
    produced nothing" — which is what let a wrong diagnosis of a *present* stanza stand.
    Severity follows how anomalous each case is: an unidentified request is the supported
    CLI/unauthenticated path and would be per-turn noise as a warning.

    Args:
        ctx: Execution context; both operator fields are set on success.
        memory_service: Connected MemoryService, or None when unavailable.
    """
    if not (ctx.user_id and ctx.user_email):
        log.info(
            "operator_stanza_skipped",
            reason="unidentified_request",
            has_user_id=bool(ctx.user_id),
            has_user_email=bool(ctx.user_email),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return

    if not (memory_service and memory_service.connected):
        log.warning(
            "operator_stanza_skipped",
            reason="memory_service_unavailable",
            memory_service_present=bool(memory_service),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return

    try:
        from personal_agent.orchestrator.prompts import get_owner_identity  # noqa: PLC0415

        identity = await get_owner_identity(
            memory_service=memory_service,
            user_id=ctx.user_id,
            email=ctx.user_email,
            display_name=ctx.user_display_name,
        )
    except Exception as stanza_err:
        log.warning(
            "operator_stanza_failed",
            error=str(stanza_err),
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return

    if not identity.name:
        # The call succeeded and yielded nothing — no :Person facts, or a node with no
        # name. Previously indistinguishable from the stanza never being attempted.
        log.warning(
            "operator_stanza_skipped",
            reason="identity_unresolved",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
        )
        return

    ctx.operator_stanza = identity.stanza
    ctx.operator_name = identity.name
    ctx.operator_assertion = identity.assertion
    ctx.operator_profile = identity.profile


def _inline_volatile_with_outcome(
    messages: list[dict[str, Any]], volatile_block: str
) -> tuple[list[dict[str, Any]], InlineOutcome]:
    """Inline the volatile block and report *what happened* (FRE-1004).

    Same behaviour as :func:`_inline_volatile_into_last_user_message`, which delegates
    here. The outcome is what makes recall admission decidable structurally: the block
    can be rendered and still never reach the model input, and ADR-0125 D3 item 5
    requires that case to be recorded as a drop rather than assumed to be an admission.

    Attachment turns widen ``content`` to block form (a list of typed blocks —
    ADR-0101/0102); the block is prepended as a leading ``{"type": "text", ...}``
    element there rather than skipped, otherwise every image/PDF turn silently drops
    the whole volatile tail — memory, skill bodies, highlights (FRE-1137). The
    string-form branch is byte-identical to before this fix (ADR-0081 §D2).

    Args:
        messages: Working message list. Not mutated.
        volatile_block: Pre-joined volatile content.

    Returns:
        Tuple of (message list, outcome). The list is the input object unchanged
        whenever the outcome is not :attr:`InlineOutcome.INLINED`.
    """
    block = volatile_block.strip() if volatile_block else ""
    if not block:
        return messages, InlineOutcome.EMPTY_BLOCK
    fence = f"{_TURN_CONTEXT_OPEN}\n{block}\n{_TURN_CONTEXT_CLOSE}"
    out = deepcopy(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") != "user":
            continue
        content = out[i].get("content")
        if isinstance(content, str):
            if content.lstrip().startswith(_TURN_CONTEXT_OPEN):
                # Already wrapped this turn — never double-wrap (byte stability).
                return out, InlineOutcome.ALREADY_WRAPPED
            out[i]["content"] = f"{fence}\n\n{content}"
            return out, InlineOutcome.INLINED
        if isinstance(content, list):
            first = content[0] if content else None
            if (
                isinstance(first, dict)
                and first.get("type") == "text"
                and str(first.get("text", "")).lstrip().startswith(_TURN_CONTEXT_OPEN)
            ):
                return out, InlineOutcome.ALREADY_WRAPPED
            out[i]["content"] = [{"type": "text", "text": fence}, *content]
            return out, InlineOutcome.INLINED
        return messages, InlineOutcome.NO_TARGET
    return messages, InlineOutcome.NO_TARGET


def _inline_volatile_into_last_user_message(
    messages: list[dict[str, Any]], volatile_block: str
) -> list[dict[str, Any]]:
    """Inline per-turn volatile content into the last user message (ADR-0081 §D2).

    Frozen append-only layout (FRE-434): per-turn volatile content (recalled
    memory + selected skill bodies + D3 highlights) must ride the *current* user
    turn rather than the system head, so prior turns replay byte-identically and
    the local SLM can reuse its KV cache as a strict forward extension.

    The block is wrapped in a single ``<turn_context>`` fence and prepended above
    the existing user content. The function is pure (returns a new list, never
    mutates the input) and byte-stable: an empty or whitespace-only block is a
    no-op (no separator bytes leak onto the frozen side), and re-inlining an
    already-wrapped message does not double-wrap.

    Args:
        messages: Working message list. Not mutated.
        volatile_block: Pre-joined volatile content; empty when there is nothing
            to inline this turn.

    Returns:
        A new message list with the block inlined into the last user message
        (as a prepended text block when the content is an attachment turn's
        block list — FRE-1137), or the input list unchanged when there is
        nothing to inline or no user message exists.
    """
    return _inline_volatile_with_outcome(messages, volatile_block)[0]


_SYNTHESIS_INSTRUCTION = (
    "The worker reports follow as a tool result. Synthesize them into a coherent "
    "response for the user's original question."
)


def _append_synthesis_exchange(
    ctx: ExecutionContext, synthesis_context: str, synthesis_directives: str = ""
) -> None:
    """Append a HYBRID turn's synthesis instruction, then the worker reports (FRE-1360).

    The worker reports are built from pages and tool output the workers read, so ADR-0140
    T2 declares them untrusted: they ride a harness tool exchange, never user text. The
    instruction — with the harness's own notes on failed and skipped tasks and the
    ADR-0149 D4 closing instruction — stays trusted text in a ``user`` message, which is
    the turn's volatile-fence carrier (FRE-1529); the role fixer merges it into the
    query, as it did before.

    Args:
        ctx: Execution context. ``ctx.messages`` is extended in place.
        synthesis_context: The expansion controller's rendered worker reports.
        synthesis_directives: The expansion controller's notes and closing instruction.
    """
    # The instruction is a user-role message that does not repeat the question: the request is
    # the user message before it, and compaction must keep that one (FRE-1863).
    _mark_turn_request(ctx)
    instruction = _SYNTHESIS_INSTRUCTION
    if synthesis_directives.strip():
        instruction = f"{instruction}\n\n{synthesis_directives.strip()}"
    call, result = harness_tool_exchange(
        call_id=harness_call_id("wrk", ctx.trace_id),
        tool_name=WORKER_REPORTS_TOOL,
        content=synthesis_context,
    )
    ctx.messages.extend([{"role": "user", "content": instruction}, call, result])


def _frozen_backend() -> str:
    """Return the active backend (``"local"``/``"cloud"``) for the scheduler.

    Derived from the resolved ``primary`` deployment's provider placement
    (ADR-0121 T5 — the placement fact now lives on the provider, not a
    profile). Defaults to ``"local"`` when resolution fails — the
    conservative choice, since local has the larger reset cost and the
    longer run cadence.
    """
    try:
        from personal_agent.config.model_loader import (  # noqa: PLC0415
            load_model_config,
            resolve_role_target,
        )
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

        config = load_model_config()
        key, _ = resolve_role_target("primary", model_key=get_current_selection("primary"))
        return config.placement_of(key).value
    except Exception:
        return "local"


def _derive_reset_inputs(messages: list[dict[str, Any]], backend: str) -> dict[str, Any]:
    """Derive cache-reset scheduler inputs from the working history (ADR-0081 §D3).

    The frozen layout's deterministic growth makes every term measurable. ``R``
    (reset cost) and ``Δ_turn`` are first-order estimates tuned post-deploy per
    the ADR; the ``min_run`` floor and the token ceiling are the hard operative
    bounds, and ``Q_slope`` defaults to 0 (token-ceiling fallback) until an
    FRE-407 trace is available to fit it.

    Args:
        messages: Current working history.
        backend: ``"local"`` or ``"cloud"``.

    Returns:
        Keyword-argument mapping for
        :func:`cache_reset_scheduler.should_reset`.
    """
    turns_held = sum(1 for m in messages if m.get("role") == "user")
    accumulated = estimate_messages_tokens(messages)
    delta_turn = accumulated / turns_held if turns_held else float(accumulated)
    max_tokens = settings.context_window_max_tokens
    if backend == "cloud":
        min_run = settings.cache_reset_min_run_turns_cloud
        # Cloud caches the frozen prefix; only the rewritten span re-creates.
        reset_cost = max(delta_turn, 1.0)
    else:
        min_run = settings.cache_reset_min_run_turns_local
        # Local pays a full re-prefill of the post-reset prefix (≈ tail floor).
        reset_cost = float(int(settings.within_session_min_tail_ratio * max_tokens))
    return {
        "turns_since_reset": turns_held,
        "accumulated_tokens": accumulated,
        "accum_max_tokens": int(settings.cache_frozen_accum_max_ratio * max_tokens),
        "min_run_turns": min_run,
        "reset_cost_tokens": reset_cost,
        "delta_turn_tokens": delta_turn,
        "quality_token_weight": settings.cache_quality_token_weight,
        # quality_slope: not yet wired from FRE-554/570/572 quality signals;
        # 0.0 means the scheduler runs in the token-ceiling-only degenerate
        # case (c = Δ_turn, quality penalty term = 0) (FRE-576 F3).
        "quality_slope": 0.0,
    }


def _emit_cadence_monitor_doc(
    trace_id: str,
    session_id: str,
    backend: str,
    actual_turns: int,
    optimal_run_length: float,
    reason: str,
) -> None:
    """Emit a cadence monitor ES doc when a frozen reset fires (ADR-0092 §D7, FRE-572).

    Writes to ``agent-monitors-cache-reset-cadence-YYYY-MM`` (monthly, FRE-1036) so
    Kibana can aggregate
    ``actual_turns`` vs ``l_star`` (the computed ADR-0081 optimum) and validate
    whether the scheduler fires at the right cadence in production.

    ``l_star`` and ``deviation_turns`` are ``None`` when ``optimal_run_length``
    is ``math.inf`` (no hold-cost pressure, only the token ceiling drives resets).

    Args:
        trace_id: Turn trace identifier.
        session_id: Owning session identifier.
        backend: SLM backend label (``"llamacpp"`` / ``"mlx"``).
        actual_turns: Turns elapsed since the last reset (from ``turns_since_reset``).
        optimal_run_length: The computed ``L*`` from :func:`should_reset`.
        reason: Reset decision reason (``"optimum"`` / ``"token_ceiling"``).
    """
    import math  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415

    from personal_agent.captains_log.es_indexer import schedule_es_index  # noqa: PLC0415

    ts = datetime.now(timezone.utc)
    l_star: float | None = None if math.isinf(optimal_run_length) else optimal_run_length
    deviation: float | None = (
        round(actual_turns - optimal_run_length, 2) if l_star is not None else None
    )
    index_name = f"agent-monitors-cache-reset-cadence-{ts.strftime('%Y-%m')}"
    doc = {
        "@timestamp": ts.isoformat(),
        "trace_id": trace_id,
        "session_id": session_id,
        "backend": backend,
        "actual_turns": actual_turns,
        "l_star": l_star,
        "deviation_turns": deviation,
        "reason": reason,
    }
    schedule_es_index(index_name, doc, doc_id=f"{trace_id}:D")


def _emit_cache_reset_decision(
    ctx: ExecutionContext,
    *,
    acting: bool,
) -> "tuple[ResetDecision, dict[str, Any], str] | None":
    """Evaluate the cache-reset scheduler and log the decision. Never acts.

    ADR-0081 §D3 makes this per-turn evaluation the observability surface for
    compaction: it is emitted on *every* evaluation, reset or not, so quality-slope
    inertness, ``L*`` and the headroom to the token ceiling stay readable even while
    the scheduler holds. ``accumulated_tokens`` and ``accum_max_tokens`` travel on the
    event so headroom is answerable from one document with no join (FRE-944).

    Split out from :func:`_maybe_frozen_reset` so the live gateway-driven turn path can
    evaluate and log without performing a reset — the emit was structurally unreachable
    there, since the gateway branch of :func:`step_init` returns before the reset call
    site (FRE-944).

    Args:
        ctx: Execution context for the turn.
        acting: Whether the caller goes on to perform the reset when the decision says so.
            ``False`` on the gateway path, where nothing acts; the emit carries it as
            ``acting`` and ``mode`` so a ``holding`` or ``optimum`` verdict is not read as
            a mechanism that can fire (FRE-1136).

    Returns:
        ``(decision, scheduler_inputs, backend)``, or ``None`` when there is no session
        to evaluate against.
    """
    if not ctx.session_id:
        return None

    import math  # noqa: PLC0415

    from personal_agent.orchestrator.cache_reset_scheduler import (  # noqa: PLC0415
        marginal_hold_cost,
        should_reset,
    )

    backend = _frozen_backend()
    inputs = _derive_reset_inputs(ctx.messages, backend)
    decision = should_reset(**inputs)

    # Log every evaluation so quality_slope inertness and L* are observable
    # even when no reset fires (FRE-576 F3).
    _c = marginal_hold_cost(
        inputs["delta_turn_tokens"],
        inputs.get("quality_slope", 0.0),
        inputs["quality_token_weight"],
    )
    log.info(
        "cache_reset_decision",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        backend=backend,
        should_reset=decision.should_reset,
        reason=decision.reason,
        optimal_run_length=(
            decision.optimal_run_length if decision.optimal_run_length != math.inf else None
        ),
        quality_slope=inputs.get("quality_slope", 0.0),
        marginal_hold_cost=round(_c, 2),
        turns_since_reset=inputs["turns_since_reset"],
        # FRE-944: the headroom pair — how much the run has accumulated, and the
        # ceiling it is measured against. Without both, the emit reports "holding"
        # every turn and never says how near the edge we were.
        accumulated_tokens=inputs["accumulated_tokens"],
        accum_max_tokens=inputs["accum_max_tokens"],
        # FRE-1136: whether anything follows this verdict. On the gateway path nothing
        # does, so ``should_reset=True`` there is a reading, not a reset.
        acting=acting,
        mode="act" if acting else "evaluate_only",
    )
    return decision, inputs, backend


async def _maybe_frozen_reset(ctx: ExecutionContext) -> None:
    """Fire a scheduled frozen-prefix reset when the scheduler decides to.

    ADR-0081 §D3: when the run reaches the cost/quality optimum (or the token
    ceiling), compact ``ctx.messages`` into ``[first user][assistant recap][K
    verbatim turns]`` and stash the volatile salient highlights for this turn.

    Args:
        ctx: Execution context (``ctx.messages`` and ``ctx.salient_highlights``
            are updated in place on a reset).
    """
    evaluated = _emit_cache_reset_decision(ctx, acting=True)
    if evaluated is None:
        return
    decision, inputs, backend = evaluated

    if not decision.should_reset:
        return

    from personal_agent.orchestrator.within_session_compression import (  # noqa: PLC0415
        build_frozen_reset,
    )

    result = await build_frozen_reset(
        ctx.messages,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
    )
    ctx.messages = result.messages
    ctx.salient_highlights = result.salient_highlights
    log.info(
        "frozen_reset_fired",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        backend=backend,
        reason=decision.reason,
        optimal_run_length=decision.optimal_run_length,
        turns_since_reset=inputs["turns_since_reset"],
        output_messages=len(result.messages),
    )
    # ADR-0092 §D7: cadence monitor ES doc — actual vs L* for Kibana aggregation.
    _emit_cadence_monitor_doc(
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        backend=backend,
        actual_turns=inputs["turns_since_reset"],
        optimal_run_length=decision.optimal_run_length,
        reason=decision.reason,
    )
    # ADR-0092 §D8: emit D marker on stream:turn.observed so the projector can fold it
    # into the session aggregate as a cache_reset_count entry (dedup by fact_id).
    try:
        from personal_agent.events import get_event_bus  # noqa: PLC0415
        from personal_agent.events.models import (  # noqa: PLC0415
            STREAM_TURN_OBSERVED,
            CompactionDMarkerEvent,
        )

        await get_event_bus().publish(
            STREAM_TURN_OBSERVED,
            CompactionDMarkerEvent(
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                reason=decision.reason,
                optimal_run_length=float(decision.optimal_run_length),
                fact_id=f"{ctx.trace_id}:D",
            ),
            maxlen=settings.turn_observed_stream_maxlen,
        )
    except Exception:
        pass  # best-effort; never block the executor turn


def _emit_conversation_context_loaded(
    ctx: ExecutionContext,
    *,
    total_messages_in_db: int,
    messages_loaded: int,
    messages_truncated: int,
    estimated_tokens: int,
    stored_messages_before_window: int,
    messages_dropped_by_window: int,
) -> None:
    """Log the per-turn record of what history ``step_init`` loaded (FRE-945).

    Centralizes the emit's schema so the legacy and gateway-driven call sites cannot drift
    apart on field names — unlike :func:`_emit_cache_reset_decision`, this helper evaluates
    nothing; it only logs the values its callers already computed.

    Args:
        ctx: Execution context for the turn.
        total_messages_in_db: Message count from the session ``step_init`` loaded, before this
            turn's message is appended. That session already went through the service's
            history window, so this count never exceeds the window — read
            ``stored_messages_before_window`` for the stored count. ``0`` when there is no
            persisted session, e.g. the gateway-driven path with no prior session load.
        messages_loaded: ``len(ctx.messages)`` at the point of the call — includes this
            turn's just-appended user message, so it is one more than
            ``total_messages_in_db`` for a persisted session with no truncation.
        messages_truncated: Messages dropped by ``step_init``'s own ``apply_context_window``
            call specifically — not a measure of any trimming performed elsewhere in the
            pipeline (e.g. gateway Stage 7 ``apply_budget``, which runs on a separate copy
            of history before ``step_init`` ever executes). Callers on a path where
            ``apply_context_window`` never runs report this as ``0`` — a real structural
            fact (nothing to truncate), not a placeholder standing in for missing data.
        estimated_tokens: Estimated token count of ``ctx.messages`` at the point of the call.
        stored_messages_before_window: Messages stored for the session before the service cut
            them to ``conversation_max_history_messages`` (FRE-1673). ``0`` when there is no
            persisted session.
        messages_dropped_by_window: Messages that history window cut (FRE-1673). Unlike
            ``messages_truncated``, this is measured on every path.
    """
    # FRE-1990: the replayed tool results of earlier turns carry the ``trace_id`` of their turn.
    replayed = [m for m in ctx.messages if m.get("role") == "tool" and "trace_id" in m]
    log.info(
        "conversation_context_loaded",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        total_messages_in_db=total_messages_in_db,
        messages_loaded=messages_loaded,
        messages_truncated=messages_truncated,
        estimated_tokens=estimated_tokens,
        stored_messages_before_window=stored_messages_before_window,
        messages_dropped_by_window=messages_dropped_by_window,
        replayed_tool_results=len(replayed),
        evicted_tool_results=sum(
            1 for m in replayed if str(m.get("content", "")).startswith(EVICTED_PREFIX)
        ),
    )


def _fallback_reply_from_sub_agent_results(
    ctx: ExecutionContext, *, lead: str | None = None
) -> str:
    """Render gathered sub-agent results when a deadline stop lands before synthesis (FRE-1397).

    ``ctx.sub_agent_results`` lives outside ``ctx.tool_results`` (expansion is
    a separate path from the primary's own tool loop) — without this, a
    deadline stop landing right after an expansion dispatch reported "no
    results gathered" despite real sub-agent output already sitting in
    ``ctx``.

    Args:
        ctx: Execution context whose ``sub_agent_results``/``expansion_skipped_tasks``
            are inspected.
        lead: Optional opening line; overrides the default framing.
    """
    default_lead = (
        "I reached my time budget before synthesizing the sub-task results. "
        "Here is what each sub-task found:"
    )
    lines: list[str] = [lead if lead is not None else default_lead]
    for r in ctx.sub_agent_results or []:
        status = "done" if r.success else f"failed ({r.error})"
        lines.append(f"- {r.spec_task} [{status}]: {r.summary}")
    if ctx.expansion_skipped_tasks:
        reason = SKIP_REASON_TEXT[ctx.expansion_skip_reason or "turn_budget"]
        lines.append(f"- Not run ({reason}): " + ", ".join(ctx.expansion_skipped_tasks))
    return "\n".join(lines)


def _fallback_reply_from_tool_results(ctx: ExecutionContext, *, lead: str | None = None) -> str:
    """Build a safe, user-facing reply when the model fails to synthesize after tools.

    Args:
        ctx: Execution context whose ``tool_results`` list is inspected.
        lead: Optional opening line; overrides the default "I reached my
            tool-use limit…" text so callers can supply context-appropriate
            framing (e.g. "The model call failed, but here's what I gathered:").
    """
    if not ctx.tool_results:
        if ctx.sub_agent_results or ctx.expansion_skipped_tasks:
            return _fallback_reply_from_sub_agent_results(ctx, lead=lead)
        return (
            "I couldn't produce a final answer. Try rephrasing your request or being more specific."
        )

    last_results = ctx.tool_results[-3:]
    default_lead = "I reached my tool-use limit before completing a synthesis. Here are the latest tool results:"
    lines: list[str] = [lead if lead is not None else default_lead]
    for r in last_results:
        tool_name = r.get("tool_name", "unknown_tool")
        success = r.get("success", False)
        if success:
            lines.append(f"- {tool_name}: success")
        else:
            err = r.get("error") or "Unknown error"
            lines.append(f"- {tool_name}: failed ({err})")
    return "\n".join(lines)


def _salvage_partial_reply(
    ctx: ExecutionContext, classified: "ClassifiedError", *, lead: str
) -> "ClassifiedError":
    """Populate ``ctx.final_reply`` from gathered ``tool_results``, if any (FRE-398/FRE-973).

    No-op if both ``ctx.tool_results`` and ``ctx.sub_agent_results`` are empty
    (nothing to salvage, FRE-1397) or if ``ctx.final_reply`` is already set
    (never overwrite an existing reply — idempotent to call more than once
    for the same failure).

    Args:
        ctx: Execution context whose ``tool_results`` / ``sub_agent_results`` /
            ``final_reply`` are inspected.
        classified: The error classification for this failure.
        lead: Opening line for the salvaged summary (context-appropriate framing).

    Returns:
        ``classified``, marked ``partial=True`` when a reply was actually salvaged.
    """
    if (
        ctx.tool_results or ctx.sub_agent_results or ctx.expansion_skipped_tasks
    ) and not ctx.final_reply:
        from personal_agent.error_classification import with_partial

        ctx.final_reply = (
            _fallback_reply_from_tool_results(ctx, lead=lead)
            + f"\n\n---\n_{classified.reason} {classified.next_step}_"
        )
        classified = with_partial(classified)
    return classified


def _turn_place_record(ctx: ExecutionContext) -> TurnPlaceRecord | None:
    """Return the place record of the turn for its capture, or ``None`` if it cannot be built.

    The place must never cost the capture (FRE-1884). A failure gives a capture with no place
    record, which the consolidation treats as "no place property". The log has the error type
    and no coordinates.

    Args:
        ctx: The context of the finished turn.

    Returns:
        The record, or ``None``.
    """
    try:
        return ctx.turn_place.record(ctx.turn_started_at)
    except Exception as exc:
        log.warning(
            "turn_place_record_failed", trace_id=ctx.trace_id, error_type=type(exc).__name__
        )
        return None


def _write_task_capture(ctx: ExecutionContext, *, outcome: str) -> None:
    """Write the turn's structured capture record, whatever the outcome (FRE-1527).

    Previously only called for a ``COMPLETED`` turn — a turn that ended in
    ``FAILED`` wrote no capture at all, so it reached neither memory nor later
    analysis. Callable for either exit so a failed turn is recorded too, with
    ``outcome`` set accordingly.

    Never raises: capture failure must not affect the turn's own outcome.

    Args:
        ctx: Execution context describing the finished (or failed) turn.
        outcome: ``TaskCapture.outcome`` — ``"completed"`` or ``"failed"``.
    """
    if ctx.probe_turn or is_probe_turn():
        # FRE-1886: a probe turn writes no capture. The consolidator reads capture files by
        # date, not by event, so a file that exists reaches shared memory.
        log.info(
            "task_capture_skipped_probe_turn",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            outcome=outcome,
        )
        return
    try:
        from personal_agent.captains_log.capture import TaskCapture, write_capture

        # Calculate duration from metrics summary if available
        duration_ms = None
        if ctx.metrics_summary and "duration_seconds" in ctx.metrics_summary:
            duration_ms = ctx.metrics_summary["duration_seconds"] * 1000

        # Extract tools used and accumulate token counts from steps
        tools_used = []
        cap_prompt_tokens = 0
        cap_completion_tokens = 0
        cap_total_tokens = 0
        cap_llm_calls = 0
        for step in ctx.steps:
            if step.get("type") == "tool_call":
                tool_name = (step.get("metadata") or {}).get("tool_name")
                if tool_name:
                    tools_used.append(tool_name)
            elif step.get("type") == "llm_call":
                meta = step.get("metadata") or {}
                cap_llm_calls += 1
                cap_prompt_tokens += meta.get("prompt_tokens", 0)
                cap_completion_tokens += meta.get("completion_tokens", 0)
                cap_total_tokens += meta.get("tokens", 0)

        # FRE-343: TaskCapture.user_id is non-optional. ExecutionContext.user_id
        # is typed UUID | None for legacy reasons but is always populated in
        # production by the orchestrator from request_user.user_id (which
        # get_request_user always resolves). Pydantic validation catches the
        # None case as a real bug.
        assert ctx.user_id is not None, (
            "ExecutionContext.user_id missing — orchestrator should populate it "
            "from request_user.user_id (FRE-343)"
        )
        capture = TaskCapture(
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            timestamp=datetime.now(timezone.utc),
            user_message=_owner_words(ctx),
            assistant_response=ctx.final_reply,
            steps=cast(list[dict[str, Any]], ctx.steps),
            tools_used=list(set(tools_used)),  # Deduplicate
            duration_ms=duration_ms,
            metrics_summary=ctx.metrics_summary,
            outcome=outcome,
            memory_context_used=bool(ctx.memory_context),
            memory_conversations_found=len(ctx.memory_context) if ctx.memory_context else 0,
            input_tokens=cap_prompt_tokens,
            output_tokens=cap_completion_tokens,
            total_tokens=cap_total_tokens,
            tool_results=ctx.tool_results,
            user_id=ctx.user_id,
            eval_mode=ctx.eval_mode,
            # FRE-674: the value of the conversation, from its session row.
            session_visibility="group" if ctx.session_visibility == "group" else "private",
            # ADR-0125 D3 (FRE-1004). The turn evidence is stamped with the
            # turn's real primary-call count here, at the only point it is
            # known; the record itself still describes call 0 alone.
            recall_admission=(ctx.turn_evidence.recall if ctx.turn_evidence else None),
            assembled_context=(
                ctx.turn_evidence.assembled_context.model_copy(
                    update={"primary_call_count": cap_llm_calls}
                )
                if ctx.turn_evidence
                else None
            ),
            grounding=ctx.grounding_record,
            # FRE-1884: the place of THIS turn, from its own request. Consolidation reads it.
            turn_place=_turn_place_record(ctx),
            evidence_presence=derive_evidence_presence(
                user_message=_owner_words(ctx),
                assistant_response=ctx.final_reply,
                tool_results=ctx.tool_results,
                llm_call_count=cap_llm_calls,
                turn_evidence=ctx.turn_evidence,
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                user_id=ctx.user_id,
            ),
        )
        write_capture(capture)
    except Exception as e:
        # Don't fail the task if capture fails.
        log.warning(
            "capture_write_failed",
            trace_id=ctx.trace_id,
            error=str(e),
            exc_info=True,
        )


def _stop_turn_for_deadline(ctx: ExecutionContext) -> None:
    """Populate ``ctx.final_reply`` for a graceful turn-deadline stop (FRE-973).

    Called from step_llm_call when the turn's wall-clock budget
    (``settings.orchestrator_task_timeout_seconds``) is exhausted, either
    before a call is attempted or mid-call via ``asyncio.wait_for``. This is a
    deliberate, successful early stop — not an error — so unlike
    :func:`_salvage_partial_reply` it always sets a reply (even with no
    ``tool_results`` gathered yet) and appends a ``warning`` step rather than
    an ``error`` one.
    """
    budget = settings.orchestrator_task_timeout_seconds
    if ctx.tool_results or ctx.sub_agent_results or ctx.expansion_skipped_tasks:
        ctx.final_reply = _fallback_reply_from_tool_results(
            ctx,
            lead=(
                f"This turn was stopped early — it exceeded its {budget}s time "
                "budget. Here's what was gathered so far:"
            ),
        )
    else:
        ctx.final_reply = (
            f"This turn was stopped early — it exceeded its {budget}s time budget "
            "before gathering any results."
        )
    ctx.steps.append(
        {
            "type": "warning",
            "description": "Turn wall-clock budget exceeded; stopping early",
            "metadata": {"budget_seconds": budget},
        }
    )
    ctx.turn_stopped_early = True


def _stop_turn_for_lifetime_cap(ctx: ExecutionContext) -> None:
    """Populate ``ctx.final_reply`` for a graceful lifetime-cap stop (ADR-0142 D4a).

    Called when ``settings.orchestrator_turn_lifetime_seconds`` — the absolute,
    unextendable wall-clock cap — is reached, whether between rounds or while a
    constraint pause is in flight (in which case the pause has already resolved
    to its safe default; this only supplies the turn's final reply), or before
    a step the driver loop is about to dispatch (ADR-0143 D4). Distinct
    from :func:`_stop_turn_for_deadline` so telemetry can tell a lifetime-cap
    stop apart from a work-budget stop — the two consumed different budgets.
    """
    budget = settings.orchestrator_turn_lifetime_seconds
    if ctx.tool_results or ctx.sub_agent_results or ctx.expansion_skipped_tasks:
        ctx.final_reply = _fallback_reply_from_tool_results(
            ctx,
            lead=(
                f"This turn was stopped early — it exceeded its {budget}s lifetime "
                "cap. Here's what was gathered so far:"
            ),
        )
    else:
        ctx.final_reply = (
            f"This turn was stopped early — it exceeded its {budget}s lifetime cap "
            "before gathering any results."
        )
    ctx.steps.append(
        {
            "type": "warning",
            "description": "Turn lifetime cap exceeded; stopping early",
            "metadata": {"budget_seconds": budget},
        }
    )
    ctx.turn_stopped_early = True


def _stop_turn_for_cancel(ctx: ExecutionContext) -> None:
    """Populate ``ctx.final_reply`` for a user-initiated Stop (ADR-0076 / FRE-1375).

    Called from :func:`step_llm_call` when the cancel event fires while a primary
    call is in flight, from :func:`step_tool_execution`'s between-rounds
    checkpoint, and from :func:`step_init` when the event fires during a sub-agent
    expansion (FRE-1776). Deliberately never routes back through another ``LLM_CALL`` — AC-3
    requires that pressing Stop cannot itself schedule more model work, which is
    exactly what the old ``force_synthesis_from_limit`` / ``TaskState.LLM_CALL``
    path this replaces used to do.
    """
    if ctx.tool_results or ctx.sub_agent_results or ctx.expansion_skipped_tasks:
        ctx.final_reply = _fallback_reply_from_tool_results(
            ctx,
            lead="Stopped — here's what was gathered before the stop:",
        )
    else:
        ctx.final_reply = "Stopped before gathering any results."
    ctx.steps.append(
        {
            "type": "warning",
            "description": "Turn stopped by user request",
            "metadata": {"reason": "user_cancel"},
        }
    )
    ctx.turn_stopped_early = True


def _local_generation_bound(llm_client: Any) -> int | None:
    """Return the output-token bound of a local primary client, or ``None``.

    FRE-1562: only a local deployment's catalog ``max_tokens`` is a runaway bound
    (ADR-0141 D5). A cloud client's ``max_tokens`` is a billing ceiling that already
    existed. A cloud ``finish_reason == "length"`` takes the FRE-1697 path instead
    (:func:`_cloud_output_cap`).

    Args:
        llm_client: The client that served (or will serve) the primary call.

    Returns:
        The bound in tokens, or ``None`` when the client is not local or declares none.
    """
    if getattr(llm_client, "placement", None) is not Placement.LOCAL:
        return None
    bound = getattr(llm_client, "max_tokens", None)
    return bound if isinstance(bound, int) else None


#: Sent once when a local call is cut at the output limit inside a tool call (FRE-1676).
_CUT_TOOL_CALL_NOTE = (
    "Your last tool call was cut at the output limit, so it did not run. "
    "Split the work into smaller calls. "
    "To make a page or a document, call artifact_draft and let it write the page."
)


def _client_provider(llm_client: object) -> str | None:
    """Return the provider name that a client declares, or ``None`` (FRE-1801).

    Args:
        llm_client: The client that served the call.

    Returns:
        The client's ``provider`` when it is a string, else ``None``.
    """
    provider = getattr(llm_client, "provider", None)
    return provider if isinstance(provider, str) else None


def _log_tool_calls_cut_at_bound(
    ctx: ExecutionContext,
    tool_calls: Sequence[ToolCall],
    *,
    reasoning_length: int,
    span_id: str,
) -> None:
    """Log what a local call was writing when it stopped at its output bound (FRE-1676).

    One event per cut tool call, with the tool name and the sizes of its argument and of the
    reasoning. The argument and reasoning text never reach the log: the argument can hold a
    whole page or a secret.

    Args:
        ctx: Execution context. ``ctx.answering_model_key`` names the deployment.
        tool_calls: The tool calls of the cut response.
        reasoning_length: Length in characters of the response's reasoning trace.
        span_id: This step's span id.
    """
    for call in tool_calls:
        log.warning(
            PRIMARY_TOOL_CALL_CUT_AT_BOUND,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            deployment=ctx.answering_model_key,
            tool_name=call["name"],
            argument_length=argument_length(call["arguments"]),
            reasoning_length=reasoning_length,
        )


def _stop_turn_for_length_bound(
    ctx: ExecutionContext, *, bound: int, tokens_generated: int, span_id: str
) -> None:
    """End the turn after a local primary generation stopped on its bound (FRE-1562).

    The reply says the model's reply ran too long. It does not say "timed out" or
    "the request was large", because neither happened. Like :func:`_stop_turn_for_cancel`,
    it never routes back through another ``LLM_CALL``: ``turn_stopped_early`` also skips
    grounding verification, whose enforce-mode retry would issue exactly that call.

    Args:
        ctx: Execution context. ``ctx.answering_model_key`` names the deployment.
        bound: The ``max_tokens`` the request carried.
        tokens_generated: Completion tokens the server reported for the call.
        span_id: This step's span id, for the log event.
    """
    # llama-server also reports "length" when the context window fills. Name the bound only
    # when the call reached it, so the reply never states a limit that did not apply.
    reached = (
        f"It reached the limit of {bound:,} tokens before it finished."
        if tokens_generated >= bound
        else "It stopped before it finished."
    )
    lead = f"Stopped — the model's reply ran too long. {reached}"
    if ctx.tool_results or ctx.sub_agent_results or ctx.expansion_skipped_tasks:
        ctx.final_reply = _fallback_reply_from_tool_results(
            ctx, lead=f"{lead} Here is what was gathered before it stopped:"
        )
    else:
        ctx.final_reply = f"{lead} Ask for a shorter answer or a narrower question."
    log.warning(
        PRIMARY_GENERATION_HIT_BOUND,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        deployment=ctx.answering_model_key,
        bound=bound,
        tokens_generated=tokens_generated,
    )
    ctx.steps.append(
        {
            "type": "warning",
            "description": "Model reply reached its output bound; stopping the turn",
            "metadata": {
                "reason": "generation_bound",
                "deployment": ctx.answering_model_key,
                "bound": bound,
                "tokens_generated": tokens_generated,
            },
        }
    )
    ctx.turn_stopped_early = True


def _cloud_output_cap(llm_client: Any) -> int | None:
    """Return the output-token cap of a cloud primary client, or ``None`` (FRE-1697).

    The counterpart of :func:`_local_generation_bound`. A local deployment keeps its own
    FRE-1562 handling of a ``length`` stop, so this returns ``None`` for it.

    Args:
        llm_client: The client that served (or will serve) the primary call.

    Returns:
        The cap in tokens, or ``None`` when the client is not cloud or declares none.
    """
    if getattr(llm_client, "placement", None) is not Placement.CLOUD:
        return None
    cap = getattr(llm_client, "max_tokens", None)
    return cap if isinstance(cap, int) else None


def _output_cap_cause(
    raw_tool_calls: Sequence[ToolCall], response_content: str, *, cite_only_retry: bool
) -> Literal["reasoning_only", "tool_call_cut"] | None:
    """Name why a cloud call that stopped on its output cap gave no usable result (FRE-1697).

    Reads the raw tool calls, before the cite-only filter drops them, so a capped cite-only
    response that wrote a tool call is not mistaken for a reasoning-only one.

    Args:
        raw_tool_calls: The tool calls of the response, as the client returned them.
        response_content: The response text.
        cite_only_retry: Whether the call was a grounding cite-only retry (its tool calls never run).

    Returns:
        ``tool_call_cut`` when a tool call was being written, ``reasoning_only`` when the call
        wrote neither text nor a tool call, ``None`` when the response holds usable answer text.
    """
    has_text = bool(response_content.strip())
    if raw_tool_calls and (not cite_only_retry or not has_text):
        return "tool_call_cut"
    if not raw_tool_calls and not has_text:
        return "reasoning_only"
    return None


def _log_output_cap_reached(
    ctx: ExecutionContext,
    *,
    cause: str,
    cap: int,
    response: "LLMResponse",
    raw_tool_calls: Sequence[ToolCall],
    span_id: str,
) -> None:
    """Log one ``primary_output_cap_reached`` event (FRE-1697).

    Carries the cause, the cap, the sizes and the tool names. The reasoning and the argument
    text never reach the log: an argument can hold a whole page or a secret.

    Args:
        ctx: Execution context. ``ctx.answering_model_key`` names the deployment.
        cause: ``reasoning_only`` or ``tool_call_cut``.
        cap: The output-token cap of the deployment.
        response: The capped response.
        raw_tool_calls: The tool calls of the response, as the client returned them.
        span_id: This step's span id.
    """
    usage = response.get("usage") or {}
    log.warning(
        PRIMARY_OUTPUT_CAP_REACHED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        deployment=ctx.answering_model_key,
        cause=cause,
        output_cap=cap,
        tokens_generated=usage.get("completion_tokens"),
        reasoning_tokens=usage.get("reasoning_tokens"),
        tool_names=[call["name"] for call in raw_tool_calls],
    )


def _fail_turn_on_output_cap(
    ctx: ExecutionContext,
    *,
    cause: str,
    cap: int,
    tokens_generated: int,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
) -> TaskState:
    """End the turn as failed after a cloud call spent its output cap (FRE-1697).

    Takes the failed-turn path that :func:`step_llm_call` takes for a model error: the
    classified reason names the output limit, gathered tool results are kept in the reply, and
    the capture is written with ``outcome="failed"``. The capped response never enters history.

    Args:
        ctx: Execution context.
        cause: ``reasoning_only`` or ``tool_call_cut``.
        cap: The output-token cap of the deployment.
        tokens_generated: Completion tokens the provider reported for the call.
        model_role: The role the call used.
        trace_ctx: Trace context, for the planning event's parent span id.
        span_id: This step's span id.

    Returns:
        ``TaskState.FAILED``.
    """
    error = LLMOutputCapReached(
        f"the call stopped at its output cap ({cause})", cap=cap, tokens=tokens_generated
    )
    return _fail_turn_with_error(
        ctx,
        error,
        lead="The model reached its output limit before it could finish, but here's what I gathered:",
        cause=cause,
        model_role=model_role,
        trace_ctx=trace_ctx,
        span_id=span_id,
    )


def _fail_turn_with_error(
    ctx: ExecutionContext,
    error: Exception,
    *,
    lead: str,
    cause: str,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
) -> TaskState:
    """End the turn as failed after a model call that succeeded but gave no usable result.

    The failed-turn path of FRE-1697, shared with FRE-1801: the error is classified, gathered
    tool results and helper reports are kept in the reply, and the capture is written with
    ``outcome="failed"``. The unusable response never enters history.

    Args:
        ctx: Execution context.
        error: The turn's error.
        lead: Opening line of the salvaged reply.
        cause: Short name of the cause, recorded on the step.
        model_role: The role the call used.
        trace_ctx: Trace context, for the planning event's parent span id.
        span_id: This step's span id.

    Returns:
        ``TaskState.FAILED``.
    """
    from personal_agent.error_classification import classify_error

    ctx.error = error
    classified = _salvage_partial_reply(ctx, classify_error(error), lead=lead)
    ctx.classified_error = classified
    ctx.steps.append(
        {
            "type": "warning",
            "description": f"LLM call failed: {classified.reason}",
            "metadata": {
                "error": classified.reason,
                "error_type": type(error).__name__,
                "error_category": classified.category,
                "span_id": span_id,
                "cause": cause,
            },
        }
    )
    log.info(
        STEP_PLANNING_COMPLETED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
        status="error",
        error_type=type(error).__name__,
        error_category=classified.category,
    )
    return TaskState.FAILED


def _log_planning_completed(
    ctx: ExecutionContext,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
    status: str,
    next_state: str,
) -> None:
    """Log the ``step_planning_completed`` event of a broken-tool-call exit (ADR-0074 §I3).

    Args:
        ctx: Execution context.
        model_role: The role the call used.
        trace_ctx: Trace context, for the parent span id.
        span_id: This step's span id.
        status: The branch taken.
        next_state: The state the turn moves to.
    """
    log.info(
        STEP_PLANNING_COMPLETED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
        status=status,
        next_state=next_state,
    )


def _handle_broken_tool_call_reply(
    ctx: ExecutionContext,
    *,
    content_length: int,
    provider: str | None,
    cite_only_retry: bool,
    forced_answer: bool,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
) -> TaskState:
    """Decide what a primary reply that holds only unreadable tool-call text becomes (FRE-1801).

    The reply is neither a tool call nor an answer, so it never enters history. The first one in
    a turn returns to the model once, with a note. A second one fails the turn on the path of
    :func:`_fail_turn_on_output_cap`, and the reply keeps the helper reports and tool results.
    A grounding cite-only retry cannot call a tool, so it gets no note: the answer that the
    retry was to repair stays the answer.

    Args:
        ctx: Execution context.
        content_length: Length of the broken reply, in characters.
        provider: The provider of the deployment that answered, when known.
        cite_only_retry: Whether the call was a grounding cite-only retry.
        forced_answer: Whether the call was a forced last answer with the tools withdrawn. The
            one return to the model is then forced too, with the tools withdrawn again.
        model_role: The role the call used.
        trace_ctx: Trace context, for the planning event's parent span id.
        span_id: This step's span id.

    Returns:
        ``LLM_CALL`` for the one return to the model, ``SYNTHESIS`` when a cite-only retry keeps
        its earlier answer, else ``FAILED``.
    """
    attempt = ctx.broken_tool_call_retries + 1
    log.warning(
        BROKEN_TOOL_CALL_REPLY,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        deployment=ctx.answering_model_key,
        provider=provider,
        model_role=model_role.value,
        attempt=attempt,
        content_length=content_length,
        cite_only_retry=cite_only_retry,
    )
    if cite_only_retry:
        earlier = ctx.reply_before_cite_retry
        if earlier is not None:
            ctx.final_reply = earlier
            ctx.reply_before_cite_retry = None
            _log_planning_completed(
                ctx, model_role, trace_ctx, span_id, "broken_tool_call_kept_answer", "synthesis"
            )
            return TaskState.SYNTHESIS
    elif ctx.broken_tool_call_retries == 0:
        ctx.broken_tool_call_retries += 1
        if forced_answer:
            ctx.force_synthesis_retry = True
        _deliver_note(ctx, BROKEN_TOOL_CALL_NOTE)
        _log_planning_completed(
            ctx, model_role, trace_ctx, span_id, "broken_tool_call_retry", "llm_call"
        )
        return TaskState.LLM_CALL
    lead = "The model wrote a broken tool call instead of an answer, but here's what I gathered:"
    if ctx.tool_results and (ctx.sub_agent_results or ctx.expansion_skipped_tasks):
        # The tool-result fallback drops helper reports when the primary also ran tools. This
        # reply must keep them: they are the work that the broken reply would have summed up.
        lead = _fallback_reply_from_sub_agent_results(ctx, lead=lead)
    return _fail_turn_with_error(
        ctx,
        LLMBrokenToolCall("the model wrote a tool call as text and no answer"),
        lead=lead,
        cause="broken_tool_call",
        model_role=model_role,
        trace_ctx=trace_ctx,
        span_id=span_id,
    )


def _answer_calls_not_run(
    ctx: ExecutionContext,
    assistant_message: dict[str, Any],
    *,
    code: DispatchCode,
    message: str,
    next_action: str,
    retryable: bool,
    error: str,
) -> None:
    """Answer each tool call of an assistant message with a result that says it did not run.

    The assistant message is already in history, so each of its calls needs a result before the
    model is called again: every cloud API refuses a history with an unanswered call. None of the
    calls runs. Each answer is recorded as a failed invocation that never reached dispatch, and
    logs ``executed=False``, so nothing counts it as an executed tool (FRE-947).

    Args:
        ctx: Execution context. The answers are appended to ``messages``, in call order.
        assistant_message: The assistant message that carries the calls.
        code: The failure code of every answer.
        message: What happened, for the model. ``{name}`` stands for the tool name.
        next_action: What the model does next. ``{name}`` stands for the tool name.
        retryable: Whether the same call can succeed later.
        error: Why the call never ran, for the invocation record.
    """
    for call in assistant_message["tool_calls"]:
        name = call["function"]["name"]
        ctx.messages.append(
            {
                "tool_call_id": call["id"],
                "role": "tool",
                "name": name,
                "content": undispatched_failure(
                    name,
                    dispatch_error(
                        code,
                        message.format(name=name),
                        retryable=retryable,
                        next_action=next_action.format(name=name),
                    ),
                    trace_id=ctx.trace_id,
                ),
            }
        )
        _record_undispatched_invocation(
            ctx, tool_name=name, arguments=call["function"]["arguments"], error=error
        )


def _answer_pending_calls_at_limit(ctx: ExecutionContext, *, limit: str) -> None:
    """Answer the tool calls that a limit stopped before they ran (FRE-1865).

    The tool-limit gate and the spend gate fire after the model wrote its calls and before they
    run, so the last message is an assistant message with unanswered calls. The forced-synthesis
    prompt then has no tool result to ride on, and a ``user`` message after that assistant message
    makes the Qwen templates drop its reasoning (FRE-1524). Each call gets a result that says
    plainly that it did NOT run. The prompt rides on the last of them.

    Args:
        ctx: Execution context. Unchanged when its last message holds no tool calls.
        limit: Which limit fired, in words for the model, such as ``"tool call limit"``.
    """
    last = ctx.messages[-1] if ctx.messages else None
    if last is None or last.get("role") != "assistant" or not last.get("tool_calls"):
        return
    _answer_calls_not_run(
        ctx,
        last,
        code="limit_reached",
        message=f"{{name}} did NOT run: the {limit} for this turn was reached before it started. "
        "This is not a result of {name}.",
        next_action="Do not call {name} again. Answer from the results already gathered.",
        retryable=False,
        error=f"the {limit} was reached before the call ran",
    )


def _answer_cut_tool_calls(
    ctx: ExecutionContext,
    assistant_message: dict[str, Any],
    *,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
) -> TaskState:
    """Answer each tool call of a cloud response that the output cap cut, then return to the model.

    The assistant message is already in history, so each of its calls needs a result. None of the
    calls runs: the last one is cut, and its arguments cannot be trusted (FRE-1697). Unlike a
    missing-parameter failure, the result says why: the output was cut.

    Args:
        ctx: Execution context. The assistant message is its last message.
        assistant_message: The assistant message that carries the cut tool calls.
        model_role: The role the call used.
        trace_ctx: Trace context, for the planning event's parent span id.
        span_id: This step's span id.

    Returns:
        ``TaskState.LLM_CALL``.
    """
    _answer_calls_not_run(
        ctx,
        assistant_message,
        code="output_cut",
        message="Your last response was cut at the output limit while it wrote {name}, "
        "so {name} did not run.",
        next_action="Call {name} again. Keep your reasoning short and the arguments small.",
        retryable=True,
        error="the response was cut at the output limit",
    )
    log.info(
        STEP_PLANNING_COMPLETED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
        status="output_cap_retry",
        next_state="llm_call",
    )
    return TaskState.LLM_CALL


def _select_no_tool_final_reply(
    ctx: ExecutionContext, response_content: str, reasoning_trace: str | None
) -> str:
    """Choose the final reply for a turn that produced no tool calls.

    Priority: the model's content, then a substantive reasoning trace, then the
    tool-results fallback. Thinking models (Qwen3.6) can emit the entire answer in
    the reasoning/thinking channel with empty content — notably on vision turns
    (ADR-0101) — which otherwise collapses to a generic "Task completed"
    (FRE-734 Defect 2). The reasoning trace is surfaced ONLY when content is empty,
    so it is the answer itself, not internal scratchpad shadowing a real answer.

    Args:
        ctx: Execution context (its ``tool_results`` feed the final fallback).
        response_content: The model's cleaned content for this turn (may be empty).
        reasoning_trace: The model's thinking/reasoning text, if any.

    Returns:
        The user-facing reply string.
    """
    if response_content:
        return response_content
    trace = (reasoning_trace or "").strip()
    if trace:
        return trace
    return _fallback_reply_from_tool_results(ctx)


# FRE-484: minimal placeholder so Anthropic accepts a forced-synthesis call whose
# history references tools, when the active mode currently exposes no tool defs.
# Never invoked — tool_choice is pinned to "none".
_SYNTHESIS_PLACEHOLDER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "noop",
        "description": (
            "Placeholder so Anthropic accepts a no-tool synthesis call whose "
            "history references tools. Never invoked (tool_choice is 'none')."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


def _transcript_has_tool_blocks(messages: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if the transcript already contains tool_use/tool_result blocks.

    Anthropic requires ``tools=`` on any request whose message history references
    tools (assistant ``tool_calls`` or ``role="tool"`` results), even for a no-tool
    synthesis call (FRE-484).

    Args:
        messages: Conversation messages in OpenAI format.

    Returns:
        True if any message carries assistant ``tool_calls`` or is a tool result.
    """
    for msg in messages:
        if msg.get("role") == "tool" or msg.get("tool_calls"):
            return True
    return False


def _forced_synthesis_tool_overrides(
    *,
    llm_client: "LiteLLMClient",
    model_role: ModelRole,
    messages: Sequence[Mapping[str, Any]],
    tool_defs: Sequence[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Resolve ``(tools, tool_choice)`` for a forced-synthesis model call.

    The forced-synthesis path normally drops ``tools=`` so the model answers from
    gathered results. On some backends, a transcript with tool blocks requires
    ``tools=`` to remain present (ADR-0149 AC-6). When cache retention is enabled
    for the backend, keep the tool list and pin ``tool_choice="none"`` so synthesis
    still happens. Otherwise drop tools per the prior behavior.

    Args:
        llm_client: The LLM client instance to check cache capability.
        model_role: The model role to resolve dialect for cache capability check.
        messages: Current conversation messages (OpenAI format).
        tool_defs: Tool definitions for the active mode, or ``None``.

    Returns:
        ``(tools, tool_choice)``. When cache retention is enabled, returns
        ``(tool_defs or placeholder, "none")`` to keep the prompt cache.
        Otherwise returns ``(None, None)`` and logs a cache miss declaration.
    """
    dialect = llm_client.dialect_for_role(model_role)
    if synthesis_retains_tools(dialect) and _transcript_has_tool_blocks(messages):
        tools = list(tool_defs) if tool_defs else [dict(_SYNTHESIS_PLACEHOLDER_TOOL)]
        return tools, "none"
    if synthesis_retains_tools(dialect):
        log.warning(
            "forced_synthesis_cache_miss_declared",
            trace_id=None,
            dialect=dialect,
            reason="tool_definitions_unavailable",
        )
    return None, None


def _keep_note(ctx: ExecutionContext, content: str) -> "TurnNote | None":
    """Keep the text of an accepted tool-call reply as a note of the turn (FRE-1953).

    The text passes the same filter as the answer: no reasoning, no tool-call markup. A blank
    text and an exact repeat of the previous note make no note. The log line holds counts only.

    Args:
        ctx: Execution context.
        content: The content of the reply.

    Returns:
        The note, or ``None`` when the text is no note or the turn records none.
    """
    from personal_agent.transport.turn_summary import record_turn_note  # noqa: PLC0415

    text = clean_note_text(content)
    note = record_turn_note(text) if text else None
    if note is not None:
        log.info(
            "turn_note_kept",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            note_chars=len(note.text),
            tools_before=note.tools_before,
        )
    return note


def _unwrap_embedded_response_json(response_content: str) -> str:
    """Best-effort: unwrap models that emit router-style JSON with a `response` field."""
    candidate = response_content.strip()
    if not candidate:
        return response_content

    # Remove markdown code fences if present
    if candidate.startswith("```"):
        lines = candidate.split("\n")
        if len(lines) >= 3:
            candidate = "\n".join(lines[1:-1]).strip()

    if not (candidate.startswith("{") and candidate.endswith("}")):
        return response_content

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return response_content

    if isinstance(data, dict):
        embedded = data.get("response")
        if isinstance(embedded, str) and embedded.strip():
            return embedded.strip()

    return response_content


def _get_tool_execution_layer() -> ToolExecutionLayer:
    """Get or create the global tool execution layer.

    The primary layer carries the AG-UI transport so an approval-required tool can
    ask the owner (FRE-1535). The transport holds no state: it reaches the session's
    WebSocket through module-level registries, so one instance serves every session.

    Returns:
        ToolExecutionLayer instance with MVP tools registered.
    """
    global _tool_execution_layer
    if _tool_execution_layer is None:
        global _tool_registry
        if _tool_registry is None:
            _tool_registry = get_default_registry()
        from personal_agent.transport.agui.transport import AGUITransport  # noqa: PLC0415

        _tool_execution_layer = ToolExecutionLayer(_tool_registry, transport=AGUITransport())
    return _tool_execution_layer

    # Graceful degradation: continue without MCP


# ============================================================================
# Helper Functions for Routing
# ============================================================================


def _determine_initial_model_role(ctx: ExecutionContext) -> ModelRole:
    """Determine initial model role based on channel.

    All channels route to PRIMARY (ADR-0033). Coding tasks no longer have a
    dedicated local model role — the primary agent handles them, or starts a
    development job with ``start_dev_job``.

    Args:
        ctx: Execution context.

    Returns:
        Initial model role to use.
    """
    return ModelRole.PRIMARY


def _resolve_vision_routing_key(ctx: ExecutionContext, role_name: str) -> str:
    """Resolve the model config key for this role, enforcing vision capability.

    No-op (returns the profile-resolved key unchanged) when the turn carries no
    raster-image attachment. Otherwise resolves the pinned ``vision`` role
    (ADR-0121 §5, FRE-920) unconditionally — no per-attachment override, no
    profile, no escalation choice. Vision has exactly one model.

    Args:
        ctx: Execution context carrying ``attachments`` (FRE-661).
        role_name: The model role string (e.g. "primary").

    Returns:
        The model config key to use for this call.

    Raises:
        AttachmentUnsupportedError: The pinned ``vision`` deployment does not
            support vision — a config-drift guard, not a routing choice.
    """
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
    from personal_agent.config.selection import get_current_selection  # noqa: PLC0415
    from personal_agent.exceptions import AttachmentUnsupportedError
    from personal_agent.orchestrator.attachment_resolution import RASTER_CONTENT_TYPES

    image_attachments = [a for a in ctx.attachments if a.content_type in RASTER_CONTENT_TYPES]
    if not image_attachments:
        # Must return a real DEPLOYMENT key: callers look the result up in the
        # catalog, and the bare role name stopped being a key under ADR-0121.
        return resolve_role_target(role_name, model_key=get_current_selection(role_name))[0]

    key, model_def = resolve_role_target("vision")
    if model_def is not None and model_def.supports_vision:
        return key
    raise AttachmentUnsupportedError(
        "This turn includes an image, but the configured vision model does not support vision."
    )


def _resolve_document_routing_key(
    ctx: ExecutionContext, role_name: str
) -> tuple[str, Literal["native_pdf", "rasterize"]]:
    """Resolve the model config key + Tier-2 delivery mode for a document turn.

    Called only when a PDF attachment has already been classified Tier 2
    (ADR-0102 §1) — never eagerly for a turn whose documents may resolve to
    Tier 1 (text), which must work on any model. Resolves the pinned ``vision``
    role (ADR-0121 §5, FRE-920) unconditionally, same as
    ``_resolve_vision_routing_key`` — no per-attachment override, no profile.
    Any raster image also present in this turn requires ``supports_vision``
    regardless of the document's own ``supports_pdf_document`` capability
    (ADR-0102 §3).

    Args:
        ctx: Execution context carrying ``attachments`` (FRE-661).
        role_name: Unused since T5 pinned vision unconditionally; kept for
            call-site symmetry with ``_resolve_vision_routing_key``.

    Returns:
        ``(model_config_key, tier2_delivery)``.

    Raises:
        AttachmentUnsupportedError: The pinned ``vision`` deployment cannot
            serve the document (and any co-present image) at the required
            capability.
    """
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
    from personal_agent.exceptions import AttachmentUnsupportedError
    from personal_agent.orchestrator.attachment_resolution import RASTER_CONTENT_TYPES

    needs_vision = any(a.content_type in RASTER_CONTENT_TYPES for a in ctx.attachments)

    key, model_def = resolve_role_target("vision")
    if model_def is not None and not (needs_vision and not model_def.supports_vision):
        if model_def.supports_pdf_document:
            return key, "native_pdf"
        if model_def.supports_vision:
            return key, "rasterize"

    raise AttachmentUnsupportedError(
        "This turn includes a document, but the configured vision model does not support it."
    )


def _client_mode_name(llm_client: Any) -> str | None:
    """Return the catalog mode an LLM client requests, or ``None`` when it has none (ADR-0157 D8).

    ``with_requested_mode`` writes the requested mode into the definition's ``default_mode``,
    so that field is the mode the client sends. The ``isinstance`` check keeps a test double's
    auto-generated attribute out of the record.

    Args:
        llm_client: The client built for this pass.

    Returns:
        The mode name, or ``None``.
    """
    from personal_agent.llm_client.models import ModelDefinition  # noqa: PLC0415

    model_def = getattr(llm_client, "model_def", None)
    return model_def.default_mode if isinstance(model_def, ModelDefinition) else None


def _effective_attachment_routing_key(ctx: ExecutionContext, role_name: str) -> str:
    """Resolve the single effective model key for this turn's attachments.

    Prefers a document-driven routing decision already made at turn assembly
    (``ctx.document_effective_model_key``, set only when a PDF actually
    classified Tier 2 — FRE-684) over independently recomputing image-only
    vision routing, so a document-forced escalation doesn't leave an
    image-only routing check looking at a stale (pre-escalation) key.

    Args:
        ctx: Execution context.
        role_name: The model role string (e.g. "primary").

    Returns:
        The model config key to use for this call.

    Raises:
        AttachmentUnsupportedError: No reachable model can serve the turn's
            attachments (only possible via the image-only fallback path —
            a document-driven failure already raised during turn assembly).
    """
    return ctx.document_effective_model_key or _resolve_vision_routing_key(ctx, role_name)


async def _maybe_confirm_attachment_cost(
    ctx: ExecutionContext,
    resolved_blocks: Sequence[dict[str, Any]],
    native_pdf_page_count: int = 0,
) -> bool:
    """Pre-flight cloud-attachment cost gate (ADR-0101 §8b / FRE-691, ADR-0102 §7b / FRE-686).

    When a turn's resolved attachment blocks route to a *priced cloud* model and the
    pre-flight estimate exceeds ``attachment_cost_confirmation_threshold_usd``, ask the
    user to confirm before any spend (mirrors the §6 disclose-on-alter pattern). The
    gate is **per-turn**: one confirmation authorises the whole turn's cloud-vision
    usage — the per-call ADR-0065 reservation still independently caps every call, so a
    multi-call turn cannot exceed the budget under one confirmation.

    Local/free routing, an unpriced model, or an under-threshold estimate proceed
    silently. A routing error is deferred to ``step_llm_call`` (which surfaces it as
    today) rather than handled here.

    Args:
        ctx: Execution context (carries attachments, session/trace identity, reply).
        resolved_blocks: The turn's resolved image-like content blocks (raw image
            attachments plus any rasterized document pages — both are ``image_url``
            blocks priced identically).
        native_pdf_page_count: Total pages delivered via a native-PDF ``document``
            block this turn (ADR-0102 §7b / FRE-686). A single ``document`` block
            can represent many pages, so this is priced separately from
            ``resolved_blocks`` rather than by block count. ``0`` for turns with no
            native-PDF delivery.

    Returns:
        ``True`` to proceed with the turn; ``False`` to stop with no model call
        (``ctx.final_reply`` is set to the estimate + proceed/keep-local prompt).
    """
    from decimal import Decimal

    from personal_agent.config.model_loader import load_model_config
    from personal_agent.exceptions import AttachmentUnsupportedError
    from personal_agent.llm_client.message_content import (
        DOCUMENT_NATIVE_PAGE_TOKEN_ESTIMATE,
        IMAGE_BLOCK_TOKEN_ESTIMATE,
    )
    from personal_agent.orchestrator.attachment_cost import estimate_attachment_cloud_cost_usd

    # FRE-749: Early guard — if cost already confirmed (pending re-injection), skip gate entirely
    if ctx.attachment_cost_confirmed:
        return True

    try:
        effective_key = _effective_attachment_routing_key(ctx, ModelRole.PRIMARY.value)
    except AttachmentUnsupportedError:
        # Routing can't serve this attachment — let step_llm_call raise it as today.
        return True

    catalog = load_model_config()
    model_def = catalog.models.get(effective_key)
    input_price = model_def.input_cost_per_token if model_def is not None else None
    if (
        model_def is None
        or catalog.placement_of(effective_key) is Placement.LOCAL
        or not input_price
    ):
        # Local/free or unpriced — nothing to gate.
        ctx.attachment_cost_confirmed = True
        return True

    price = Decimal(str(input_price))
    estimate = estimate_attachment_cloud_cost_usd(
        block_count=len(resolved_blocks),
        per_block_tokens=IMAGE_BLOCK_TOKEN_ESTIMATE,
        input_price_per_token=price,
    )
    if native_pdf_page_count:
        estimate += estimate_attachment_cloud_cost_usd(
            block_count=native_pdf_page_count,
            per_block_tokens=DOCUMENT_NATIVE_PAGE_TOKEN_ESTIMATE,
            input_price_per_token=price,
        )
    threshold = Decimal(str(settings.attachment_cost_confirmation_threshold_usd))

    if estimate <= threshold:
        ctx.attachment_cost_confirmed = True
        return True

    description_parts = []
    if resolved_blocks:
        description_parts.append(f"{len(resolved_blocks)} attachment(s)")
    if native_pdf_page_count:
        description_parts.append(f"{native_pdf_page_count} document page(s)")
    description = " and ".join(description_parts)

    decision = await _maybe_pause_for_constraint(
        session_id=ctx.session_id,
        trace_id=ctx.trace_id,
        user_id=ctx.user_id,
        constraint="attachment_cost",
        context=(
            f"This turn sends {description} to the cloud model, estimated "
            f"${estimate:.4f}. Proceed on cloud, or keep it local and free?"
        ),
        allow_preference=False,
        ctx=ctx,
    )
    # ADR-0142 D4a (FRE-1392): the lifetime cap can bind while this pause is in
    # flight — stop immediately rather than logging/persisting pending-confirmation
    # state for a turn that is already ending.
    if ctx.turn_stopped_early:
        return False
    log.info(
        "attachment_cost_gate_decision",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        block_count=len(resolved_blocks),
        native_pdf_page_count=native_pdf_page_count,
        estimate_usd=float(estimate),
        threshold_usd=float(threshold),
        model=effective_key,
        decision=decision,
    )

    if decision == "proceed_cloud":
        ctx.attachment_cost_confirmed = True
        return True

    # keep_local / timeout / no active WS: no cloud spend this turn. Persist the
    # pending confirmation to durable session storage so an affirmative reply on
    # the *next* turn (a separate request) can re-inject the image (FRE-749).
    from dataclasses import asdict

    from personal_agent.orchestrator.types import PendingCloudAttachmentConfirmation

    pending = PendingCloudAttachmentConfirmation(
        attachments=ctx.attachments,
        cloud_vision_model_key=effective_key,
        estimate_usd=float(estimate),
        created_at=time.time(),
        ttl_seconds=600,  # 10-minute TTL for pending confirmation
        original_trace_id=ctx.trace_id,
    )
    await _save_pending_cloud_confirmation(ctx.session_id, asdict(pending), trace_id=ctx.trace_id)
    log.info(
        "pending_cloud_confirmation_saved",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        estimate_usd=float(estimate),
        ttl_seconds=600,
    )

    ctx.final_reply = (
        f"This turn's {description} would cost about "
        f"${estimate:.4f} on the cloud model — above your "
        f"${float(threshold):.2f} confirmation threshold — so I didn't send anything. "
        "Reply to confirm if you'd like me to proceed on the cloud, or keep it local "
        "and free."
    )
    return False


_MAX_RENDERED_ENTITIES = 15
"""Rank cap on described entities (pre-existing, FRE-374 D1).

Bounds broad recall's ``limit=20`` (``request_gateway/context.py``). Retained
deliberately by FRE-1010 as an explicit non-goal: it was not the reported mechanism
(the observed turn had five candidates) and its drop is already recordable.
"""

_MAX_RENDERED_EPISODES = 5
"""Cardinality bound on rendered episodes (FRE-1010).

Restates, at render time, the bound every episode producer already enforces
upstream — gateway proactive ``proactive_memory_max_injected_items=5``, gateway
entity-match ``limit=5``, legacy entity-match ``limit=5``. It therefore cannot bite
on any current path; it exists so a future producer cannot quietly unbound the
volatile tail on the legacy path, which has no token budget.
"""

_MAX_RENDERED_STANCES = _MAX_RENDERED_ENTITIES
"""Rank cap on rendered stances (ADR-0126 T1).

Deliberately the *same* constant as _MAX_RENDERED_ENTITIES, not an independent value: a
stance is only ever fetched for an entity the recall path already selected, so its
rendered prefix must never exceed what the entity prefix already bounds — an independent
cap value could select a stance subset misaligned with which entities actually render,
which would make this an unstated second relevance decision (the one thing ADR-0126
forbids).
"""

_MAX_RENDERED_BEHAVIOURAL_STANCES = 12
"""Cap fixed by ADR-0126 AC-7 (T2): the curated behavioural set holds at most 12 stances.

Unlike _MAX_RENDERED_STANCES (T1), this is not inherited from another producer's bound
-- there is no recall selection this layer rides on (D2: always-present, not gated on
entity recall). It restates AC-7's own ceiling directly, so a curated-set edit that
quietly grew past 12 stays bounded by construction here even before a test assertion
catches it. Raising it requires amending ADR-0126.
"""

_MAX_ITEM_CHARS = 1000
"""Per-item character bound on rendered memory content (FRE-1010).

The volatile tail sits *outside* the prompt cache by construction (ADR-0081 §D2 —
every cache breakpoint precedes it), so each character here is a fresh input token
on **every** turn, never amortised. The legacy recall path has no token budget, and
its episode ``summary`` is a stored digest with no inherent length bound, so the
bound is applied here by construction rather than shipped-and-watched — ADR-0078's
cache-erosion instrument cannot detect the problem (FRE-1008: the static-prefix and
dynamic prompt hashes are computed from the same input).

Set **above** the largest upstream value so it never double-truncates: gateway
entity-match writes ``mark_truncated(..., 800)`` (``request_gateway/context.py``),
i.e. up to 800 chars plus a ~26-char marker. Also ≈ ADR-0124's ~250-token digest
target. Truncation that does bite is marked, never silent (ADR-0125 D5).
"""


_DEICTIC_USER_RE = re.compile(r"\bthe user\b", re.IGNORECASE)
"""Matches a stored description that refers to "the user" (FRE-1150).

Such a description is **deictic**: it only means something relative to the conversation
it was extracted from, but it is stored globally and rendered to every reader. The
incident entity — ``Susan: The user's stated name in the conversation.`` — is this class,
and read by a different user it asserts their name is Susan. Measured 2026-08-05: 202 of
6,220 described entities, of which only 26 retain the turn provenance a backfill would
need, so 176 cannot be repaired in the data and must be handled at render.
"""

_DEICTIC_DISAMBIGUATION = (
    ' (in this note "the user" means whoever that earlier conversation was with,'
    " not necessarily the person you are assisting now)"
)
"""Clarifier appended to a deictic description, at the point of the conflict.

Deliberately narrow. Applied to every entity line, it would tax the 96.8% of
descriptions that are not deictic — measured on the 27B, a blanket tag costs ~122s per
turn against ~68s without it — for no benefit, since a non-deictic description makes no
claim about the reader. It also does not remove or reorder the item: the claim stays
admitted, rendered and in position, which the ticket requires (cross-user scoping is
FRE-674's, not this ticket's).
"""


def _entity_line(item: dict[str, Any], identifier: str | None = None) -> str:
    """Render one described entity.

    A description that says "the user" is disambiguated in place (FRE-1150), so a fact
    about somebody else's conversation cannot read as a statement about the connected
    user. Applied after truncation so the clarifier can never itself be truncated away.

    The mention count is read as ``mention_count`` first and legacy ``mentions``
    second: three of the four producers write ``mention_count``
    (``memory/proactive.py``, ``request_gateway/context.py`` ×2) and only
    ``_format_broad_recall`` writes ``mentions``, so reading one key alone rendered a
    fabricated "(mentioned 1x)" for every gateway-sourced entity. When neither key is
    present the clause is omitted rather than defaulted — an absent count is absent,
    not one.

    Args:
        item: The entity item to render.
        identifier: This entity's citation identifier (ADR-0138 D3(a), FRE-1296), or
            None to render without one — the entity was never registered as a source.
    """
    description = mark_truncated((item.get("description") or "").strip(), _MAX_ITEM_CHARS)
    if _DEICTIC_USER_RE.search(description):
        description += _DEICTIC_DISAMBIGUATION
    line = f"- [{item.get('entity_type', '')}] {item.get('name', '')}: {description}"
    count = item.get("mention_count", item.get("mentions"))
    if count is not None:
        line += f" (mentioned {count}x)"
    # FRE-1918: the stored dates, never the current time. An entity without them shows none.
    seen = seen_clause(item.get("first_seen"), item.get("last_seen"))
    if seen:
        line += f" ({seen})"
    if identifier:
        line += f" [{identifier}]"
    return line


def _episode_text(item: dict[str, Any]) -> str:
    """The renderable text of one episode, bounded and marked.

    ``or`` rather than ``dict.get`` defaults deliberately: a payload carrying
    ``summary=None`` must fall back to the user message, not render the string
    ``"None"``. Each candidate is stripped *before* the fallback, so a
    whitespace-only summary also falls through — otherwise ``" "`` is truthy and
    would suppress a perfectly good ``user_message``, losing content on a path whose
    whole purpose is not losing it.
    """
    summary = (item.get("summary") or "").strip()
    raw = summary or (item.get("user_message") or "").strip()
    text = mark_truncated(raw, _MAX_ITEM_CHARS)
    # FRE-2016: the user corrected a statement of this turn later. The old text stays; the correction follows it.
    correction = item.get("user_correction")
    return f"{text} ({correction})" if text and isinstance(correction, str) and correction else text


def _stance_line(item: dict[str, Any], identifier: str | None = None) -> str:
    """Render one current stance -- topic-scoped (ADR-0126 T1) or curated behavioural (T2).

    Both item shapes carry only ``target``/``affect``, so one renderer serves both
    producers. Mastery is not rendered: D1 decides affect alone is sufficient, and
    mastery is correctly null on every live topic-scoped stance (a pure
    preference/intention, not a stated skill level) -- the curated behavioural set is
    likewise preference-only.

    Args:
        item: The stance item to render.
        identifier: This stance's citation identifier (ADR-0138 D3(a), FRE-1296), or
            None to render without one — the stance was never registered as a source.
    """
    target = item.get("target", "")
    affect = mark_truncated((item.get("affect") or "").strip(), _MAX_ITEM_CHARS)
    line = f"- {target}: {affect}"
    if identifier:
        line += f" [{identifier}]"
    return line


def _place_clause(place: object) -> str | None:
    """Render where and when a recalled turn took place, short, from what is stored.

    ``in Springfield, Exampleland, 10:30 local``. A part that is not stored is left out, and
    nothing is rendered when no part is stored. The local time is the hour and minute that the
    turn stored. It is never computed from the current time or position.

    Args:
        place: The ``place`` dict of an episode item (``town``, ``country``, ``local_time``),
            or anything else, which renders nothing.

    Returns:
        The clause, or ``None``.
    """
    if not isinstance(place, dict):
        return None
    where = ", ".join(str(place[k]) for k in ("town", "country") if place.get(k))
    local = str(place.get("local_time") or "")
    hour_minute = local[11:16] if len(local) >= 16 and local[10] == "T" else ""
    parts = [f"in {where}" if where else "", f"{hour_minute} local" if hour_minute else ""]
    return ", ".join(p for p in parts if p) or None


def _episode_line(item: dict[str, Any], number: int, identifier: str | None = None) -> str:
    """Render one recalled episode as a numbered line.

    Args:
        item: The episode item to render.
        number: The episode's 1-based position among the rendered episodes.
        identifier: This episode's citation identifier (ADR-0138 D3(a), FRE-1296), or
            None to render without one.
    """
    # FRE-1918: the episode's own stored time, never the current time.
    when = format_utc_minute(item.get("timestamp"))
    # FRE-1884: where the turn took place, and the local time there, only when stored.
    clause = ", ".join(part for part in (when, _place_clause(item.get("place"))) if part)
    line = f"{number}. " + (f"({clause}) " if clause else "") + _episode_text(item)
    return f"{line} [{identifier}]" if identifier else line


@dataclass(frozen=True)
class _SelectedItem:
    """One memory item the renderer emits, with the kind it was bucketed under."""

    kind: MemoryItemKind
    item: dict[str, Any]
    position: int = -1
    """Index of the item in the list handed to ``_select_renderable_memory`` (FRE-1014)."""


def _has_renderable_content(kind: MemoryItemKind, item: dict[str, Any]) -> bool:
    """Whether an item of a rendered kind has any content to render."""
    if kind is MemoryItemKind.ENTITY:
        return bool((item.get("description") or "").strip())
    if kind is MemoryItemKind.EPISODE:
        return bool(_episode_text(item))
    # D6 (ADR-0126): an empty or whitespace-only affect is never rendered blank.
    return bool((item.get("affect") or "").strip())


def _select_renderable_memory(items: list[dict[str, Any]]) -> tuple[_SelectedItem, ...]:
    """Select the memory items the primary's memory section renders, in relevance order.

    The one definition of "eligible for the render" (ADR-0147 D1, FRE-1471). The renderer
    and the planner digest both call it, so a fact cannot reach the planner that the
    primary's own section does not carry. Session items and items of an unrecognised shape
    are never selected (an explicit FRE-1010 non-goal for the renderer).

    Each kind is filtered for content BEFORE its cap is applied, so the cap bounds what is
    actually rendered rather than what was merely considered. Cap-then-filter would let
    blank items consume slots and silently exclude a later item that does have content —
    the exact "recalled then discarded" failure FRE-1010 exists to fix, and it would
    undermine the caps' own purpose (bounding the volatile tail's cost, which only rendered
    content contributes to). The caps are per kind: ``_MAX_RENDERED_ENTITIES``,
    ``_MAX_RENDERED_EPISODES``, ``_MAX_RENDERED_STANCES`` (ADR-0126 T1) and
    ``_MAX_RENDERED_BEHAVIOURAL_STANCES`` (ADR-0126 T2, AC-7's 12, not the entity cap).

    Args:
        items: Memory-context items of any kind, in upstream relevance order.

    Returns:
        The eligible items in the order ``items`` carried them, each with its index in
        ``items``. The result is a **subsequence** of ``items``, not a prefix: blank items
        and items over their kind's cap are absent wherever they sit. The renderer emits it
        grouped by kind, so the emitted order is not the order of ``items`` either.
    """
    caps = {
        MemoryItemKind.ENTITY: _MAX_RENDERED_ENTITIES,
        MemoryItemKind.EPISODE: _MAX_RENDERED_EPISODES,
        MemoryItemKind.STANCE: _MAX_RENDERED_STANCES,
        MemoryItemKind.BEHAVIOURAL_STANCE: _MAX_RENDERED_BEHAVIOURAL_STANCES,
    }
    eligible: dict[MemoryItemKind, list[tuple[int, dict[str, Any]]]] = {kind: [] for kind in caps}
    for position, item in enumerate(items):
        kind, _ = memory_item_identity(item)
        if kind in eligible and _has_renderable_content(kind, item):
            eligible[kind].append((position, item))
    chosen = [
        (position, _SelectedItem(kind, item, position))
        for kind, entries in eligible.items()
        for position, item in entries[: caps[kind]]
    ]
    chosen.sort(key=lambda entry: entry[0])
    return tuple(selected for _, selected in chosen)


_MEMORY_STALENESS_NOTE = (
    "\n\nMemory about Seshat's own configuration, tools or limits may be out of date. "
    "Check it against code or config before you state it."
)
"""One sentence that ends the recalled-memory block when it holds entities or conversations (FRE-1917)."""


def _render_memory_section_with_ids(
    items: list[dict[str, Any]],
    registry: "SourceRegistry | None" = None,
) -> tuple[str, tuple[str, ...], RenderStageReport]:
    """Render recalled memory for the volatile tail, dispatching **per item kind**.

    Replaces a branch selected by the *first* item's type (FRE-1010). That selection
    was unsound by construction: a mixed set was rendered wholesale by whichever
    renderer its top-scoring item happened to pick, so on a set led by an episode
    every entity fell through the conversation renderer — which reads ``summary`` /
    ``user_message``, keys an entity payload does not carry — and rendered as a bare
    numbered bullet. Observed live on trace 94b70cd9.

    An item that yields no content contributes **no line and no id**. That is what
    keeps "admitted" honest in the evidence record (ADR-0125 D3 item 5): a blank item is
    recorded as not rendered, rather than reported as admitted while contributing nothing.
    The record names *which* item rendered by its index in ``items``
    (:func:`_rendered_candidate_positions`), because the ids returned here cannot tell
    two items of one identity apart and the render is a subsequence of ``items``, not a
    prefix (FRE-1014).

    Session items are deliberately not rendered — an explicit FRE-1010 non-goal. Two
    incompatible session shapes exist and the legacy one (``_format_broad_recall``)
    carries no summary field at all, so rendering would fix one producer and leave the
    other silently dropped.

    Args:
        items: Memory-context items of any kind, in upstream relevance order.
        registry: This turn's source registry (ADR-0138 D2, FRE-1296). When given,
            every item that renders a line is also registered as a source, and its
            identifier is appended to that line so the model has something to copy
            (D1's citation binding). None renders every line without an identifier —
            the pre-FRE-1296 behaviour, still exercised where no registry is attached
            (e.g. sub-agent paths, ``ExecutionContext.source_registry`` defaults to
            None).

    Returns:
        Tuple of (section string, identities that actually rendered content, this
        call's own report of what it emitted (ADR-0148 D1, FRE-1478)). The first two
        are both empty when nothing renders.
    """
    selected = _select_renderable_memory(items)
    behavioural = [m.item for m in selected if m.kind is MemoryItemKind.BEHAVIOURAL_STANCE]
    described = [m.item for m in selected if m.kind is MemoryItemKind.ENTITY]
    recalled = [m.item for m in selected if m.kind is MemoryItemKind.EPISODE]
    stances = [m.item for m in selected if m.kind is MemoryItemKind.STANCE]

    sections: list[str] = []
    rendered_ids: list[str] = []

    def _identifier_for(item: dict[str, Any]) -> str | None:
        """This item's citation identifier, registering it as a source if needed."""
        return registry.register_memory_item(item).identifier if registry is not None else None

    if behavioural:
        rendered_ids.extend(memory_item_identity(m)[1] for m in behavioural)
        section = "\n\n## Standing Behavioural Preferences\n"
        section += "\n".join(_stance_line(m, _identifier_for(m)) for m in behavioural)
        sections.append(section)

    if described:
        rendered_ids.extend(memory_item_identity(m)[1] for m in described)
        section = "\n\n## Your Memory Graph — Known Entities\n"
        section += "\n".join(_entity_line(m, _identifier_for(m)) for m in described)
        # FRE-1150: the previous wording — "use this list to directly answer questions
        # about what the user has previously discussed" — licensed exactly the failure
        # that shipped: an entity describing a *third party* ("Susan: the user's stated
        # name in the conversation") was used to answer who the connected user is. The
        # list's subject is what was discussed, never who is being spoken to; the
        # authenticated identity in the cached head is the only source for that.
        section += (
            "\n\nThese are entities drawn from earlier conversations, including other "
            "people; they record what was discussed, not who you are speaking with. "
            "Use them to answer questions about what the user has previously discussed."
        )
        sections.append(section)

    if recalled:
        rendered_ids.extend(memory_item_identity(m)[1] for m in recalled)
        section = "\n\n## Relevant Past Conversations\n"
        section += "The following past conversations may be relevant to the current request:\n\n"
        for index, item in enumerate(recalled, 1):
            section += _episode_line(item, index, _identifier_for(item)) + "\n"
            if item.get("key_entities"):
                section += f"   Entities: {', '.join(item['key_entities'][:5])}\n"
        section += (
            "\nYou can reference these past conversations to provide more context-aware responses."
        )
        sections.append(section)

    if stances:
        rendered_ids.extend(memory_item_identity(m)[1] for m in stances)
        section = "\n\n## What The User Thinks About Related Topics\n"
        section += "\n".join(_stance_line(m, _identifier_for(m)) for m in stances)
        sections.append(section)

    if described or recalled:
        # FRE-1917: memory about Seshat itself is a source that ages. One sentence for the block,
        # after the sections, so the section headings stay as sub_agent scans for them.
        sections.append(_MEMORY_STALENESS_NOTE)

    # ADR-0148 D1 (FRE-1478): the recall layer's own emitted count, excluding
    # `behavioural` — standing behavioural stances are outside the recall layer (D2) and
    # counting them here would report a turn as populated when only that layer rendered.
    recall_emitted = len(described) + len(recalled) + len(stances)
    # AC-6 (master bounce, PR #1131): a zero count is only a genuine drop when the
    # recall layer actually admitted something to drop — a turn carrying only
    # standing behavioural stances (or nothing at all) has nothing here to drop, and
    # tagging it "render_dropped_all_recall_items" persisted a false cause into the
    # turn-evidence record for exactly the NOTHING_RELEVANT case AC-6 exists to get
    # right. `classify_recall_admission` is the one true source for "was there
    # anything admitted" — including kinds (e.g. session) this function never even
    # buckets locally, so a local list-length check would under-count.
    had_something_to_drop = recall_emitted == 0 and classify_recall_admission(items).admitted > 0
    render_report = RenderStageReport(
        ran=True,
        recall_emitted=recall_emitted,
        cause="render_dropped_all_recall_items" if had_something_to_drop else None,
    )
    return "".join(sections), tuple(rendered_ids), render_report


_DIGEST_MAX_ITEMS = 20
"""Most items in the planner memory digest (ADR-0147 D4). Not the render bounds: those admit 47."""

_DIGEST_MAX_LINE_CHARS = 120
"""Most characters in one digest line (ADR-0147 D4)."""

_DIGEST_MAX_TOKENS = 300
"""Ceiling on the digest's estimated tokens (ADR-0147 D4). It binds by dropping whole lines."""

_DIGEST_CLAUSE_END_RE = re.compile(r"(?<=[,;.:])(?=\s)|(?=\s[—(])")
"""Zero-width match at the end of a clause: after ``, ; . :`` or before `` —`` and `` (``."""


def _fit_digest_line(line: str, *, guard_deictic: bool) -> str:
    """Shorten one renderer line to one digest line of at most the line bound.

    The result is always a prefix of ``line``'s first physical line, so it carries no
    wording the renderer did not emit. A cut falls at the last clause end, else the last
    space, in the second half of the bound; else it is a hard cut. No marker is added: a
    marker would stop the result being a prefix.

    Args:
        line: The renderer's line for one item, without a citation identifier.
        guard_deictic: True for an entity line. A description that says "the user" carries
            a clarifier that the renderer appends (FRE-1150). When the cut leaves that
            phrase without the whole clarifier, the line is cut back to before the phrase,
            so a fact about another conversation cannot read as one about the connected user.

    Returns:
        The digest line.
    """
    first = line.splitlines()[0]
    if len(first) <= _DIGEST_MAX_LINE_CHARS:
        fitted = first
    else:
        head = first[: _DIGEST_MAX_LINE_CHARS + 1]
        floor = _DIGEST_MAX_LINE_CHARS // 2
        clause_ends = [
            m.start() for m in _DIGEST_CLAUSE_END_RE.finditer(head) if m.start() >= floor
        ]
        space = head.rfind(" ")
        if clause_ends:
            cut = max(clause_ends)
        elif space >= floor:
            cut = space
        else:
            cut = _DIGEST_MAX_LINE_CHARS
        fitted = first[:cut].rstrip()
    if guard_deictic and _DEICTIC_DISAMBIGUATION not in fitted:
        deictic = _DEICTIC_USER_RE.search(fitted)
        if deictic:
            fitted = fitted[: deictic.start()].rstrip()
    return fitted


def _build_planner_memory_digest(items: list[dict[str, Any]]) -> PlannerMemoryDigest:
    """Build the planner's memory digest from the primary renderer's own selection and text.

    One line per item, in the relevance order the memory context carries, from the items
    ``_select_renderable_memory`` returns and the text helpers the renderer calls. The
    builder reads no raw item field. It is bounded on its own terms (ADR-0147 D4): at most
    ``_DIGEST_MAX_ITEMS`` items, ``_DIGEST_MAX_LINE_CHARS`` per line, and
    ``_DIGEST_MAX_TOKENS`` estimated tokens, which binds by dropping whole lines from the
    tail. It carries no citation identifier, header or guidance paragraph.

    Args:
        items: Memory-context items of any kind, in upstream relevance order.

    Returns:
        The digest. An empty memory context, or one whose every item filters out, gives an
        empty ``text`` and an ``item_count`` of zero.
    """
    eligible = _select_renderable_memory(items)
    rendered_keys = tuple(
        MemoryItemKey(
            kind=entry.kind.value, identity=memory_item_identity(entry.item)[1], ordinal=i
        )
        for i, entry in enumerate(eligible)
    )
    lines: list[str] = []
    episode_number = 0
    for entry in eligible[:_DIGEST_MAX_ITEMS]:
        if entry.kind is MemoryItemKind.ENTITY:
            line = _fit_digest_line(_entity_line(entry.item), guard_deictic=True)
        elif entry.kind is MemoryItemKind.EPISODE:
            episode_number += 1
            line = _fit_digest_line(_episode_line(entry.item, episode_number), guard_deictic=False)
        else:
            line = _fit_digest_line(_stance_line(entry.item), guard_deictic=False)
        lines.append(line)
    dropped = 0
    while lines and estimate_tokens("\n".join(lines)) > _DIGEST_MAX_TOKENS:
        lines.pop()
        dropped += 1
    text = "\n".join(lines)
    emitted_keys = rendered_keys[: len(lines)]
    kind_counts: dict[str, int] = {}
    for key in emitted_keys:
        kind_counts[key.kind] = kind_counts.get(key.kind, 0) + 1
    return PlannerMemoryDigest(
        text=text,
        item_keys=emitted_keys,
        rendered_item_keys=rendered_keys,
        item_count=len(lines),
        eligible_count=len(eligible),
        dropped_count=dropped,
        kind_counts=kind_counts,
        max_line_chars=max((len(line) for line in lines), default=0),
        estimated_tokens=estimate_tokens(text),
    )


async def _trigger_captains_log_reflection(ctx: ExecutionContext) -> None:
    """Trigger an LLM-based Captain's Log reflection after task completion.

    This is a non-blocking async function that creates a reflection entry
    with LLM-generated insights.

    Args:
        ctx: Execution context with task details.
    """
    if ctx.probe_turn or is_probe_turn():
        return  # FRE-1886: the caller gates too; this is the second guard.
    try:
        from personal_agent.captains_log import CaptainLogManager
        from personal_agent.captains_log.reflection import generate_reflection_entry

        manager = CaptainLogManager()

        effective_max = _resolve_max_iterations(ctx)
        hit_iteration_limit = ctx.tool_iteration_count > effective_max
        task_type = (
            ctx.gateway_output.intent.task_type.value if ctx.gateway_output is not None else ""
        )

        if hit_iteration_limit:
            log.warning(
                "captains_log_iteration_limit_reflected",
                trace_id=ctx.trace_id,
                task_type=task_type,
                iteration_count=ctx.tool_iteration_count,
                max_iterations=effective_max,
            )

        # Generate LLM-based reflection (with metrics summary from ADR-0012)
        entry = await generate_reflection_entry(
            user_message=_owner_words(ctx),
            trace_id=ctx.trace_id,
            steps_count=len(ctx.steps),
            final_state="COMPLETED",  # Task completed successfully if we're here
            reply_length=len(ctx.final_reply or ""),
            metrics_summary=ctx.metrics_summary,  # Request-scoped metrics (ADR-0012)
            hit_iteration_limit=hit_iteration_limit,
            task_type=task_type,
            iteration_count=ctx.tool_iteration_count,
            max_iterations=effective_max,
            session_id=ctx.session_id,
            eval_mode=ctx.eval_mode,
        )

        # Write entry to file
        manager.write_entry(entry)

        # Optionally commit to git (disabled in MVP)
        # manager.commit_to_git(entry.entry_id)

    except Exception as e:
        # Don't let Captain's Log failures break task completion
        log.warning(
            "captains_log_reflection_failed",
            trace_id=ctx.trace_id,
            error=str(e),
        )


async def execute_task(ctx: ExecutionContext, session_manager: SessionManager) -> ExecutionContext:
    """Main execution loop: iterate states until terminal.

    This is the core state machine that drives task execution. It transitions
    through states until reaching a terminal state (COMPLETED or FAILED).

    Includes request-scoped metrics monitoring (ADR-0012) for homeostasis
    control loops and Captain's Log enrichment.

    Args:
        ctx: Execution context containing task state and parameters.
        session_manager: Session manager for accessing session data.

    Returns:
        Updated execution context after state machine completion.
    """
    state = ctx.state
    # Carry user_id / session_id through to tool executors that receive
    # `ctx` (notes_write, notes_search, recall_personal_history). Without
    # this propagation those tools see a None user_id and refuse to run
    # even on fully authenticated CF Access requests.
    trace_ctx = TraceContext(
        trace_id=ctx.trace_id,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        eval_mode=ctx.eval_mode,
        # FRE-673: propagate auth state to tool executors (search_memory) so their
        # recall threads it into the FRE-229 visibility filter.
        authenticated=ctx.authenticated,
    )

    # FRE-2034: the Stop flag is NOT cleared here. It was (ADR-0076), and that deleted each Stop
    # that came after the send, between the acceptance of the request and this line. The service
    # clears an old Stop when it accepts a request and when it starts a queued turn; `step_init`
    # reads a Stop that came since.

    log.info(
        TASK_STARTED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        user_message=ctx.user_message,
        mode=ctx.mode.value,
        channel=ctx.channel.value,
    )

    # ADR-0138 D2/D3(a) (FRE-1280): one registry per turn, created before any retrieval
    # so every source this turn gathers has somewhere to land. The user's own words are
    # D2's fourth admissible kind and are available right here, at turn start.
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = get_default_registry()
    ctx.source_registry = SourceRegistry(turn_id=ctx.trace_id, tool_registry=_tool_registry)
    ctx.source_registry.register_user_message(ctx.user_message)

    # Start request-scoped metrics monitoring (ADR-0012)
    monitor = None
    if settings.request_monitoring_enabled:
        from personal_agent.brainstem.sensors.metrics_daemon import get_global_metrics_daemon
        from personal_agent.brainstem.sensors.request_monitor import RequestMonitor

        daemon = get_global_metrics_daemon()
        if daemon is None:
            log.warning("request_monitor_skipped_no_metrics_daemon", trace_id=ctx.trace_id)
        else:
            monitor = RequestMonitor(trace_id=ctx.trace_id, daemon=daemon)
        try:
            if monitor is not None:
                await monitor.start()
        except Exception as e:
            # Don't fail task if monitoring fails
            log.warning(
                "request_monitor_start_failed",
                trace_id=ctx.trace_id,
                error=str(e),
                component="executor",
            )
            monitor = None

    # Step function registry
    step_functions = {
        TaskState.INIT: step_init,
        TaskState.PLANNING: step_planning,
        TaskState.LLM_CALL: step_llm_call,
        TaskState.TOOL_EXECUTION: step_tool_execution,
        TaskState.SYNTHESIS: step_synthesis,
    }

    # ADR-0122 §4 (FRE-930): bound the turn-scoped artifact-builder carrier to this
    # turn's lifetime. step_init sets it; the finally reset guarantees no resolution
    # (nor a false-positive pick) outlives the turn into a later async context (AC-10c).
    from personal_agent.orchestrator.constraint_options import (  # noqa: PLC0415
        reset_artifact_answering_model,
        reset_artifact_builder_resolution,
        reset_decision_disclosures,
        set_artifact_answering_model,
        set_artifact_builder_resolution,
        start_decision_disclosures,
    )

    _builder_carrier_token = set_artifact_builder_resolution(None)
    _answering_carrier_token = set_artifact_answering_model(None)
    # FRE-928 AC-3: same turn-scoped lifetime for no-decision disclosures.
    _disclosure_carrier_token = start_decision_disclosures()

    previous_state: TaskState | None = None
    # ADR-0129 D3 (FRE-1067): the step span. Opened on entry into LLM_CALL and
    # stays open across the following TOOL_EXECUTION call, if any — model-call
    # and tool-call spans created inside those two step functions parent onto
    # it automatically (attaching it makes it the "current" OTel span). Closed
    # by the try/finally below on every exit that does not continue into
    # TOOL_EXECUTION, and backstopped by the turn-scoped finally further down
    # in case an exception escapes this loop entirely.
    current_step_span: Span | None = None
    current_step_span_token: Token[Context] | None = None
    async with observe_topology(ctx):
        try:
            while state not in {TaskState.COMPLETED, TaskState.FAILED}:
                # ADR-0143 D4 (FRE-1409): the pre-step bind point of the lifetime cap. No
                # step is dispatched past the cap; the turn goes to synthesis, which salvages
                # what was gathered. SYNTHESIS is exempt, so an exhausted turn does not
                # re-fail this check on the state it just chose. A tool already in flight is
                # never cancelled here: the check bounds the next step, not the current one.
                if state is not TaskState.SYNTHESIS and _turn_lifetime_remaining(ctx) <= 0:
                    log.warning(
                        "turn_lifetime_cap_exhausted_before_step",
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                        skipped_state=state.value,
                        budget_seconds=settings.orchestrator_turn_lifetime_seconds,
                    )
                    _stop_turn_for_lifetime_cap(ctx)
                    state = TaskState.SYNTHESIS

                log.info(
                    STATE_TRANSITION,
                    trace_id=ctx.trace_id,
                    from_state=(
                        previous_state.value if previous_state is not None else state.value
                    ),
                    to_state=state.value,
                    component="executor",
                )
                ctx.state = state
                previous_state = state

                step_func = step_functions.get(state)
                if not step_func:
                    log.error(
                        UNKNOWN_STATE,
                        trace_id=ctx.trace_id,
                        state=state.value,
                    )
                    ctx.error = ValueError(f"Unknown state: {state}")
                    state = TaskState.FAILED
                    break

                if state == TaskState.LLM_CALL and current_step_span is None:
                    current_step_span, current_step_span_token = open_step_span(
                        iteration=ctx.tool_iteration_count
                    )
                    # A fresh step starts with zero tools dispatched — without this,
                    # a step_llm_call failure that never reaches step_tool_execution
                    # would close this step's span carrying a stale count left over
                    # from a previous round's successful dispatch.
                    ctx.last_tool_execution_count = 0

                # Execute step function
                try:
                    state = await step_func(ctx, session_manager, trace_ctx)
                finally:
                    if current_step_span is not None and state != TaskState.TOOL_EXECUTION:
                        assert current_step_span_token is not None  # set together with the span
                        close_step_span(
                            current_step_span,
                            current_step_span_token,
                            tool_count=ctx.last_tool_execution_count,
                        )
                        current_step_span, current_step_span_token = None, None

            ctx.state = state

            # Stop request-scoped monitoring BEFORE Captain's Log (ADR-0012)
            # This ensures metrics_summary is available for reflection enrichment
            if monitor is not None:
                try:
                    metrics_summary = await monitor.stop()
                    ctx.metrics_summary = metrics_summary

                    # Log summary for analysis
                    log.info(
                        "request_metrics_summary",
                        trace_id=ctx.trace_id,
                        duration_seconds=metrics_summary.get("duration_seconds"),
                        samples_collected=metrics_summary.get("samples_collected"),
                        cpu_avg=metrics_summary.get("cpu_avg"),
                        memory_avg=metrics_summary.get("memory_avg"),
                        gpu_avg=metrics_summary.get("gpu_avg"),
                        threshold_violations=metrics_summary.get("threshold_violations"),
                        component="executor",
                    )
                except Exception as e:
                    # Don't fail task if monitoring cleanup fails
                    log.warning(
                        "request_monitor_stop_failed",
                        trace_id=ctx.trace_id,
                        error=str(e),
                        component="executor",
                    )

            if state == TaskState.COMPLETED:
                log.info(
                    TASK_COMPLETED,
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    reply_length=len(ctx.final_reply or ""),
                    steps_count=len(ctx.steps),
                )

                # FRE-523: the cognitive pipeline (capture + request.captured event +
                # reflection) runs for eval turns too, so consolidation/entity-extraction
                # can write eval-derived content to the KG. eval_mode is stamped on the
                # capture for provenance; outward-facing side effects stay suppressed
                # elsewhere (tools/linear.py gate, request-trace ES handler, and the
                # promotion pipeline which skips eval-derived entries).
                # Fast capture (Phase 2.2): Write structured capture immediately (no LLM)
                _write_task_capture(ctx, outcome="completed")

                # Publish request.captured event (ADR-0041). A probe turn wrote no capture, so
                # the event would start a consolidation pass for nothing (FRE-1886).
                if not ctx.probe_turn:
                    try:
                        from personal_agent.captains_log.background import (
                            run_in_background as _run_bg,
                        )
                        from personal_agent.events.bus import get_event_bus
                        from personal_agent.events.models import (
                            STREAM_REQUEST_CAPTURED,
                            RequestCapturedEvent,
                        )

                        event = RequestCapturedEvent(
                            trace_id=ctx.trace_id,
                            session_id=ctx.session_id,
                            source_component="orchestrator.executor",
                        )
                        _run_bg(get_event_bus().publish(STREAM_REQUEST_CAPTURED, event))
                    except Exception as e:
                        # Don't fail task if the event publish fails
                        log.warning(
                            "request_captured_event_publish_failed",
                            trace_id=ctx.trace_id,
                            error=str(e),
                            exc_info=True,
                        )

                # Trigger Captain's Log reflection (LLM-based, background), gated to a coarser
                # per-session cadence (FRE-710) rather than every turn. FRE-990:
                # captains_log_reflection_enabled is the outermost gate — False means no
                # reflection at all, whatever else is set. With it True, eval_mode turns and
                # cadence_enabled=False bypass the cadence gate and always reflect (False is the
                # pre-FRE-710 per-turn mode, NOT an off switch); a turn that hits the iteration
                # limit always bypasses the debounce interval (see ReflectionCadenceGate).
                # Run in background to avoid blocking user response
                # Metrics summary is now available in ctx for reflection enrichment
                from personal_agent.captains_log.background import run_in_background
                from personal_agent.captains_log.reflection_cadence import (
                    get_reflection_cadence_gate,
                )

                hit_iteration_limit = ctx.tool_iteration_count > _resolve_max_iterations(ctx)
                # FRE-1886: a probe turn never reflects. The check comes first, so the eval_mode
                # bypass and the cadence gate (which counts the turn) never see a probe turn.
                should_reflect = (
                    not ctx.probe_turn
                    and settings.captains_log_reflection_enabled
                    and (
                        ctx.eval_mode
                        or not settings.captains_log_reflection_cadence_enabled
                        or get_reflection_cadence_gate().should_reflect(
                            ctx.session_id, hit_iteration_limit=hit_iteration_limit
                        )
                    )
                )
                if should_reflect:
                    run_in_background(_trigger_captains_log_reflection(ctx))
                elif ctx.probe_turn:
                    log.debug(
                        "captains_log_reflection_skipped_probe_turn",
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                    )
                elif not settings.captains_log_reflection_enabled:
                    log.debug(
                        "captains_log_reflection_skipped_disabled",
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                    )
                else:
                    log.debug(
                        "captains_log_reflection_skipped_cadence",
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                    )
            else:
                log.warning(
                    TASK_FAILED,
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    error=str(ctx.error) if ctx.error else "Unknown error",
                )
                # FRE-1527 AC-4: a failed turn's capture is written by
                # execute_task_safe instead of here — codex review of PR #1183
                # found this call site alone missed two failure exits (an
                # exception escaping this state-dispatch loop's own outer
                # `except`, and one escaping execute_task entirely) and wrote the
                # capture before the classified/salvaged reply existed, leaving
                # assistant_response=None for a turn the user did receive a reply
                # for. execute_task_safe is the one choke point every exit
                # (success, normal failure, and fatal) already funnels through.

        except Exception as e:
            log.error(
                ORCHESTRATOR_FATAL_ERROR,
                trace_id=ctx.trace_id,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            ctx.error = e
            ctx.state = TaskState.FAILED

            # FRE-973: an exception raised outside step_llm_call's own try (e.g. in
            # step_tool_execution, or the state-dispatch loop itself) used to reach
            # this handler and silently discard ctx.tool_results — this is the
            # confirmed gap: only step_llm_call's local except previously salvaged
            # gathered work. Close it here too so no exit path drops it.
            from personal_agent.error_classification import classify_error

            classified = ctx.classified_error or classify_error(e)
            classified = _salvage_partial_reply(
                ctx,
                classified,
                lead="The turn failed before I could finish, but here's what I gathered:",
            )
            ctx.classified_error = classified

            # Stop monitoring even on fatal error
            if monitor is not None and ctx.metrics_summary is None:
                try:
                    metrics_summary = await monitor.stop()
                    ctx.metrics_summary = metrics_summary

                    # Log summary for analysis
                    log.info(
                        "request_metrics_summary",
                        trace_id=ctx.trace_id,
                        duration_seconds=metrics_summary.get("duration_seconds"),
                        samples_collected=metrics_summary.get("samples_collected"),
                        cpu_avg=metrics_summary.get("cpu_avg"),
                        memory_avg=metrics_summary.get("memory_avg"),
                        gpu_avg=metrics_summary.get("gpu_avg"),
                        threshold_violations=metrics_summary.get("threshold_violations"),
                        component="executor",
                    )
                except Exception as e:
                    # Don't fail task if monitoring cleanup fails
                    log.warning(
                        "request_monitor_stop_failed",
                        trace_id=ctx.trace_id,
                        error=str(e),
                        component="executor",
                    )
        finally:
            # ADR-0129 D3 (FRE-1067): backstop — guarantee no step span survives
            # the turn even if an exception escaped the per-iteration try/finally
            # above (e.g. raised while `state == TaskState.TOOL_EXECUTION`, which
            # that finally deliberately leaves open so the exception still
            # propagates to the outer handler above this block).
            if current_step_span is not None:
                assert current_step_span_token is not None  # set together with the span
                close_step_span(current_step_span, current_step_span_token, tool_count=0)

            # ADR-0122 §4 (FRE-930): drop the turn-scoped artifact-builder carrier so
            # no resolution outlives this turn into a later async context (AC-10c).
            reset_artifact_builder_resolution(_builder_carrier_token)
            reset_artifact_answering_model(_answering_carrier_token)
            reset_decision_disclosures(_disclosure_carrier_token)

            # ADR-0138 (FRE-1280): what this turn could have cited. In the `finally` so a
            # failed turn is observable too — a turn that retrieved nothing before it
            # broke is exactly the case worth being able to read back.
            _log_source_registry_snapshot(ctx)

    return ctx


def _is_affirmative_confirmation(message: str) -> bool:
    """Check if a message is an affirmative response to proceed with cloud vision.

    Detects common confirmation phrases while avoiding false positives from
    unrelated messages that happen to contain the word "yes".

    Args:
        message: The user's message text.

    Returns:
        True if the message strongly signals affirmative confirmation, False otherwise.
    """
    import re

    msg_lower = message.lower().strip()

    # Explicit confirmations: detect only clear intent phrases.
    # - "proceed", "confirm", "cloud" at start (strong intent)
    # - "yes"/"ok"/"okay" ONLY if they're the entire message (with optional trailing punctuation)
    #   to avoid false positives like "yes, I agree" or "Is that a yes?"
    patterns = [
        r"^proceed\b",  # "proceed" at start
        r"^confirm\b",  # "confirm" at start
        r"^cloud\b",  # "cloud" at start
        r"^yes[!.]?\s*$",  # "yes" as entire message, with optional punctuation
        r"^ok[!.]?\s*$",  # "ok" as entire message
        r"^okay[!.]?\s*$",  # "okay" as entire message
        r"^yes[!,.]?\s*(?:proceed|cloud)",  # "yes" followed by proceed/cloud with optional punctuation
    ]

    return any(re.search(pattern, msg_lower) for pattern in patterns)


async def _maybe_reinject_pending_cloud_attachment(ctx: ExecutionContext) -> None:
    """Re-inject pending cloud attachment confirmation on affirmative reply (FRE-749).

    When a cloud-attachment cost gate pauses, a pending confirmation record is
    saved to durable session storage. On the next turn (a separate request), if
    the user's message is affirmative, re-inject the pending attachments into the
    context so they flow through to cloud vision routing and mark the cost
    confirmed so the gate does not re-pause. A non-affirmative reply drops the
    pending state (AC-2). The durable load runs on every turn — a single indexed
    primary-key read — because pending presence is only knowable from storage;
    that read is the price of clearing stale pending on a non-affirmative reply.

    Args:
        ctx: Execution context (modified in-place if pending is re-injected).
    """
    pending_dict = await _load_pending_cloud_confirmation(ctx.session_id, trace_id=ctx.trace_id)
    if not pending_dict:
        return

    # Check for affirmative confirmation in the user's message
    if not _is_affirmative_confirmation(ctx.user_message):
        log.info(
            "pending_cloud_confirmation_not_affirmative",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            message_preview=ctx.user_message[:50],
        )
        await _clear_pending_cloud_confirmation(ctx.session_id, trace_id=ctx.trace_id)
        return

    # Re-construct AttachmentRef tuples from the pending dict
    from personal_agent.orchestrator.types import AttachmentRef

    try:
        attachments_data = pending_dict.get("attachments", [])
        ctx.attachments = tuple(
            AttachmentRef(
                artifact_id=a["artifact_id"],
                content_type=a["content_type"],
                title=a["title"],
                r2_key=a["r2_key"],
            )
            for a in attachments_data
        )
        # FRE-749: Set the cost-confirmed flag so the re-injected turn does NOT re-pause at the gate
        ctx.attachment_cost_confirmed = True
        log.info(
            "pending_cloud_confirmation_reinjected",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            attachment_count=len(ctx.attachments),
            estimate_usd=pending_dict.get("estimate_usd"),
            original_trace_id=pending_dict.get("original_trace_id"),
            cost_confirmed_set=True,
        )
    except Exception as e:
        log.warning(
            "pending_cloud_confirmation_reinject_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error=str(e),
        )
        await _clear_pending_cloud_confirmation(ctx.session_id, trace_id=ctx.trace_id)
        return

    # Clear the pending confirmation after successful re-injection
    await _clear_pending_cloud_confirmation(ctx.session_id, trace_id=ctx.trace_id)


def _parse_requested_page_range(message: str) -> tuple[int, int] | None:
    """Parse a 1-indexed page range from a document-continuation follow-up (ADR-0102 §4 / FRE-685).

    Recognizes "pages 24-40", "page 24 to 40", and a single "page 5" — all
    anchored to a "page(s)" keyword so incidental "N-M" text elsewhere in the
    message (a time like "3-5pm", a phone extension) is never mistaken for a
    page range. A bare "24-40" with no keyword is accepted only when it is the
    *entire* message (a terse reply to the disclosed offer) — not merely a
    substring, for the same reason. Returns the range in ascending order
    regardless of how it was written.

    Args:
        message: The user's message text.

    Returns:
        ``(start, end)`` inclusive 1-indexed page numbers, or None if no range
        or single page is named.
    """
    import re

    def _ordered(start: int, end: int) -> tuple[int, int] | None:
        if start <= 0 or end <= 0:
            return None
        return (start, end) if start <= end else (end, start)

    range_match = re.search(r"pages?\s*(\d+)\s*(?:-|–|to|through)\s*(\d+)", message, re.IGNORECASE)
    if range_match:
        return _ordered(int(range_match.group(1)), int(range_match.group(2)))

    bare_match = re.fullmatch(
        r"\s*(\d+)\s*(?:-|–|to|through)\s*(\d+)\s*[.!?]?\s*", message, re.IGNORECASE
    )
    if bare_match:
        return _ordered(int(bare_match.group(1)), int(bare_match.group(2)))

    single_match = re.search(r"pages?\s*(\d+)\b", message, re.IGNORECASE)
    if single_match:
        page = int(single_match.group(1))
        return (page, page) if page > 0 else None

    return None


async def _maybe_reinject_pending_document_continuation(ctx: ExecutionContext) -> None:
    """Re-inject a pending PDF page-budget continuation offer on a matching follow-up.

    ADR-0102 §4 / FRE-685: when ``resolve_documents`` drops Tier-2 pages under
    the per-turn page budget, the dropped-page offer(s) are saved to durable
    session storage. On a later turn, if the user's message names a page
    range (``_parse_requested_page_range``) or is a broad affirmative
    (``_is_affirmative_confirmation`` — "yes", "continue", etc., meaning "all
    of it"), the matching artifact(s) are re-resolved with
    ``AttachmentRef.requested_pages`` set to exactly the requested/dropped
    intersection — no re-upload needed, since the bytes are already in R2
    under ``r2_key``.

    Unlike the cloud-cost confirmation gate (where a narrow yes/no *is* the
    entire interaction), an unrelated turn in between must not destroy a
    legitimate offer: a message that neither parses as a range nor reads as
    affirmative leaves the pending record untouched — only the TTL (not
    turn-adjacency) bounds its staleness. Only the *requested* pages of an
    offer are consumed; any pages of that same offer the request did not
    cover, plus any other pending offers (e.g. a second over-budget document
    in the same turn), are kept — as a trimmed remainder offer — for a later
    follow-up (code-review finding: a partial-range request used to discard
    the un-requested remainder entirely).

    A cost-gate note: this function may append a newly re-resolved,
    potentially-priced document to ``ctx.attachments`` for a turn that
    already has ``ctx.attachment_cost_confirmed = True`` from an *unrelated*
    prior pending confirmation re-injected moments earlier in the same
    ``step_init`` call (FRE-749's cloud-attachment gate — both flows key off
    the same generic "yes"/affirmative detector). That flag must never carry
    over to content it was never actually about, so re-injecting here always
    resets it to ``False``, forcing ``_maybe_confirm_attachment_cost`` to
    re-evaluate this turn's full block set fresh (code-review finding: a
    single ambiguous "yes" could otherwise resolve both pending states and
    let a re-injected native-PDF page range skip the pre-flight cost gate
    entirely).

    Args:
        ctx: Execution context (modified in-place if a continuation is re-injected).
    """
    pending_dict = await _load_pending_document_continuation(ctx.session_id, trace_id=ctx.trace_id)
    if not pending_dict:
        return

    offers_data = pending_dict.get("offers") or []
    if not offers_data:
        await _clear_pending_document_continuation(ctx.session_id, trace_id=ctx.trace_id)
        return

    requested_range = _parse_requested_page_range(ctx.user_message)
    if requested_range is not None:
        start, end = requested_range
        wanted = set(range(start, end + 1))
    elif _is_affirmative_confirmation(ctx.user_message):
        wanted = None  # sentinel: take every dropped page from every offer
    else:
        log.info(
            "pending_document_continuation_not_matched",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            message_preview=ctx.user_message[:50],
        )
        return

    matched: list[tuple[dict[str, Any], list[int]]] = []
    remaining_offers: list[dict[str, Any]] = []
    for offer in offers_data:
        dropped = list(offer.get("dropped_pages") or [])
        overlap = dropped if wanted is None else [p for p in dropped if p in wanted]
        leftover = [] if wanted is None else [p for p in dropped if p not in wanted]
        if overlap:
            matched.append((offer, overlap))
            if leftover:
                remaining_offers.append({**offer, "dropped_pages": leftover})
        else:
            remaining_offers.append(offer)

    if not matched:
        return

    from personal_agent.orchestrator.types import AttachmentRef

    try:
        injected = tuple(
            AttachmentRef(
                artifact_id=offer["artifact_id"],
                content_type=offer["content_type"],
                title=offer["title"],
                r2_key=offer["r2_key"],
                requested_pages=tuple(pages),
            )
            for offer, pages in matched
        )
    except (KeyError, TypeError) as e:
        log.warning(
            "pending_document_continuation_reinject_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error=str(e),
        )
        await _clear_pending_document_continuation(ctx.session_id, trace_id=ctx.trace_id)
        return

    ctx.attachments = (*ctx.attachments, *injected)
    # This turn is re-resolving previously-dropped (possibly priced) document
    # pages the user never explicitly confirmed a cost for — never trust a
    # confirmation flag set moments earlier for unrelated content.
    ctx.attachment_cost_confirmed = False
    log.info(
        "pending_document_continuation_reinjected",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        artifact_ids=[a.artifact_id for a in injected],
    )

    if remaining_offers:
        await _save_pending_document_continuation(
            ctx.session_id,
            {**pending_dict, "offers": remaining_offers},
            trace_id=ctx.trace_id,
        )
    else:
        await _clear_pending_document_continuation(ctx.session_id, trace_id=ctx.trace_id)


async def _maybe_resolve_artifact_builder(ctx: ExecutionContext) -> None:
    """Resolve the per-build artifact-builder selection at turn start (ADR-0122 §2/§4/§5).

    Fires only when the gateway predicted an artifact build for this turn — the
    ``artifact_build_intent`` signal (FRE-929). It consults the stored preference and,
    absent one, raises the ADR-0076 DecisionCard, all inside
    :func:`_maybe_pause_for_constraint`; the resolution (a card pick, a silent
    preference, or a safe default on timeout / no socket) lands on
    ``ctx.artifact_builder_resolution`` (authoritative, AC-10a) and on the async
    resolution carrier the build boundary reads (the tool executor receives only a
    ``TraceContext``, ADR-0122 §4). It also derives the resolved deployment's
    effective output budget and context window and stores a planning note on
    ``ctx.artifact_builder_planning_note`` (§5/T6), so the primary can scope the
    ``artifact_draft`` plan to what the builder can actually emit before it writes it,
    rather than discovering the ceiling by overrunning it mid-generation.

    Called **after** the ``attachment_cost`` gate and **before** the gateway block:
    declining that gate short-circuits the turn, so a builder question first would be
    wasted (§3d). The builder decision keeps its own ``request_id``-keyed waiter and is
    resolvable only by an explicit deployment-key option id — never satisfied by
    another pause's answer (the FRE-749 hazard, §3d).

    When there is no signal the carrier is left at its ``None`` default. A build that
    nonetheless reaches ``artifact_draft`` is a missed prediction (§3b, AC-11). Since FRE-1999
    (ADR-0122, 2026-12-25) :func:`_ask_builder_before_build` raises the card for it, before
    the first ``artifact_draft`` call starts, and logs ``artifact_build_intent_missed``. The
    missed turn's request text is already on the ``task_started`` log under the same
    ``trace_id``, so the miss event need not re-log it (avoids duplicating user text).

    Args:
        ctx: The execution context; ``ctx.gateway_output.intent.signals`` carries the
            classifier signals and ``ctx.user_id`` scopes the stored preference.
    """
    from personal_agent.config.model_loader import load_model_config  # noqa: PLC0415
    from personal_agent.orchestrator.constraint_options import (  # noqa: PLC0415
        artifact_builder_reasoning_bound,
        build_model_offered,
        build_provider_availability,
        effective_artifact_builder_max_tokens,
        resolve_effective_artifact_builder_deployment,
        set_artifact_builder_resolution,
    )

    signals = ctx.gateway_output.intent.signals if ctx.gateway_output is not None else []
    if "artifact_build_intent" not in signals:
        # No prediction — leave the carrier None; a build that still reaches the
        # boundary logs a tunable miss (§3b/AC-11).
        return

    decision = await _maybe_pause_for_constraint(
        session_id=ctx.session_id,
        trace_id=ctx.trace_id,
        user_id=ctx.user_id,
        constraint="artifact_builder",
        context="Choose the model to build this artifact.",
        ctx=ctx,
    )
    # ADR-0142 D4a (FRE-1392): the lifetime cap can bind while this pause is in
    # flight — skip resolving a deployment/budget for a turn that is already
    # ending, and let step_init's own check route straight to synthesis.
    if ctx.turn_stopped_early:
        return
    ctx.artifact_builder_resolution = decision
    set_artifact_builder_resolution(decision)
    log.info(
        "artifact_builder_resolved_at_turn_start",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        action_id=str(decision),
        resolution=decision.resolution,
    )

    # ADR-0122 §5/T6: thread the resolved deployment's effective output budget and
    # context window into the planning step (the primary composes the artifact_draft
    # `plan` argument before any tool runs) — the root-cause fix for the FRE-478
    # class, where the plan discovered the output ceiling by overrunning it
    # mid-generation instead of being scoped to it in advance.
    catalog = load_model_config()
    resolved_key = resolve_effective_artifact_builder_deployment(
        decision,
        catalog,
        is_provider_available=build_provider_availability(catalog, settings),
        is_model_offered=build_model_offered(catalog),
    )
    resolved_definition = catalog.models[resolved_key]
    effective_budget = effective_artifact_builder_max_tokens(
        resolved_definition.max_tokens, int(settings.artifact_draft_max_tokens)
    )
    # FRE-1928: the reasoning counts against the output budget. A builder mode with a reasoning
    # bound leaves the page the budget minus that bound, and the note says so.
    reasoning_bound = artifact_builder_reasoning_bound(resolved_definition)
    budget_text = (
        f"output budget {effective_budget} tokens, of which the page may use "
        f"{effective_budget - reasoning_bound} (the reasoning is bounded at {reasoning_bound})"
        if reasoning_bound is not None and reasoning_bound < effective_budget
        else f"output budget {effective_budget} tokens"
    )
    ctx.artifact_builder_planning_note = (
        f"This turn's artifact builder is `{resolved_key}` — {budget_text}, context window "
        f"{resolved_definition.context_length} tokens. If you call artifact_draft, scope the "
        "plan's length and detail so the sub-agent can complete the document within that "
        "output budget."
    )


async def _ask_builder_before_build(ctx: ExecutionContext) -> bool:
    """Ask which model builds the page, when the turn has no builder choice yet (FRE-1999).

    The turn-start card (ADR-0122 §2) needs the word rule to find the request. A request in
    the owner's own words has no ``artifact_build_intent`` signal, so no card came and the
    default model built the page. This is the safety net: the card comes before the first
    ``artifact_draft`` call starts, so before any call to a paid builder. It runs in the
    parent task before the tool calls are dispatched. So the wait is outside the time limit
    of the tool, and the carrier that it sets reaches every call of the round.

    One question for each turn at most. A turn-start card, a stored preference, an earlier
    late card and a timeout all leave ``ctx.artifact_builder_resolution`` set, so a second
    build of the turn uses the same choice. ``artifact_build_intent_missed`` stays as a
    signal: it is logged here, once, when the card is raised.

    Args:
        ctx: The execution context of the turn.

    Returns:
        ``True`` when the turn ended during the wait (Stop, or the lifetime cap) and the caller
        must go to synthesis without dispatching. ``False`` otherwise.
    """
    from personal_agent.orchestrator.constraint_options import (  # noqa: PLC0415
        set_artifact_builder_resolution,
    )

    if ctx.artifact_builder_resolution is not None:
        return False
    if min(_turn_deadline_remaining(ctx), _turn_lifetime_remaining(ctx)) <= 0:
        # No time left to ask. The build reads no choice and logs the miss itself.
        return False

    log.info(
        "artifact_build_intent_missed",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        asked_at="build",
    )
    decision = await _maybe_pause_for_constraint(
        session_id=ctx.session_id,
        trace_id=ctx.trace_id,
        user_id=ctx.user_id,
        constraint="artifact_builder",
        context="Choose the model to build this artifact.",
        ctx=ctx,
    )
    if ctx.turn_stopped_early:
        return True
    if decision.resolution == "user_cancel" or _is_turn_cancelled(ctx.session_id):
        # Stop ends the wait and the turn. The next checkpoint is after the paid call.
        await _emit_turn_cancelled(session_id=ctx.session_id, trace_id=ctx.trace_id)
        _stop_turn_for_cancel(ctx)
        return True
    ctx.artifact_builder_resolution = decision
    set_artifact_builder_resolution(decision)
    log.info(
        "artifact_builder_resolved_at_build",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        action_id=str(decision),
        resolution=decision.resolution,
    )
    return False


def _fanout_trailer_tasks(
    sub_agent_results: "list[SubAgentResult]", skipped_tasks: list[str]
) -> list[tuple[str, str]]:
    """Task-name/stop-reason pairs the trailer names (ADR-0149 D4, amended 2026-09-11).

    The trailer's own trigger — broader than the pause's (:func:`_fanout_pause_tasks`):
    it fires on any worker that did not finish its task, whether or not its landing
    failed. A worker that stopped at its cap or time reserve and wrote a
    ``synthesized`` report landed; its task is still incomplete, and that is what
    the trailer discloses.

    Args:
        sub_agent_results: Dispatched workers' results.
        skipped_tasks: Plan task names never dispatched because the turn's budget
            was exhausted first (FRE-1397).

    Returns:
        ``(task_name, stop_reason)`` for every dispatched result with
        ``success == False``, followed by every skipped task with the pseudo stop
        reason ``"not_dispatched"``. Empty when every dispatched task completed.
    """
    incomplete: list[tuple[str, str]] = [
        (r.spec_task, r.stop_reason) for r in sub_agent_results if not r.success
    ]
    incomplete.extend((task, "not_dispatched") for task in skipped_tasks)
    return incomplete


def _fanout_pause_tasks(
    sub_agent_results: "list[SubAgentResult]", skipped_tasks: list[str]
) -> list[tuple[str, str]]:
    """Task-name/stop-reason pairs for every **failed landing** (ADR-0149 D4, amended 2026-09-11).

    The pause's own trigger — narrower than the trailer's
    (:func:`_fanout_trailer_tasks`). Two facts are kept apart: ``success == False``
    means the task was not finished; this predicate guards a landing that
    **failed** — no usable report exists at all. A worker that stopped at its cap
    or its reserve and wrote a ``synthesized`` report landed, even though its task
    is incomplete (the trailer's concern, not this one). Reading ``success`` here
    instead of ``report_kind`` is the defect the amendment removes: every capped
    or time-reserve worker carries ``success == False`` even with a good report,
    which paused every research turn.

    Args:
        sub_agent_results: Dispatched workers' results.
        skipped_tasks: Plan task names never dispatched because the turn's budget
            was exhausted first (FRE-1397).

    Returns:
        ``(task_name, stop_reason)`` for every dispatched result with
        ``report_kind`` of ``"ledger"`` or ``"narration"``, followed by every
        skipped task with the pseudo stop reason ``"not_dispatched"``. Empty when
        no worker's landing failed and nothing was skipped.
    """
    failed: list[tuple[str, str]] = [
        (r.spec_task, r.stop_reason)
        for r in sub_agent_results
        if r.report_kind in ("ledger", "narration")
    ]
    failed.extend((task, "not_dispatched") for task in skipped_tasks)
    return failed


def _fanout_trailer_text(
    sub_agent_results: "list[SubAgentResult]", skipped_tasks: list[str]
) -> str:
    """The deterministic trailer for an incomplete fan-out (ADR-0149 D4, amended 2026-09-11).

    Appended to the final answer outside the model's control — the model cannot
    remove or reword it. Fires whenever a synthesis call runs over a fan-out with
    any incomplete task, with or without a pause (:func:`_fanout_trailer_tasks`) —
    not only after an ``answer_from_partial`` pause decision.

    Args:
        sub_agent_results: Dispatched workers' results.
        skipped_tasks: Plan task names never dispatched.

    Returns:
        The trailer text, prefixed with a blank line so it reads as its own
        paragraph after the synthesized answer.
    """
    incomplete = _fanout_trailer_tasks(sub_agent_results, skipped_tasks)
    total = len(sub_agent_results) + len(skipped_tasks)
    named = ", ".join(f"{task}: {reason}" for task, reason in incomplete)
    return (
        f"\n\n— Research note: {len(incomplete)} of {total} sub-tasks did not "
        f"complete ({named}). Claims on those topics rest on partial results and "
        "are not verified by this turn's research."
    )


def _compose_fanout_stop_and_show(
    sub_agent_results: "list[SubAgentResult]",
    skipped_tasks: list[str],
    skip_reason: SkipReason | None = None,
) -> str:
    """Deterministic ``stop_and_show`` response — no model call (ADR-0149 D4).

    Args:
        sub_agent_results: Dispatched workers' results.
        skipped_tasks: Plan task names never dispatched.
        skip_reason: Why they were not dispatched (FRE-1501). ``None`` reads as
            the turn budget, the only reason before FRE-1501.

    Returns:
        Every dispatched task's name, terminal facts and report in full, then
        every skipped task.
    """
    parts = ["The sub-agent fan-out did not complete. Here is what each worker returned:\n"]
    for r in sub_agent_results:
        parts.append(
            f"\n### {r.spec_task} — stop={r.stop_reason}, report={r.report_kind}, "
            f"{r.tool_iterations} round(s), {r.tool_result_chars_absorbed:,} chars "
            f"absorbed\n{r.full_output}\n"
        )
    if skipped_tasks:
        parts.append(
            f"\n### Not dispatched — {SKIP_REASON_TEXT[skip_reason or 'turn_budget']}\n"
            f"{', '.join(skipped_tasks)}\n"
        )
    return "".join(parts)


async def step_init(
    ctx: ExecutionContext, session_manager: SessionManager, trace_ctx: TraceContext
) -> TaskState:
    """Initialize: determine intent and next action.

    For the skeleton implementation, this step:
    - Loads session message history
    - Adds the new user message
    - Queries memory graph for relevant context (Phase 2.2)
    - Determines if planning is needed (simple heuristic)
    - Transitions to PLANNING or LLM_CALL

    Args:
        ctx: Execution context.
        session_manager: Session manager.
        trace_ctx: Trace context.

    Returns:
        Next state (PLANNING or LLM_CALL).
    """
    # FRE-2034: a Stop between the acceptance of the request and the start of the turn. The first
    # checkpoint: nothing is loaded and no model is called. The turn ends with CANCELLED.
    if ctx.session_id and _is_turn_cancelled(ctx.session_id):
        await _emit_turn_cancelled(session_id=ctx.session_id, trace_id=ctx.trace_id)
        _stop_turn_for_cancel(ctx)
        return TaskState.SYNTHESIS

    # Load session and build message history
    session_message_count = 0
    messages_dropped_by_window = 0
    session = session_manager.get_session(ctx.session_id)
    if session:
        # FRE-1918: each replayed earlier user message carries its stored time.
        # FRE-1953: the notes of earlier turns are part of what the model reads.
        ctx.messages = stamp_replayed_turns(history_with_turn_notes(session.messages))
        session_message_count = len(ctx.messages)
        messages_dropped_by_window = session.messages_dropped_by_window

    # ADR-0156 A5.4 (FRE-1595): the skill-provided tools this session revealed, read once
    # per turn. A reveal in a concurrent turn of the session shows at the next turn.
    ctx.revealed_tools = await _load_revealed_tools(ctx)
    # FRE-2015: the present outline of the conversation, read once per turn. It rides the turn context.
    ctx.outline_block = await _load_outline_block(ctx)
    # FRE-2016: the decisions of the person on the facts check, read once per turn.
    ctx.fact_decisions = await _load_fact_decisions(ctx)

    # FRE-749: Check for pending cloud-attachment confirmation from a previous paused turn
    # and re-inject attachments if the user's message is affirmative.
    await _maybe_reinject_pending_cloud_attachment(ctx)

    # ADR-0102 §4 / FRE-685: check for a pending PDF page-budget continuation
    # offer from a previous over-budget document turn and re-inject the
    # requested pages if the user's message names a range (or affirms "all
    # of it") — appends onto whatever cloud-confirmation re-injection above
    # already placed on ctx.attachments.
    await _maybe_reinject_pending_document_continuation(ctx)

    # Add new user message — resolve current-turn raster attachments to image
    # blocks first (ADR-0101 §3/§4/§6, FRE-666), then PDF document attachments
    # (ADR-0102 §1/§3/§4/§5, FRE-684); widens content to a block list only when
    # there is something to inject (FRE-664 MessageContent).
    content: MessageContent = ctx.user_message
    resolved_blocks: tuple[dict[str, Any], ...] = ()  # image-only
    document_blocks: tuple[dict[str, Any], ...] = ()
    document_disclosures: tuple[str, ...] = ()
    native_pdf_page_count = 0
    if ctx.attachments:
        from personal_agent.orchestrator.attachment_resolution import resolve_attachments

        resolved = await resolve_attachments(
            ctx.attachments,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            # Turn-level call — no sub-agent task_id reaches this layer
            # (mirrors the route_traces convention: task_id NULL = turn-level).
            task_id=None,
        )
        resolved_blocks = resolved.blocks

        from personal_agent.orchestrator.document_resolution import (
            PDF_CONTENT_TYPES,
            resolve_documents,
        )

        if any(a.content_type in PDF_CONTENT_TYPES for a in ctx.attachments):
            doc_resolved = await resolve_documents(
                ctx.attachments,
                # Lazy — invoked by resolve_documents only if a document
                # actually classifies Tier 2 (ADR-0102 §1: Tier 1 must work
                # on any model, so this must never fire speculatively).
                resolve_tier2_delivery=lambda: _resolve_document_routing_key(
                    ctx, ModelRole.PRIMARY.value
                )[1],
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                task_id=None,
            )
            document_blocks = doc_resolved.blocks
            document_disclosures = doc_resolved.disclosures
            native_pdf_page_count = doc_resolved.native_pdf_page_count

            if doc_resolved.continuation_offers:
                # ADR-0102 §4 / FRE-685: this turn's page-budget-dropped
                # offer(s). MERGED into (not overwriting) whatever is already
                # pending — e.g. a second over-budget document from an
                # earlier turn that this turn never touched, or the trimmed
                # remainder _maybe_reinject_pending_document_continuation just
                # saved moments earlier in this same step_init call. A blind
                # overwrite here would silently clobber that still-live state
                # with only this turn's own offers (code-review finding).
                # Same artifact_id in both: union the dropped pages — this
                # turn's fresh assessment plus any not-yet-requested remainder.
                from dataclasses import asdict as _asdict

                existing_pending = await _load_pending_document_continuation(
                    ctx.session_id, trace_id=ctx.trace_id
                )
                merged_by_artifact: dict[str, dict[str, Any]] = {
                    o["artifact_id"]: o for o in (existing_pending or {}).get("offers") or []
                }
                for offer in doc_resolved.continuation_offers:
                    fresh = _asdict(offer)
                    prior = merged_by_artifact.get(offer.artifact_id)
                    if prior is not None:
                        fresh["dropped_pages"] = sorted(
                            set(prior.get("dropped_pages") or ()) | set(fresh["dropped_pages"])
                        )
                    merged_by_artifact[offer.artifact_id] = fresh

                await _save_pending_document_continuation(
                    ctx.session_id,
                    {
                        "offers": list(merged_by_artifact.values()),
                        "created_at": time.time(),
                        "ttl_seconds": 600,  # matches the cloud-confirmation pending TTL
                        "original_trace_id": ctx.trace_id,
                    },
                    trace_id=ctx.trace_id,
                )

            # Only force the whole turn onto the document-capable model if a
            # Tier-2 block actually survived into the message — a rejected
            # oversized native-PDF (used_tier2=True, blocks=()) must not drag
            # an otherwise document-free turn onto an escalated/cloud model
            # for no visible reason (code-review finding).
            if doc_resolved.used_tier2 and document_blocks:
                ctx.document_effective_model_key, _ = _resolve_document_routing_key(
                    ctx, ModelRole.PRIMARY.value
                )
                # Recomputed rather than captured off the closure above: the
                # callback's actual contract is to return only the delivery
                # mode to resolve_documents; this second call is cheap and
                # pure (config/profile lookups only, no I/O).

        ctx.attachment_disclosures = list(resolved.disclosures) + list(document_disclosures)
        all_blocks = resolved_blocks + document_blocks
        if all_blocks:
            content = (
                [{"type": "text", "text": ctx.user_message}, *all_blocks]
                if ctx.user_message
                else list(all_blocks)
            )
    ctx.messages.append({"role": "user", "content": content})

    # ADR-0101 §8b / FRE-691 + ADR-0102 §7b / FRE-686: pre-flight cloud-attachment
    # cost confirmation. An over-threshold cloud turn stops here with the estimate
    # + proceed/keep-local prompt and makes no model call until the user confirms
    # (AC-9/AC-10). Rasterized document pages are image_url blocks — cost-shape
    # identical to attachment images — so they fold into the same bucket; a native
    # PDF block is priced separately via native_pdf_page_count (one block can
    # represent many pages).
    cost_gate_blocks = resolved_blocks + tuple(
        b for b in document_blocks if b.get("type") == "image_url"
    )
    if (cost_gate_blocks or native_pdf_page_count) and not await _maybe_confirm_attachment_cost(
        ctx, cost_gate_blocks, native_pdf_page_count=native_pdf_page_count
    ):
        return TaskState.SYNTHESIS

    # --- ADR-0122 §2/§3d/§4/§5 (T5/FRE-930, T6/FRE-931): raise the per-build
    # artifact-builder decision at TURN START — before the first LLM call and any
    # tool runs — off the artifact_build_intent signal the gateway emits (T4/FRE-929).
    # The card determination depends on nothing the turn computes, so asking here (vs
    # the build boundary) moves it from ~117 s after the request to ~0 s (the AC-7
    # failure). Ordered AFTER the attachment_cost gate above: declining it returns
    # SYNTHESIS, so no build follows and a builder question first would be wasted
    # (§3d, AC-14 a/d). Also derives the resolved deployment's effective output
    # budget and context window for the planning step (§5/T6).
    await _maybe_resolve_artifact_builder(ctx)
    # ADR-0142 D4a (FRE-1392): the lifetime cap can bind during the pause above —
    # stop here rather than entering the gateway-driven/legacy routing below.
    if ctx.turn_stopped_early:
        return TaskState.SYNTHESIS

    # --- Gateway-driven path: skip inline routing and memory ---
    if ctx.gateway_output is not None:
        gw = ctx.gateway_output
        # FRE-944: evaluate the ADR-0081 §D3 cache-reset scheduler and emit its decision.
        # Every branch below this point ends in a return, so the reset call site further
        # down the function is unreachable on gateway-driven turns — which is all of them
        # (157/157 observed over 30 days) — leaving compaction entirely unobservable.
        # Placed at the TOP of the branch, not before one of the returns, so that every
        # gateway sub-path emits exactly once: the enforced-expansion path returns early
        # (mid-branch) and would otherwise stay silent, reproducing this very bug on a
        # subset of turns. Here ctx.messages already holds the loaded session history plus
        # this turn's user message, so the reading is the turn's real accumulation, taken
        # at the same point on every gateway sub-path.
        #
        # Note the two call sites do NOT measure the same thing: this one reads UNTRIMMED
        # history, whereas the legacy call site below runs after apply_context_window has
        # truncated. Consumers must not compare gateway- and legacy-sourced
        # accumulated_tokens as like-for-like. Untrimmed is the right reading here — the
        # §D3 accumulation ceiling (cache_frozen_accum_max_ratio, 0.50) exists to schedule
        # a reset BEFORE apply_context_window's 0.85 hard truncation backstop engages, so
        # measuring growth post-truncation would hide exactly the pressure it watches for.
        #
        # Deliberately evaluate-and-log ONLY: no reset is performed and ctx.messages is not
        # touched, keeping this to visibility with no compaction behaviour change. Whether
        # the reset itself should run on this path is the separate, larger review that this
        # emit exists to give ground truth to.
        _emit_cache_reset_decision(ctx, acting=False)
        # ADR-0154 D6 (FRE-1512): the size of the planner's history render for this turn,
        # stamped on the four register types before any expansion decision, so a turn
        # where the planner does not run still records the size it would have received.
        from personal_agent.orchestrator.expansion_controller import (  # noqa: PLC0415
            conversation_history_chars,
        )

        ctx.conversation_history_chars = conversation_history_chars(
            gw.intent.task_type, ctx.messages, settings.planner_history_max_chars
        )
        # ADR-0154 D2/D6 (FRE-1515): the gate's reason, on every turn the gate closed.
        ctx.planner_gate_reason = gw.decomposition.planner_gate_reason
        # FRE-945: the sibling conversation_context_loaded emit was dark for the identical
        # reason — its call site (below apply_context_window/_maybe_frozen_reset) sits below
        # this same branch's return. Placed here, at the top, for the same reason as the
        # call above: it covers every gateway sub-path, including the enforced-expansion
        # path that returns early.
        #
        # messages_truncated=0 here is a real structural fact, not a placeholder: this
        # function's own apply_context_window call (the only thing that truncates within
        # step_init) sits below the branch return and never runs on this path. It reports
        # only step_init's own truncation action — it says nothing about gateway Stage 7
        # (request_gateway/budget.py::apply_budget), which trims its own separate copy of
        # history (gw.context.messages) before step_init ever executes. Read at branch
        # entry, this describes ctx.messages as loaded-session-history-plus-this-turn's
        # message — not the final list some sub-paths (e.g. enforced expansion) go on to
        # append a synthesis message to afterward.
        #
        # estimated_tokens reads the same untrimmed ctx.messages, at the same point, as
        # _emit_cache_reset_decision's accumulated_tokens above — the two are expected to
        # read identically on gateway turns; see that call's comment for the untrimmed-vs-
        # trimmed measurement-point caveat, which applies here unchanged.
        _emit_conversation_context_loaded(
            ctx,
            total_messages_in_db=session_message_count,
            messages_loaded=len(ctx.messages),
            messages_truncated=0,
            estimated_tokens=estimate_messages_tokens(ctx.messages),
            stored_messages_before_window=session_message_count + messages_dropped_by_window,
            messages_dropped_by_window=messages_dropped_by_window,
        )
        # Use pre-assembled memory context.
        # FRE-1004: candidates are taken unconditionally — when Stage 7 dropped the
        # memory context to fit budget, ``memory_context`` is None but the candidates
        # are exactly what has to be recorded as dropped.
        ctx.recall_candidates = gw.context.recall_candidates
        # ADR-0148 D1/D2 (FRE-1478): unconditional, unlike memory_context below — a
        # NOTHING_RELEVANT turn and an UNAVAILABLE one both carry an empty
        # memory_context, and the status is exactly what tells them apart.
        ctx.memory_status = gw.context.memory_status
        if gw.context.memory_context:
            ctx.memory_context = gw.context.memory_context
            log.info(
                "memory_enrichment_completed",
                trace_id=ctx.trace_id,
                conversations_found=len(gw.context.memory_context),
            )
        # Populate operator identity in gateway path (was only wired for legacy path).
        # This is the live site: 186 executions over 30 days, versus zero for the legacy
        # one below (FRE-1150 investigation).
        try:
            from personal_agent.service.app import memory_service as _ms

            await _populate_operator_identity(ctx, _ms)
        # Broad by intent: the import of service.app pulls the whole app module graph, and
        # step_init must not fail a turn because the operator stanza could not be built.
        # The helper already handles its own failures; this covers the import itself.
        except Exception as _stanza_e:
            log.warning("operator_stanza_failed", error=str(_stanza_e), trace_id=ctx.trace_id)
        log.info(
            "step_init_gateway_path",
            trace_id=ctx.trace_id,
            task_type=gw.intent.task_type.value,
            complexity=gw.intent.complexity.value,
            has_memory=gw.context.memory_context is not None,
            has_operator_stanza=bool(ctx.operator_stanza),
        )
        if gw.intent.task_type.value == "memory_recall":
            # Gateway path returns early, so emit broad-recall telemetry here.
            # This keeps CP-26 observable even when inline memory query is skipped.
            log.info(
                "memory_recall_broad_query",
                trace_id=ctx.trace_id,
                entity_type_hints=_extract_entity_type_hints(ctx.user_message),
                entities_found=len(gw.context.memory_context or []),
                source="gateway_context",
            )
        from personal_agent.request_gateway.types import DecompositionStrategy

        if gw.decomposition.strategy in (
            DecompositionStrategy.HYBRID,
            DecompositionStrategy.DECOMPOSE,
        ):
            ctx.expansion_strategy = gw.decomposition.strategy.value
            ctx.expansion_constraints = gw.decomposition.constraints or {}

            from personal_agent.llm_client.factory import get_llm_client
            from personal_agent.orchestrator.expansion_controller import (
                ExpansionController,
            )
            from personal_agent.orchestrator.types import record_planner_outcome

            # FRE-958: the DISPATCH client (every run_sub_agent call) must be
            # built for role=SUB_AGENT (ADR-0033 client isolation), never PRIMARY.
            # sub_agent may be bound to a different placement (e.g. a cloud
            # provider) than primary; building for the wrong role dials the wrong
            # client/endpoint for every sub-agent call.
            llm_client = get_llm_client(role_name=ModelRole.SUB_AGENT.value)
            # FRE-1390: the PLANNER client is a SEPARATE, explicitly-built
            # client for role=PRIMARY. Decomposition is a reasoning judgement
            # about work that has not happened yet, and SUB_AGENT resolves to
            # its own worker mode with thinking hard-disabled (ADR-0145 D1,
            # config/model_roles.yaml) — the same catalog deployment PRIMARY
            # may resolve to, at a different effective mode.
            # A single shared client cannot serve both roles: LiteLLMClient's
            # dispatched deployment is fixed at construction, not by the
            # ``role`` kwarg passed to ``.respond()`` (that kwarg is a
            # telemetry label only) — so passing role=PRIMARY into a
            # SUB_AGENT-built client would keep silently dispatching to the
            # SUB_AGENT deployment. This must be a second client, not a
            # request-time override.
            # ADR-0154 D4 (FRE-1541): the planner asks for its own `planner` mode, the
            # deployment's default sampling with thinking off. A deployment that
            # declares no `planner` mode keeps its default mode (logged), so an
            # unqualified deployment never runs a mode nobody measured.
            planner_llm_client = get_llm_client(role_name=ModelRole.PRIMARY.value, mode="planner")
            controller = ExpansionController()
            # ADR-0088 D4: report progress at dispatch start so tool/context fields are
            # live during the (potentially multi-minute) expansion window. Cost itself
            # climbs from turn.model_call_completed events, not a per-loop accumulator.
            await _report_turn_progress(ctx)
            # FRE-1397: an ABSOLUTE deadline, computed once, here, before the
            # planner phase inside execute() runs — never a duration re-added
            # to time.monotonic() later, which would silently hand dispatch
            # back whatever time the planner call itself spent. Bounded by the
            # tighter of the two turn caps, mirroring step_llm_call's own
            # min(_turn_deadline_remaining, _turn_lifetime_remaining) (FRE-1392).
            _expansion_turn_deadline = time.monotonic() + min(
                _turn_deadline_remaining(ctx), _turn_lifetime_remaining(ctx)
            )
            # FRE-1776: built here and awaited below, raced against the user's cancel
            # event, so Stop ends the turn while the planner or a sub-agent runs.
            expansion = controller.execute(
                query=get_text_content(ctx.messages[-1].get("content", "")) if ctx.messages else "",
                strategy=gw.decomposition.strategy.value.upper(),
                llm_client=llm_client,
                planner_llm_client=planner_llm_client,
                trace_id=ctx.trace_id,
                messages=ctx.messages,
                constraints=ctx.expansion_constraints,
                session_id=ctx.session_id,
                eval_mode=ctx.eval_mode,
                turn_deadline_monotonic=_expansion_turn_deadline,
                # FRE-1382: the brainstem's per-turn load-shed signal, so far a
                # zero-check in decomposition.py only — the strategy's own
                # _MAX_TASKS cap bound fan-out regardless of the computed
                # budget. Tightens that cap, never relaxes it.
                expansion_budget=gw.governance.expansion_budget,
                # FRE-1467: the turn's identity, threaded to every sub-agent so
                # its granted tools are identity-scoped exactly as the primary's
                # are. Without this the sub-agent's TraceContext carries no
                # user_id, recall_personal_history can only raise, and every
                # search_memory read falls to its fail-closed path.
                user_id=ctx.user_id,
                authenticated=ctx.authenticated,
                # ADR-0149 D3 move 2: the same instant the primary's own volatile
                # block renders from, so a worker and its caller never disagree
                # about what day it is. The worker had no date at all before this.
                turn_started_at=ctx.turn_started_at,
                # FRE-1883: the same place, so a worker and its caller never disagree about
                # where the turn takes place or what the local time is.
                turn_place=ctx.turn_place,
                # ADR-0154 D5: the planner's memory digest, from the memory context
                # already in hand (no recall query). It reaches the planner call only.
                memory_digest=_build_planner_memory_digest(ctx.memory_context or []),
                # ADR-0154 D2: true exactly on a `planner_asked` turn. The planner may then
                # decline, and a decline or a failure returns the turn to the tool loop.
                planner_may_decline=gw.decomposition.reason == "planner_asked",
                # ADR-0154 D6: the record reaches the context as soon as the planner ends,
                # so a later phase that raises cannot lose it.
                on_planner_run=lambda run: record_planner_outcome(ctx, run),
                # FRE-442: a worker finding's source registers in this turn's registry,
                # so the primary can cite what a sub-agent read.
                source_registry=ctx.source_registry,
            )
            expansion_result = await _run_expansion_unless_cancelled(ctx, expansion)
            if expansion_result is None:
                await _emit_turn_cancelled(session_id=ctx.session_id, trace_id=ctx.trace_id)
                _stop_turn_for_cancel(ctx)
                return TaskState.SYNTHESIS

            ctx.expansion_plan = expansion_result.plan
            ctx.sub_agent_results = expansion_result.sub_agent_results
            ctx.sub_agents_dispatched = expansion_result.dispatched_count
            ctx.expansion_phase_results = expansion_result.phase_results
            ctx.expansion_skipped_tasks = expansion_result.skipped_tasks
            ctx.expansion_skip_reason = expansion_result.skip_reason

            if expansion_result.plan is not None and expansion_result.plan.is_fallback:
                # FRE-1413 AC-4: a keyword-split fallback plan must reach the
                # turn's own record, not only the structlog line below — this
                # is what OrchestratorResult["steps"] returns to the caller, so
                # a reader can tell a real decomposition from a keyword split
                # without a trace_id and a log query.
                ctx.steps.append(
                    {
                        "type": "warning",
                        "description": (
                            "Expansion planner fell back to a deterministic keyword "
                            "split — no model-generated decomposition was used for "
                            "this turn."
                        ),
                        "metadata": {"planner_fallback": True},
                    }
                )

            # FRE-1417 AC-4: a sub-agent that executed no tools cannot have
            # measured anything it reports — checked against every returned
            # result (including a failed/partial one; its summary still
            # reaches synthesis) so the claim is visible in
            # OrchestratorResult["steps"], not only a log line.
            for sub_result in expansion_result.sub_agent_results:
                if detect_unmeasured_claim(sub_result.tools_used, sub_result.full_output):
                    ctx.steps.append(
                        {
                            "type": "warning",
                            "description": (
                                f"Sub-agent task {sub_result.spec_task!r} made a "
                                "performance claim but its own capture record shows "
                                "zero tool executions — it could not have measured "
                                "what it reported."
                            ),
                            "metadata": {
                                "unmeasured_claim": True,
                                "task_id": str(sub_result.task_id),
                            },
                        }
                    )

            # ADR-0149 D4 (FRE-1484, amended 2026-09-11): the caller cannot hide
            # a failed landing. Two separate predicates. The pause
            # (_fanout_pause_tasks) guards a landing that FAILED — no usable
            # report at all (report_kind ledger/narration, or a skipped task)
            # — never a worker that merely stopped at its cap or reserve with a
            # good synthesized report; reading success there instead (the
            # original predicate) paused every research turn. The trailer
            # (_fanout_trailer_tasks) is broader: it discloses every incomplete
            # task whenever a synthesis call runs over the fan-out, with or
            # without a pause. Placed before the synthesis message is built, so
            # a fan-out with a failed landing never reaches the synthesis LLM
            # call unpaused.
            pause_tasks = _fanout_pause_tasks(
                expansion_result.sub_agent_results, expansion_result.skipped_tasks
            )
            trailer_tasks = _fanout_trailer_tasks(
                expansion_result.sub_agent_results, expansion_result.skipped_tasks
            )
            if pause_tasks:
                names = ", ".join(f"{task} ({reason})" for task, reason in pause_tasks)
                if ctx.eval_mode:
                    # A headless eval caller has nobody to answer a pause. Its
                    # artifact IS the answer, and a study scores the answer, so
                    # the default here is answer_from_partial with the
                    # trailer — applied at once, with no pause event and no
                    # wait on constraint_pause_timeout_seconds.
                    # stop_and_show needs an explicitly stored preference; no
                    # preference, a stored answer_from_partial, or the reserved
                    # always_pause all resolve the same way.
                    pref = await _load_constraint_preference(
                        ctx.user_id,
                        "sub_agent_fanout_incomplete",
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                    )
                    fanout_decision = (
                        "stop_and_show" if pref == "stop_and_show" else ("answer_from_partial")
                    )
                    fanout_source = "stored_preference" if pref == "stop_and_show" else "default"
                else:
                    fanout_decision = await _maybe_pause_for_constraint(
                        session_id=ctx.session_id,
                        trace_id=ctx.trace_id,
                        user_id=ctx.user_id,
                        constraint="sub_agent_fanout_incomplete",
                        context=(
                            f"{len(pause_tasks)} sub-task(s) failed to land: "
                            f"{names}. Answer from what was gathered, or stop and "
                            "show the worker reports?"
                        ),
                        ctx=ctx,
                    )
                    fanout_source = fanout_decision.resolution
                log.info(
                    "sub_agent_fanout_incomplete_decided",
                    decision=str(fanout_decision),
                    source=fanout_source,
                    eval_mode=ctx.eval_mode,
                    pause_task_count=len(pause_tasks),
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                )
                # ADR-0149 D4 (amended): the applied option and its source
                # reach the turn's own record, not only a log line, so a study
                # can read which policy each of its turns ran under.
                ctx.steps.append(
                    {
                        "type": "warning",
                        "description": (
                            "Sub-agent fan-out had a failed landing; applied "
                            f"{fanout_decision!r} ({fanout_source})."
                        ),
                        "metadata": {
                            "sub_agent_fanout_decision": str(fanout_decision),
                            "sub_agent_fanout_decision_source": fanout_source,
                            "sub_agent_fanout_pause_task_count": len(pause_tasks),
                        },
                    }
                )
                if fanout_decision == "stop_and_show":
                    ctx.final_reply = _compose_fanout_stop_and_show(
                        expansion_result.sub_agent_results,
                        expansion_result.skipped_tasks,
                        expansion_result.skip_reason,
                    )
                    # step_llm_call always appends the assistant's reply to
                    # ctx.messages before setting final_reply; this deterministic
                    # path must do the same, or a reusable Orchestrator/
                    # SessionManager caller loses the report from in-memory
                    # history (the HTTP path is unaffected — it persists
                    # result["reply"] separately via RequestCompletedEvent).
                    ctx.messages.append({"role": "assistant", "content": ctx.final_reply})
                    # FRE-1375 convention (_stop_turn_for_deadline/_lifetime_cap/
                    # _cancel): a deterministic, ungenerated reply is not a claim to
                    # verify — mark the turn stopped early so step_synthesis skips
                    # grounding verification instead of running an extra model call
                    # over (or, under "enforce", replacing) the worker reports this
                    # composes verbatim.
                    ctx.turn_stopped_early = True
                    return TaskState.SYNTHESIS

            if trailer_tasks:
                # The trailer's own (broader) trigger — fires whenever a
                # synthesis call runs over an incomplete fan-out, whether or
                # not a pause fired above, and even when nothing paused at all
                # (a worker that stopped at its cap or reserve with a good
                # report — fixture A). Appended once generation completes
                # (step_synthesis), outside the model's control.
                ctx.fanout_trailer = _fanout_trailer_text(
                    expansion_result.sub_agent_results, expansion_result.skipped_tasks
                )

            # Build synthesis context and append to messages. FRE-1397: also
            # fires when every task was skipped for turn-budget exhaustion
            # (sub_agent_results empty but skipped_tasks not) — otherwise the
            # primary never learns dispatch produced nothing, and the "not
            # run" report from AC-3 would be silently discarded here.
            if expansion_result.sub_agent_results or expansion_result.skipped_tasks:
                _append_synthesis_exchange(
                    ctx,
                    expansion_result.synthesis_context,
                    expansion_result.synthesis_directives,
                )
                ctx.synthesis_appended = True  # ADR-0154 D6 (FRE-1512)
                # FRE-1997 (repair): the helpers are back and their reports are in the request, so
                # the first call of the main model is a safe point too. Every early exit above (a
                # Stop, a pause, a composed reply) returned before this line, and a fan-out that
                # appended no reports (a planner that declined or failed) never reaches it.
                ctx.midturn_safe_point = True

            log.info(
                "expansion_controller_complete",
                mode="enforced",
                plan_is_fallback=expansion_result.plan.is_fallback
                if expansion_result.plan
                else None,
                sub_agent_count=len(expansion_result.sub_agent_results),
                successful=expansion_result.successful_count,
                degraded=expansion_result.degraded,
                trace_id=ctx.trace_id,
            )

            # ADR-0088 D3: FRE-501's per-loop cost rollup is removed — the live meter
            # now climbs from turn.model_call_completed events (every model call,
            # including these sub-agents, publishes one from the cost boundary) and the
            # durable row's authoritative cost is SUM(api_costs). Report progress so the
            # tool/context fields refresh after expansion.
            await _report_turn_progress(ctx)

            # Go directly to synthesis LLM call
            return TaskState.LLM_CALL
        return TaskState.LLM_CALL

    # Apply context window controls before LLM usage to prevent overflow.
    input_messages_count = len(ctx.messages)
    estimated_tokens = 0
    # ADR-0081 §D3 Decision 4: under the frozen append-only layout the transient
    # re-derivation (re-inserting a popped summary at a fixed index every turn)
    # is a cache-buster, so it is gone — compaction is the scheduled reset below
    # and apply_context_window keeps only its pure truncation role. (The legacy
    # pre-ADR-0081 compression_manager summary path was retired with the
    # cache_frozen_layout_enabled flag — FRE-941.)
    ctx.messages = apply_context_window(
        ctx.messages,
        # FRE-972: the session's selected-model window, not the static
        # local-Qwen budget — a larger-window cloud primary must not be
        # truncated as if it only had settings.context_window_max_tokens.
        max_tokens=_resolve_context_max(),
        strategy=settings.conversation_context_strategy,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        compressed_summary=None,
    )

    # ADR-0081 §D3: cache-aware compaction scheduler. When the run reaches the
    # cost/quality optimum (or the token ceiling), compact to a frozen reset
    # that re-establishes a reusable prefix; otherwise hold (history stays a
    # strict forward extension). No-op when the flag is off.
    await _maybe_frozen_reset(ctx)

    estimated_tokens = estimate_messages_tokens(ctx.messages)

    _emit_conversation_context_loaded(
        ctx,
        total_messages_in_db=session_message_count,
        messages_loaded=len(ctx.messages),
        messages_truncated=max(0, input_messages_count - len(ctx.messages)),
        estimated_tokens=estimated_tokens,
        stored_messages_before_window=session_message_count + messages_dropped_by_window,
        messages_dropped_by_window=messages_dropped_by_window,
    )

    # Query memory graph for relevant context (Phase 2.2)
    if settings.enable_memory_graph:
        # ADR-0148 D1 (master bounce, PR #1131): this path is reachable — both service
        # entrypoints fall back here with gateway_output=None whenever the gateway
        # pipeline raises — so it must report its own outcome. Left at its
        # NOT_REPORTED default (which composes UNAVAILABLE, D3) this branch could
        # populate real memory into ctx.memory_context while the rendered state told
        # the model its records could not be reached — a lie during exactly the
        # moment (graceful degradation) that makes it worst. Coarser-grained than the
        # gateway path's per-arm reporting (this legacy path has no equivalent), but
        # each of the two sub-paths below reports COMPLETED/FAILED for what it did.
        _legacy_recall = RecallStageReport(cause="legacy_recall_not_attempted")
        try:
            from personal_agent.memory.models import MemoryQuery
            from personal_agent.memory.service import MemoryService

            memory_service: MemoryService | None = None
            global_memory_service: MemoryService | None = None
            try:
                from personal_agent.service.app import memory_service as global_memory_service

                if global_memory_service and global_memory_service.connected:
                    memory_service = global_memory_service
            except ImportError, AttributeError:
                memory_service = MemoryService()
                await memory_service.connect()

            if memory_service and memory_service.connected:
                conversations_found = 0

                potential_entities: list[str] = []
                if is_memory_recall_query(ctx.user_message):
                    # Broad recall path (ADR-0025): no entity names to match
                    entity_type_hints = _extract_entity_type_hints(ctx.user_message)
                    try:
                        broad = await memory_service.query_memory_broad(
                            entity_types=entity_type_hints or None,
                            recency_days=90,
                            limit=20,
                            trace_id=ctx.trace_id,
                            query_text=ctx.user_message,
                            # FRE-673: thread request identity so 'group'-visibility
                            # memory is revealed by the chokepoint filter (FRE-229).
                            user_id=ctx.user_id,
                            authenticated=ctx.authenticated,
                        )
                        ctx.memory_context = _format_broad_recall(broad)
                        # ADR-0126 T1 (FRE-1015): a second, independent entity producer
                        # outside request_gateway/context.py -- push each recalled
                        # entity's current stance in before the candidate record below
                        # is built, so it reflects the enriched list. Fail-closed: a
                        # stance-layer fault omits enrichment, never fails the turn.
                        if ctx.memory_context and ctx.authenticated:
                            from personal_agent.request_gateway.context import (
                                _entity_names_from_memory_context,
                                _stance_context_items,
                            )

                            entity_names = _entity_names_from_memory_context(ctx.memory_context)
                            if entity_names:
                                try:
                                    stances = await memory_service.query_current_stances(
                                        entity_names,
                                        authenticated=ctx.authenticated,
                                        user_id=ctx.user_id,
                                        trace_id=ctx.trace_id,
                                    )
                                    ctx.memory_context.extend(
                                        _stance_context_items(entity_names, stances)
                                    )
                                except Exception as stance_err:
                                    log.warning(
                                        "stance_enrichment_failed",
                                        trace_id=ctx.trace_id,
                                        error=str(stance_err),
                                    )
                        # FRE-1004: legacy path — no gateway candidates to inherit,
                        # so the recalled set is its own candidate set.
                        ctx.recall_candidates = build_recall_candidates(ctx.memory_context, {})
                        conversations_found = len(ctx.memory_context)
                        log.info(
                            "memory_recall_broad_query",
                            trace_id=ctx.trace_id,
                            entity_type_hints=entity_type_hints,
                            entities_found=len(broad.get("entities", [])),
                        )
                        _legacy_recall = RecallStageReport(RecallOutcome.COMPLETED)
                    except Exception as broad_err:
                        log.warning(
                            "memory_recall_broad_query_failed",
                            trace_id=ctx.trace_id,
                            error=str(broad_err),
                        )
                        log.info(
                            "memory_recall_broad_query",
                            trace_id=ctx.trace_id,
                            entity_type_hints=entity_type_hints,
                            entities_found=0,
                            query_error=str(broad_err),
                        )
                        _legacy_recall = RecallStageReport(
                            RecallOutcome.FAILED, "legacy_broad_recall_failed"
                        )
                else:
                    # Entity-name match path (existing)
                    words = ctx.user_message.split()
                    potential_entities = [
                        w.strip('",.:;!?') for w in words if len(w) > 3 and w[0].isupper()
                    ]
                    if potential_entities:
                        # ADR-0126 T2 (FRE-1017, codex plan-review MAJOR finding): this
                        # sub-branch previously had no local guard, unlike the
                        # broad-recall sub-branch above -- an exception here jumped
                        # straight past the behavioural-injection hook below to the
                        # outer except at the bottom of this function, which would
                        # make T2's "always-present" guarantee silently disappear
                        # whenever entity-match recall failed for an unrelated reason.
                        try:
                            query = MemoryQuery(
                                entity_names=potential_entities[:5],
                                limit=5,
                                recency_days=30,
                            )
                            result = await memory_service.query_memory(
                                query,
                                feedback_key=ctx.session_id,
                                query_text=ctx.user_message,
                                # FRE-698: thread trace+session so the reranker fired inside
                                # query_memory emits join keys for the ADR-0074 probe.
                                trace_id=ctx.trace_id,
                                session_id=ctx.session_id,
                                # FRE-673: thread request identity so 'group'-visibility
                                # memory is revealed by the chokepoint filter (FRE-229).
                                user_id=ctx.user_id,
                                authenticated=ctx.authenticated,
                            )
                            ctx.memory_context = [
                                {
                                    "conversation_id": conv.turn_id,
                                    "timestamp": conv.timestamp.isoformat(),
                                    "user_message": conv.user_message,
                                    "summary": conv.summary
                                    or mark_truncated(conv.user_message, 400),
                                    "key_entities": conv.key_entities,
                                    # FRE-1884: stored town and local time, only when they exist.
                                    **(
                                        {"place": conv.place_text_fields}
                                        if conv.place_text_fields
                                        else {}
                                    ),
                                }
                                for conv in result.conversations
                            ]
                            # FRE-1004: legacy path — see the broad-recall branch above.
                            ctx.recall_candidates = build_recall_candidates(ctx.memory_context, {})
                            conversations_found = len(ctx.memory_context)
                            log.info(
                                "memory_enrichment_completed",
                                trace_id=ctx.trace_id,
                                conversations_found=conversations_found,
                            )
                            _legacy_recall = RecallStageReport(RecallOutcome.COMPLETED)
                        except Exception as entity_match_err:
                            log.warning(
                                "memory_entity_match_query_failed",
                                trace_id=ctx.trace_id,
                                error=str(entity_match_err),
                            )
                            _legacy_recall = RecallStageReport(
                                RecallOutcome.FAILED, "legacy_entity_match_failed"
                            )
                    else:
                        # No candidate names in the message to match against. Mirrors
                        # request_gateway/context.py's own declared limit for the
                        # identical case (FRE-1476): this cannot distinguish "the
                        # message genuinely names nothing" from "name resolution
                        # failed", and over-claims COMPLETED in the second case.
                        # FRE-1481 (Needs Approval) owns fixing that class of
                        # collapse; this path stays consistent with the gateway
                        # path's own answer rather than diverging on it here.
                        _legacy_recall = RecallStageReport(RecallOutcome.COMPLETED)

                # ADR-0126 T2 (FRE-1017): standing behavioural stances, independent of
                # what either recall sub-branch above selected -- present whenever
                # memory_service is connected, not gated on entity recall (D2).
                if ctx.authenticated:
                    from personal_agent.request_gateway.context import (
                        CURATED_BEHAVIOURAL_STANCE_TARGETS,
                        _behavioural_stance_context_items,
                    )

                    try:
                        behavioural_stances = await memory_service.query_current_stances(
                            list(CURATED_BEHAVIOURAL_STANCE_TARGETS),
                            authenticated=ctx.authenticated,
                            user_id=ctx.user_id,
                            trace_id=ctx.trace_id,
                        )
                        behavioural_items = _behavioural_stance_context_items(behavioural_stances)
                        if behavioural_items:
                            if ctx.memory_context is None:
                                ctx.memory_context = []
                            ctx.memory_context.extend(behavioural_items)
                            ctx.recall_candidates = build_recall_candidates(ctx.memory_context, {})
                    except Exception as behavioural_err:
                        log.warning(
                            "behavioural_stance_injection_failed",
                            trace_id=ctx.trace_id,
                            error=str(behavioural_err),
                        )

                # Populate operator identity (FRE-213 / ADR-0052) while service is
                # connected. Unreachable in production — every live entrypoint passes a
                # gateway_output, so the branch above returns first (FRE-1150).
                await _populate_operator_identity(ctx, memory_service)

                if memory_service != global_memory_service:
                    await memory_service.disconnect()

            elif is_memory_recall_query(ctx.user_message):
                # Broad recall intent without a connected MemoryService (e.g. Neo4j
                # used only by second_brain). Still emit telemetry so eval/harness
                # can observe the recall path (ADR-0025).
                log.info(
                    "memory_recall_broad_query",
                    trace_id=ctx.trace_id,
                    entity_type_hints=_extract_entity_type_hints(ctx.user_message),
                    entities_found=0,
                    skipped_reason="memory_service_unavailable",
                )
                _legacy_recall = RecallStageReport(RecallOutcome.FAILED, "memory_not_connected")
            else:
                # Memory graph enabled but service not connected and not a recall-only path.
                _legacy_recall = RecallStageReport(RecallOutcome.FAILED, "memory_not_connected")
        except Exception as e:
            log.warning(
                "memory_enrichment_failed",
                trace_id=ctx.trace_id,
                error=str(e),
                exc_info=True,
            )
            _legacy_recall = RecallStageReport(RecallOutcome.FAILED, "memory_enrichment_failed")

        # ADR-0148 D1 (master bounce, PR #1131): compose from whatever ctx.memory_context
        # actually ended up holding — after the behavioural-stance injection above, so a
        # standing-stance-only context still classifies as NOTHING_RELEVANT rather than
        # POPULATED (D2 scopes the status to the recall layer here exactly as it does on
        # the gateway path).
        ctx.memory_status = MemoryStatusReport(
            recall=_legacy_recall,
            admission=classify_recall_admission(ctx.memory_context),
        )

    needs_planning = False

    if needs_planning:
        return TaskState.PLANNING
    return TaskState.LLM_CALL


async def step_planning(
    ctx: ExecutionContext, session_manager: SessionManager, trace_ctx: TraceContext
) -> TaskState:
    """Use reasoning model to create an execution plan.

    This is a placeholder for future planning functionality.
    For skeleton, just transition to LLM_CALL.

    Args:
        ctx: Execution context.
        session_manager: Session manager.
        trace_ctx: Trace context.

    Returns:
        Next state (LLM_CALL).
    """
    # TODO: Call LLM with planning prompt
    # TODO: Parse plan, store in ctx.current_plan
    ctx.current_plan = {"status": "placeholder"}
    return TaskState.LLM_CALL


# Shared between the stub text this writes and the already-stubbed check below,
# so the two can never drift apart (FRE-1527).
_STUBBED_TOOL_RESULT_PREFIX = "[stubbed: "


def _trim_messages_for_context_retry(
    messages: list[dict[str, Any]],
    keep_call_ids: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], int, int]:
    """Stub every tool result but the newest, once, after a context-window rejection (FRE-1527).

    The primary tool loop has no proactive reserve the way
    :func:`~personal_agent.orchestrator.sub_agent._trim_for_landing` does for sub-agent
    landings (FRE-1522) — this only runs reactively, after the model server has already
    rejected a call for being too large, so there is no size target to trim down to:
    every droppable tool result is stubbed unconditionally, in one pass.
    ``step_llm_call`` retries the call exactly once on the result; a second rejection
    falls through to the turn's normal error handling rather than trimming again.

    Never touches the system prompt (not part of ``messages`` on the primary path — it
    is a separate ``respond()`` parameter) or any ``user``/``assistant`` message — only
    ``role == "tool"`` messages are ever stubbed. Never touches the newest tool result
    either, so the retried call still sees at least the most recent tool output.

    Never touches a tool result whose ``tool_call_id`` is in ``keep_call_ids``: the skill
    bodies and skill files ``read_skill`` loaded in this turn (ADR-0156 D2.4).

    A later, separate rejection in the same turn (a fresh ``step_llm_call`` round
    that also overflows) calls this again over ``ctx.messages``, which by then may
    already hold a message this function stubbed earlier — that one is excluded from
    ``droppable`` rather than stubbed again: re-stubbing already-tiny placeholder text
    drops nothing new and would report a misleading, near-zero ``dropped_chars`` for
    what looks like a real trim (codex review, PR #1183).

    Args:
        messages: The full message list the rejected call sent.
        keep_call_ids: Tool-call ids whose results stay verbatim.

    Returns:
        A tuple of (message list, tool results dropped, characters dropped). Returns
        the SAME input list object, unmodified, when there is nothing to drop (no tool
        messages, only one, or every older one is already stubbed) — the caller reads
        ``dropped_results`` to tell a no-op apart from a real trim.
    """
    # FRE-1360: recalled memory and worker reports ride harness tool results. They are
    # never stubbed — their earlier carriers (the volatile fence, a user message) never
    # were, and stubbing them would cut the turn's recall rather than an old tool output.
    tool_indices = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "tool"
        and not is_harness_tool_result(m)
        and m.get("tool_call_id") not in keep_call_ids
    ]
    droppable = [
        i
        for i in tool_indices[:-1]  # every tool result except the newest
        if not str(messages[i].get("content") or "").startswith(_STUBBED_TOOL_RESULT_PREFIX)
    ]
    if not droppable:
        return messages, 0, 0
    trimmed = list(messages)
    dropped_results = 0
    dropped_chars = 0
    for i in droppable:
        original = trimmed[i]
        content = str(original.get("content") or "")
        tool_name = str(original.get("name") or "tool")
        trimmed[i] = {
            **original,
            "content": (
                f"{_STUBBED_TOOL_RESULT_PREFIX}{tool_name} result, {len(content):,} chars, "
                "dropped after a context-window rejection]"
            ),
        }
        dropped_results += 1
        dropped_chars += len(content)
    return trimmed, dropped_results, dropped_chars


def _handle_llm_call_deadline_timeout(
    ctx: ExecutionContext,
    *,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
    lifetime_remaining: float,
    deadline_remaining: float,
) -> TaskState:
    """Turn a primary-call timeout into a graceful stop, not a failure (ADR-0142 D4a).

    Shared by the original call in :func:`step_llm_call` and its one context-window
    retry (FRE-1527): a timeout on either call means the turn ran out of its work
    deadline or its absolute lifetime cap mid-call — whichever budget was tighter — and
    both are graceful stops, not errors: ``ctx.final_reply`` is populated and the turn
    ends ``COMPLETED``, not ``FAILED``. Before FRE-1527 the retry had no timeout branch
    of its own, so a retry that timed out fell through to the generic error path and
    the turn ended FAILED — the same budget exhaustion the first attempt already
    handles gracefully.

    Args:
        ctx: Execution context.
        model_role: The role the call used.
        trace_ctx: Trace context, for the completion log's parent span id.
        span_id: This step's span id.
        lifetime_remaining: Seconds left in the turn's absolute lifetime cap, as
            measured at the point the timed-out call was dispatched.
        deadline_remaining: Seconds left in the turn's work deadline, as measured at
            the same point.

    Returns:
        Always TaskState.SYNTHESIS.
    """
    if lifetime_remaining <= deadline_remaining:
        log.warning(
            "turn_lifetime_cap_exceeded_mid_call",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            budget_seconds=settings.orchestrator_turn_lifetime_seconds,
        )
        _stop_turn_for_lifetime_cap(ctx)
    else:
        log.warning(
            "turn_wall_clock_budget_exceeded_mid_call",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            budget_seconds=settings.orchestrator_task_timeout_seconds,
        )
        _stop_turn_for_deadline(ctx)
    # ADR-0074 §I3: pair the STEP_PLANNING_STARTED emitted above this try
    # with a completion, matching the success/error exits below.
    log.info(
        STEP_PLANNING_COMPLETED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
        status="deadline_exceeded",
        next_state="synthesis",
    )
    return TaskState.SYNTHESIS


async def _call_primary_llm(
    ctx: ExecutionContext,
    llm_client: Any,
    *,
    respond_role: ModelRole,
    messages: list[dict[str, Any]],
    system_prompt: str | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: Any,
    span_ctx: Any,
    max_retries_override: int | None,
    prompt_identity: Any,
    remaining: float,
    phase: Any,
    detail: str | None,
    span_id: str,
    trace_ctx: TraceContext,
    model_role: ModelRole,
) -> "LLMResponse | TaskState":
    """Make one primary ``respond()`` call, racing the user's cancel event (ADR-0076/FRE-1375).

    Shared by the original call in :func:`step_llm_call` and its one context-window
    retry (FRE-1527), so both get identical cancel-race and timeout-bounding behavior
    — codex review of PR #1183 caught the retry silently skipping the cancel race,
    which meant pressing Stop during recovery did nothing until the retry itself
    completed or timed out.

    Args:
        ctx: Execution context.
        llm_client: The resolved LLM client for this call.
        respond_role: The role to call ``respond()`` with.
        messages: The message list to send.
        system_prompt: The system prompt to send.
        tools: Tool definitions, or an empty/falsy value for none.
        tool_choice: The tool-choice directive for this call.
        span_ctx: The span-scoped trace context for this call.
        max_retries_override: Transport-level retry override for this call.
        prompt_identity: The prompt identity to send, for cache tracking.
        remaining: Seconds to bound this call to.
        phase: The transport phase (``Phase.PLANNING``/``Phase.SYNTHESIS``) to
            bracket this call with.
        detail: Phase detail string (e.g. ``"round 2"``), or ``None``.
        span_id: This step's span id, for logging.
        trace_ctx: Trace context, for the cancel-exit completion log.
        model_role: The role the call used, for logging.

    Returns:
        The raw ``LLMResponse`` on success, or ``TaskState.SYNTHESIS`` if the user
        cancelled mid-generation — ``ctx.final_reply`` is already populated in that
        case via :func:`_stop_turn_for_cancel`.

    Raises:
        TimeoutError: If the call outruns ``remaining``. The caller decides how to
            turn that into a graceful stop
            (:func:`_handle_llm_call_deadline_timeout`), since the two call sites log
            different remaining-budget numbers.
    """
    from personal_agent.llm_client.concurrency import InferencePriority  # noqa: PLC0415
    from personal_agent.transport.agui.live_stream import (  # noqa: PLC0415
        LiveDeltaForwarder,
        current_answer_stream,
    )
    from personal_agent.transport.agui.transport import phase_span  # noqa: PLC0415

    # FRE-675: this is the user-facing primary call, the only one that streams its deltas to
    # the client. The planner, sub-agent, compaction, extraction and judge calls reach
    # ``respond()`` by other doors and pass no sink. The forwarder flushes what it holds when
    # the block ends, whatever the outcome (a Stop cancels the call).
    # FRE-675: the answer text streams only while grounding is not in ``enforce`` mode. There
    # the reply can be rewritten after the model wrote it (the cite-only retry), so the text
    # goes out whole at the end. A turn with no answer stream (CLI, ``/chat``) streams none.
    _answer_stream = (
        current_answer_stream() if settings.grounding_verification_mode != "enforce" else None
    )
    _forwarder = (
        LiveDeltaForwarder(ctx.session_id, answer=_answer_stream) if ctx.session_id else None
    )
    _sink_kwargs: dict[str, Any] = {"delta_sink": _forwarder} if _forwarder is not None else {}
    async with (
        phase_span(session_id=ctx.session_id, phase=phase, detail=detail),
        _forwarder if _forwarder is not None else contextlib.nullcontext(),
    ):
        _respond_coro = llm_client.respond(
            role=respond_role,
            messages=messages,
            system_prompt=system_prompt,
            tools=tools if tools else None,
            tool_choice=tool_choice,
            trace_ctx=span_ctx,
            previous_response_id=ctx.last_response_id,
            max_retries=max_retries_override,
            priority=InferencePriority.USER_FACING,
            prompt_identity=prompt_identity,
            **_sink_kwargs,
        )
        _cancel_event = _get_cancel_event(ctx.session_id) if ctx.session_id else None
        if _cancel_event is None:
            _reply: LLMResponse | TaskState = await asyncio.wait_for(
                _respond_coro, timeout=remaining
            )
            return _reply

        # ADR-0076 / FRE-1375: race the call against the user's cancel event too, so
        # Stop aborts an in-flight generation instead of only being read between tool
        # rounds (where a turn almost never is). Two real tasks via asyncio.wait
        # rather than a watcher cancelling the inner future out-of-band from
        # asyncio.wait_for's own timeout — mixing two independent cancellation
        # sources on one future is fragile across asyncio's cancel/uncancel
        # bookkeeping (codex plan-review).
        _respond_task = asyncio.ensure_future(_respond_coro)
        _cancel_wait_task = asyncio.ensure_future(_cancel_event.wait())
        _race_tasks = (_respond_task, _cancel_wait_task)
        try:
            done, _pending = await asyncio.wait(
                _race_tasks,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            # Unconditional: runs even if this await is itself cancelled from
            # outside (a turn-level cancellation), so _respond_task is never
            # orphaned still generating and holding its concurrency slot (codex
            # plan-review).
            for _t in _race_tasks:
                if not _t.done():
                    _t.cancel()
            await asyncio.gather(*_race_tasks, return_exceptions=True)

        # Cancel checked first: if both complete in the same asyncio.wait() call,
        # Stop must win — a response landing in the same instant as a cancel must
        # never be delivered (AC-3).
        if _cancel_wait_task in done:
            log.info(
                "user_cancel_mid_generation",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                span_id=span_id,
            )
            await _emit_turn_cancelled(session_id=ctx.session_id, trace_id=ctx.trace_id)
            _stop_turn_for_cancel(ctx)
            log.info(
                STEP_PLANNING_COMPLETED,
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                span_id=span_id,
                parent_span_id=trace_ctx.parent_span_id,
                model_role=model_role.value,
                channel=ctx.channel.value,
                status="user_cancelled",
                next_state="synthesis",
            )
            return TaskState.SYNTHESIS
        if _respond_task in done:
            return cast("LLMResponse", _respond_task.result())
        raise TimeoutError


async def _finalize_llm_call_success(
    ctx: ExecutionContext,
    response: "LLMResponse",
    *,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
    cite_only_retry: bool,
    tool_strategy: "ToolCallingStrategy",
    step_start_time: float,
    generation_bound: int | None = None,
    output_cap: int | None = None,
    provider: str | None = None,
    forced_answer: bool = False,
) -> TaskState:
    """Apply a successful primary ``respond()`` result, then end the streamed generation.

    The body is :func:`_apply_llm_call_success`. This wrapper ends the generation of the answer
    stream after it, whatever the body did (FRE-675, FRE-1953). A reply with tool calls takes
    its streamed text back, as the turn drops the preface. When the body accepted the reply and
    kept its text as a note, the note goes out first and the stream waits until it was sent, so
    that the note comes before the first ``TOOL_CALL_START`` of the round. Every other exit (a
    cut, a discarded or a broken reply) leaves no note.

    Args and returns are those of :func:`_apply_llm_call_success`.
    """
    ctx.pending_note = None
    try:
        return await _apply_llm_call_success(
            ctx,
            response,
            model_role=model_role,
            trace_ctx=trace_ctx,
            span_id=span_id,
            cite_only_retry=cite_only_retry,
            tool_strategy=tool_strategy,
            step_start_time=step_start_time,
            generation_bound=generation_bound,
            output_cap=output_cap,
            provider=provider,
            forced_answer=forced_answer,
        )
    finally:
        from personal_agent.transport.agui.live_stream import (  # noqa: PLC0415
            current_answer_stream,
        )

        note, ctx.pending_note = ctx.pending_note, None
        _streamed_answer = current_answer_stream()
        queued = False
        if _streamed_answer is not None:
            queued = _streamed_answer.end_generation(
                ends_in_tool_call=bool(response["tool_calls"]), note=note
            )
            await _streamed_answer.drain()
        if note is not None and not queued and ctx.session_id:
            await _push_note_without_stream(ctx.session_id, note)


async def _push_note_without_stream(session_id: str, note: "TurnNote") -> None:
    """Send a note of a turn that has no answer stream (grounding in ``enforce`` mode)."""
    from personal_agent.transport.agui.transport import _push_event  # noqa: PLC0415
    from personal_agent.transport.events import TextNoteEvent  # noqa: PLC0415

    await _push_event(
        TextNoteEvent(text=note.text, tools_before=note.tools_before, session_id=session_id),
        session_id,
    )


async def _apply_llm_call_success(
    ctx: ExecutionContext,
    response: "LLMResponse",
    *,
    model_role: ModelRole,
    trace_ctx: TraceContext,
    span_id: str,
    cite_only_retry: bool,
    tool_strategy: "ToolCallingStrategy",
    step_start_time: float,
    generation_bound: int | None = None,
    output_cap: int | None = None,
    provider: str | None = None,
    forced_answer: bool = False,
) -> TaskState:
    """Apply a successful primary ``respond()`` result to ``ctx`` and pick the next state.

    Shared by the normal call in :func:`step_llm_call` and its one context-window
    retry (FRE-1527) — the two differ only in which ``messages`` were sent, not in how
    a successful response updates ``ctx`` (cost, history, steps, next state).

    Args:
        ctx: Execution context.
        response: The successful LLM response.
        model_role: The role the call used.
        trace_ctx: Trace context, for the completion log's parent span id.
        span_id: This step's span id.
        cite_only_retry: Whether this call was a grounding cite-only retry
            (ADR-0151 D3) — its tool calls are dropped if present.
        tool_strategy: The resolved tool-calling strategy, for logging.
        step_start_time: ``time.time()`` at the top of the step, for duration_ms.
        generation_bound: The ``max_tokens`` a local primary request carried
            (:func:`_local_generation_bound`), or ``None`` for a cloud call. When set and
            the response stopped with ``finish_reason == "length"``, the turn ends with an
            honest reply (FRE-1562): the cut-off content and any partial tool calls are
            dropped, so neither runs nor enters history.
        output_cap: The ``max_tokens`` a cloud primary request carried
            (:func:`_cloud_output_cap`), or ``None`` for a local call. When set and the response
            stopped with ``finish_reason == "length"`` (FRE-1697): a reply with no text and no
            tool call fails the turn; a cut tool call is answered with an ``output_cut`` result
            once, and a second one fails the turn. A reply with answer text keeps its old path.
        provider: The provider of the answering deployment, for the event that records a broken
            tool-call reply (FRE-1801).
        forced_answer: Whether the call was a forced last answer with the tools withdrawn
            (``is_synthesizing`` in :func:`step_llm_call`). A broken reply then gets a forced
            retry with the tools withdrawn (FRE-1801).

    Returns:
        TOOL_EXECUTION when the response carries tool calls, else SYNTHESIS. LLM_CALL after a
        cut tool call, FAILED after an output-cap stop that gave no usable result.
    """
    # Extract response content and tool calls
    response_content = response["content"] or ""
    response_tool_calls = response["tool_calls"] or []
    raw_tool_calls = response_tool_calls

    # ADR-0151 D3 (FRE-1509): the cite-only retry never executes a tool. The request
    # pins tool_choice="none", but a non-native strategy cannot carry the pin and a
    # backend may ignore it. Dropping the calls here keeps the retry to one generation
    # that can cite only what the turn already registered.
    if cite_only_retry and response_tool_calls:
        log.warning(
            "grounding_cite_only_retry_tool_calls_dropped",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tool_call_count=len(response_tool_calls),
            tool_strategy=tool_strategy.value,
        )
        response_tool_calls = []

    # Track response_id for stateful /v1/responses API
    if response.get("response_id"):
        ctx.last_response_id = response["response_id"]

    duration_ms = int((time.time() - step_start_time) * 1000)
    total_tokens = response.get("usage", {}).get("total_tokens", 0)
    prompt_tokens = response.get("usage", {}).get("prompt_tokens", 0)
    completion_tokens = response.get("usage", {}).get("completion_tokens", 0)

    # Accumulate the primary loop's per-call cost — this feeds the durable row's
    # cost_live_usd for primary turns (ADR-0088 D3); the live meter itself climbs from
    # turn.model_call_completed events. Report progress so tool/context refresh.
    ctx.turn_cost_usd += float(response.get("cost_usd") or 0.0)
    # FRE-1326: capture the real, provider-reported input-token count for the
    # status-bar context meter. Guarded on truthy — a response that genuinely omits
    # usage must not clobber a good prior reading with 0.
    if prompt_tokens:
        ctx.last_prompt_tokens = prompt_tokens
        # FRE-1863: the part of the real prompt that the message estimate cannot see.
        ctx.prompt_overhead_tokens = max(0, prompt_tokens - estimate_messages_tokens(ctx.messages))
    await _report_turn_progress(ctx)

    log.info(
        LLM_STEP_COMPLETED,
        trace_id=ctx.trace_id,
        span_id=span_id,
        model_role=model_role.value,
        tokens=total_tokens,
        # FRE-1990: what the estimate cannot see (system prompt, tool definitions, estimator
        # error). The history limit is set against it.
        input_tokens=prompt_tokens,
        prompt_overhead_tokens=ctx.prompt_overhead_tokens,
    )
    # Record step
    step: OrchestratorStep = {
        "type": "llm_call",
        "description": f"LLM call with {model_role.value} model",
        "metadata": {
            "model_role": model_role.value,
            "span_id": span_id,
            "duration_ms": duration_ms,
            "tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    ctx.steps.append(step)

    # FRE-1562: a local generation that stopped on its bound is a runaway or a cut-off tool
    # argument, not an answer. End the turn here, before the reply or its tool calls are
    # recorded or run.
    if generation_bound is not None and response.get("finish_reason") == "length":
        if response_tool_calls:
            _log_tool_calls_cut_at_bound(
                ctx,
                response_tool_calls,
                reasoning_length=len(response.get("reasoning_trace") or ""),
                span_id=span_id,
            )
            # FRE-1676: the first cut inside a tool call returns to the model once, with the
            # cut call dropped from history. A second one ends the turn below.
            if ctx.length_stop_retries == 0:
                ctx.length_stop_retries += 1
                _deliver_note(ctx, _CUT_TOOL_CALL_NOTE)
                log.info(
                    STEP_PLANNING_COMPLETED,
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    span_id=span_id,
                    parent_span_id=trace_ctx.parent_span_id,
                    model_role=model_role.value,
                    channel=ctx.channel.value,
                    status="length_bound_retry",
                    next_state="llm_call",
                )
                return TaskState.LLM_CALL
        _stop_turn_for_length_bound(
            ctx, bound=generation_bound, tokens_generated=completion_tokens, span_id=span_id
        )
        log.info(
            STEP_PLANNING_COMPLETED,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            parent_span_id=trace_ctx.parent_span_id,
            model_role=model_role.value,
            channel=ctx.channel.value,
            status="length_bound",
            next_state="synthesis",
        )
        return TaskState.SYNTHESIS

    # FRE-1697: a cloud call that stopped on its output cap with no answer text is not an answer.
    # A reply that holds answer text keeps its old path.
    answer_cut_calls = False
    if output_cap is not None and response.get("finish_reason") == "length":
        cut_cause = _output_cap_cause(
            raw_tool_calls, response_content, cite_only_retry=cite_only_retry
        )
        if cut_cause is not None:
            _log_output_cap_reached(
                ctx,
                cause=cut_cause,
                cap=output_cap,
                response=response,
                raw_tool_calls=raw_tool_calls,
                span_id=span_id,
            )
            # Like FRE-1676: the first cut inside a tool call returns to the model once. A cite-only
            # retry owns no tool result, and a second cut fails the turn.
            if (
                cut_cause == "tool_call_cut"
                and not cite_only_retry
                and ctx.length_stop_retries == 0
            ):
                ctx.length_stop_retries += 1
                answer_cut_calls = True
            else:
                return _fail_turn_on_output_cap(
                    ctx,
                    cause=cut_cause,
                    cap=output_cap,
                    tokens_generated=completion_tokens,
                    model_role=model_role,
                    trace_ctx=trace_ctx,
                    span_id=span_id,
                )

    # FRE-1801: a reply with no structured tool call whose whole content is <tool_call> markup is a
    # failed call, not an answer. On the local path the adapter's text parser has already read a
    # JSON or Qwen-form block into a call. The cloud path reads only structured calls, so a
    # readable text call there also lands here, and the model gets one more chance. Decided on the
    # raw calls, before the cite-only filter, and before the reply enters history.
    if not raw_tool_calls and is_only_tool_call_markup(response_content):
        return _handle_broken_tool_call_reply(
            ctx,
            content_length=len(response_content),
            provider=provider,
            cite_only_retry=cite_only_retry,
            forced_answer=forced_answer,
            model_role=model_role,
            trace_ctx=trace_ctx,
            span_id=span_id,
        )

    # Some reasoning models may emit router-style JSON with a `response` field.
    # Unwrap it to avoid returning JSON to the user.
    response_content = _unwrap_embedded_response_json(response_content)

    # Add assistant message to history (with tool calls if present).
    # Tool_call ids are rewritten with a turn prefix so ids do not collide
    # across rounds — see _build_assistant_tool_calls for why this matters.
    assistant_message: dict[str, Any] = {"role": "assistant", "content": response_content}
    # Preserve thinking trace for templates that support `preserve_thinking`
    # (Qwen3.6 unsloth template reads `message.reasoning_content` first,
    # falls back to <think> tags in content). Cloud paths and sub-agents
    # with disable_thinking emit reasoning_trace=None, so this is a no-op
    # for them. Until the slm_server flag flips, the template ignores it.
    reasoning_trace = response.get("reasoning_trace")
    if reasoning_trace:
        assistant_message["reasoning_content"] = reasoning_trace
    if response_tool_calls:
        assistant_message["tool_calls"] = _build_assistant_tool_calls(
            response_tool_calls,
            turn_id=ctx.tool_iteration_count,
        )
    ctx.messages.append(assistant_message)

    if answer_cut_calls:
        return _answer_cut_tool_calls(
            ctx, assistant_message, model_role=model_role, trace_ctx=trace_ctx, span_id=span_id
        )

    # FRE-1953: the text before a tool call stays as a note. Only a reply that goes on to run its
    # calls gets here: a cut, a discarded and a broken reply have returned above. The wrapper
    # sends the note and takes the streamed text back.
    if response_tool_calls:
        ctx.pending_note = _keep_note(ctx, response_content)

    # ADR-0074 §I3: emit STEP_PLANNING_COMPLETED on every success exit so
    # the planning event pairs cleanly. Status indicates branch taken.
    log.info(
        STEP_PLANNING_COMPLETED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
        status="success",
        next_state="tool_execution" if response_tool_calls else "synthesis",
    )

    # If tool calls present, transition to tool execution
    if response_tool_calls:
        return TaskState.TOOL_EXECUTION
    else:
        # No tools, set final reply and synthesize. FRE-734 Defect 2: when a
        # thinking model (Qwen3.6) emits the answer in the reasoning channel with
        # empty content — as on vision turns (ADR-0101) — surface the reasoning
        # trace rather than collapsing to a generic "Task completed".
        ctx.final_reply = _select_no_tool_final_reply(ctx, response_content, reasoning_trace)
        return TaskState.SYNTHESIS


#: A compaction aims for this fraction of the trigger, so that one or two more rounds do not
#: fire it again. Each compaction is a paid summary call and a full re-prefill of the local
#: model (FRE-1863).
_COMPACTION_TARGET_RATIO = 0.75

#: The tool-less answer after a compaction that cannot make room. It names the real cause. The
#: "tool call limit" message would be false here: the turn may be far below its round ceiling.
_CONTEXT_FULL_PROMPT = (
    "The working context of this turn is full, so no more tool calls are possible. "
    "Do NOT call any more tools. "
    "Using only what is already in this conversation, answer the user's original request as "
    "far as you can. If some of the work is not finished, say what is done and what is left. "
    "Say that the turn stopped because the working context filled up. "
    "Do not say that a tool call limit was reached."
)


async def _compact_within_turn_if_needed(ctx: "ExecutionContext") -> None:
    """Compact the turn's history when the next call can pass the trigger (FRE-1863).

    The trigger is ``within_session_hard_threshold_ratio`` x the window of the deployment that
    answers. On a local model it is also less that model's output cap, so the prompt plus the
    next reply stays within ``ratio x window``. The size is the estimate of ``ctx.messages``
    (it counts ``reasoning_content``) plus ``ctx.prompt_overhead_tokens``, which the previous
    call measured for the system prompt and the tool definitions.

    No card is raised. The compaction keeps the request, the harness exchanges (recalled
    memory, worker reports, skills) and the newest whole tool exchanges, and summarises the
    rest (:func:`compact_turn_in_place`). It aims for ``_COMPACTION_TARGET_RATIO`` of the
    trigger. The head-middle-tail compaction runs only when no tool round follows the
    request: it would drop the newest result of a turn that has one.

    Success is a prompt below the trigger. A prompt between the target and the trigger
    continues the turn with its tools (``within_turn_compaction_above_target``); a later round
    may compact again. When the prompt is still at or over the trigger afterwards, the turn
    answers from what it has (``force_synthesis_from_context``, a prompt that says the working
    context is full), with no card: another tool round would only grow the prompt. It does not
    compact again on the answering call (``compaction_gave_up``). The one exception is a
    compaction that ran without a summary because the compressor was down. If the prompt is
    still under the model's hard window (the window less a full reply), the turn goes on with
    its tools, and the gate waits until the prompt reaches that window before it tries again
    (``compaction_degraded``).

    Not run on the one forced retry of a broken last answer (FRE-1801): the limit already
    forced that answer, and compacting again would drop the context it needs.

    Args:
        ctx: Execution context. ``messages`` is replaced when the compaction runs.
    """
    from personal_agent.orchestrator.within_session_compression import (
        compact_turn_in_place,
        compress_in_place,
        hard_compression_trigger,
        needs_hard_compression,
        turn_has_tool_round,
    )

    # FRE-972: measure against the window of the deployment that answers (the resolver the
    # turn-status meter shares), not the static local-Qwen budget. An image turn answers from
    # the vision model, not the primary: its window and its locality apply.
    _active = _resolve_answering_deployment(ctx)
    _window = _active.context_length if _active is not None else _resolve_context_max()
    _max_out = (_active.max_tokens or 0) if _active is not None else 0
    # The output cap is reserved on a local deployment only: its cap is a runaway bound sized
    # from the largest real call (config/models.yaml, FRE-1834), so a reply of that size is
    # plausible. A paid deployment's cap is a provider ceiling (128,000 on a 200,000 window), and
    # reserving it would compact at about 40% of the window, where FRE-972 found a spurious gate.
    _reserve = _max_out if _active is not None and _active.is_local else 0
    if (
        not ctx.session_id
        or ctx.force_synthesis_retry
        or ctx.compaction_gave_up
        or not needs_hard_compression(
            ctx.messages,
            _window,
            reserve_tokens=_reserve,
            overhead_tokens=ctx.prompt_overhead_tokens,
        )
    ):
        return

    _trigger = hard_compression_trigger(_window, _reserve)
    _target = int(_trigger * _COMPACTION_TARGET_RATIO)
    # FRE-1990: results that an earlier turn left in the history go first, as stubs. They are
    # stored data that the owner can fetch again, and a compaction takes tens of seconds (FRE-2029: the
    # compressor is local Glimmer, 41 to 51 s for 13,000 input tokens). The compaction runs only when
    # the stubs are not enough.
    if _evict_replayed_results(ctx, _target, _trigger):
        return
    # The compressor reads the history of today, not the stored rows or the replayed pairs. When
    # that cut is enough, no compressor call is needed (a call takes tens of seconds).
    if _withhold_history(ctx, "compressor") and (
        ctx.prompt_overhead_tokens + estimate_messages_tokens(ctx.messages) < _trigger
    ):
        return
    # The most a prompt can hold while a full-size reply still fits the window.
    _hard_limit = max(
        int(_window * settings.within_session_hard_threshold_ratio), _window - _max_out
    )
    _before = ctx.prompt_overhead_tokens + estimate_messages_tokens(ctx.messages)
    if ctx.compaction_degraded and _before < _hard_limit:
        return
    log.info(
        "within_session_compression_hard_trigger",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        messages=len(ctx.messages),
        max_tokens=_window,
        estimated_prompt_tokens=_before,
        trigger_tokens=_trigger,
        target_tokens=_target,
        output_reserve_tokens=_reserve,
        asked_user=False,
    )
    try:
        from personal_agent.events.bus import get_event_bus

        _bus = get_event_bus()
    except Exception:  # event-bus init failure must not block the loop
        _bus = None
    _keep_ids = set(ctx.skill_call_ids)
    if ctx.memory_result_call_id:
        _keep_ids.add(ctx.memory_result_call_id)
    if ctx.synthesis_appended:  # a HYBRID turn: the worker reports are its evidence
        _keep_ids.add(harness_call_id("wrk", ctx.trace_id))
    # FRE-1990: the pieces of earlier results are stored text. The compressor never reads it.
    _keep_ids.add(harness_call_id("fnd", ctx.trace_id))
    # FRE-2016: the note of a correction is the words of the user. The compressor keeps it verbatim.
    _keep_ids.add(harness_call_id("cor", ctx.trace_id))
    _keep = frozenset(_keep_ids)
    _summarised: bool | None = None  # None: nothing was there to summarise
    try:
        _turn = await compact_turn_in_place(
            ctx.messages,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            bus=_bus,
            tail_tokens=int(settings.within_session_min_tail_ratio * _window),
            keep_call_ids=_keep,
            request_index=ctx.turn_request_index,
            target_tokens=_target,
            overhead_tokens=ctx.prompt_overhead_tokens,
            keep_user_texts=frozenset(ctx.midturn_texts),
        )
        if _turn is not None:
            ctx.messages = _turn.messages
            ctx.turn_request_index = _turn.request_index
            # FRE-1990: the compaction rewrote the messages of the turn (a summary in the first
            # kept message, descriptors in place of results). They are not what was sent.
            ctx.turn_rewritten = True
            if _turn.record.middle_tokens_in > 0:
                _summarised = _turn.summarised
        elif not turn_has_tool_round(ctx.messages, ctx.turn_request_index):
            # The list ends on the request: only the history before it can be compacted.
            _request_msg = (
                ctx.messages[ctx.turn_request_index]
                if ctx.turn_request_index is not None
                and 0 <= ctx.turn_request_index < len(ctx.messages)
                else None
            )
            ctx.messages, _record = await compress_in_place(
                ctx.messages,
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                trigger="hard",
                bus=_bus,
                keep_call_ids=_keep,
            )
            # Find the request again by identity: "the last user message" can be a harness
            # note that follows it. When the compaction summarised the request away, no mark
            # is left, and the last user message is the fallback.
            ctx.turn_request_index = next(
                (i for i, m in enumerate(ctx.messages) if m is _request_msg), None
            )
            if _record.middle_tokens_in > 0:
                _summarised = _record.summariser_called
    except Exception as exc:
        # Compaction must never crash the orchestrator: the check below ends the turn when
        # the prompt stays over the target, and Stage 7 at the next request boundary
        # remains the safety net.
        log.warning(
            "within_session_compression_hard_failed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )

    _after = ctx.prompt_overhead_tokens + estimate_messages_tokens(ctx.messages)
    if _after < _trigger:
        # Success is "below the trigger". The target is only the aim of the tail shrink. A
        # compaction that lands between the two continues the turn: a long turn that goes on is
        # what the owner chose, and a repeat compaction (one compressor call and a re-prefill)
        # is the price of it.
        ctx.compaction_degraded = False
        if _after > _target:
            log.info(
                "within_turn_compaction_above_target",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                estimated_prompt_tokens=_after,
                target_tokens=_target,
                trigger_tokens=_trigger,
                action="continue_with_tools",
                asked_user=False,
            )
        return
    if _summarised is False and _after < _hard_limit:
        # The compressor gave nothing, so only the large results shrank. The model's window
        # still holds the prompt and a full reply: go on with the tools, as the turn did
        # before this compaction existed.
        log.warning(
            "within_turn_compaction_degraded",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            estimated_prompt_tokens=_after,
            target_tokens=_target,
            hard_limit_tokens=_hard_limit,
            action="continue_with_tools",
            asked_user=False,
        )
        ctx.compaction_degraded = True
        return
    log.warning(
        "within_turn_compaction_insufficient",
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        estimated_prompt_tokens=_after,
        trigger_tokens=_trigger,
        target_tokens=_target,
        action="force_synthesis",
        asked_user=False,
    )
    ctx.compaction_gave_up = True
    ctx.force_synthesis_from_context = True


def _answered_by_a_non_local_deployment(ctx: ExecutionContext) -> bool:
    """Tell whether the deployment of this generation is not on the local model server (FRE-2048).

    ``ctx.answering_model_key`` is set on every pass, right after the client is built. While the
    hosted fallback answers, it names the hosted entry. An unset or unknown key returns
    ``False``: the hint keeps its old behaviour when the deployment is not known.

    Args:
        ctx: The execution context.

    Returns:
        ``True`` when the key names a catalog deployment whose placement is not local.
    """
    key = ctx.answering_model_key
    if not isinstance(key, str):
        return False
    try:
        from personal_agent.config.model_loader import load_model_config  # noqa: PLC0415

        config = load_model_config()
        return key in config.models and config.placement_of(key) is not Placement.LOCAL
    except Exception:  # noqa: BLE001
        return False


def _with_slm_health_hint(
    exc: BaseException, classified: "ClassifiedError", ctx: ExecutionContext
) -> "ClassifiedError":
    """Add the last known local-server health reason to a transient local failure (FRE-399).

    FRE-399 Layer 3: converts "an error occurred" into "GPU pinned (98%)" or "model not loaded"
    when the cached SLM snapshot is degraded or down. Best-effort: any exception is swallowed.

    The hint is for a failure of the local model server. A rate limit, a denied budget and a
    refusal of a cloud key or credit (``provider_account``, FRE-2047) do not come from that
    server, so the reason of the Mac server would mislead the owner. For the same reason, no hint
    goes onto an error of a deployment that is not local: while the hosted fallback answers
    (FRE-2048), its error is not the error of the Mac.

    Args:
        exc: The exception that the call raised.
        classified: The classified error.
        ctx: The execution context, for the log identity.

    Returns:
        The classified error, with the health reason appended when it applies.
    """
    try:
        from personal_agent.config import settings as _s
        from personal_agent.llm_client.types import LLMClientError, LLMRateLimit
        from personal_agent.observability.slm_health import get_cached_snapshot

        if (
            isinstance(exc, LLMClientError)
            and not isinstance(exc, LLMRateLimit)
            and classified.category not in ("budget_denied", "provider_account")
            and not _answered_by_a_non_local_deployment(ctx)
        ):
            _snap = get_cached_snapshot(ttl=_s.slm_health_cache_ttl_seconds)
            if _snap is not None and _snap.status != "up":
                _reason = _snap.degrade_reason()
                if _reason:
                    log.info(
                        "slm_health_reason_injected",
                        slm_status=_snap.status,
                        degrade_reason=_reason,
                        trace_id=ctx.trace_id,
                        session_id=ctx.session_id,
                        component="executor",
                    )
                    return classified.__class__(
                        category=classified.category,
                        reason=f"{classified.reason} [{_reason}]",
                        next_step=classified.next_step,
                        actions=classified.actions,
                        partial=classified.partial,
                    )
    except Exception:  # noqa: BLE001
        pass  # health hint is best-effort — never impair the error path
    return classified


async def step_llm_call(
    ctx: ExecutionContext, session_manager: SessionManager, trace_ctx: TraceContext
) -> TaskState:
    """Execute LLM call with the primary model.

    All requests use the PRIMARY model (ADR-0033 two-tier taxonomy).
    Intent classification is handled by the Pre-LLM Gateway; this step
    executes the call and proceeds to TOOL_EXECUTION or SYNTHESIS.

    Args:
        ctx: Execution context.
        session_manager: Session manager.
        trace_ctx: Trace context.

    Returns:
        Next state (TOOL_EXECUTION, SYNTHESIS, or FAILED).
    """
    # ADR-0061 — within-session hard trigger.  Fires synchronously when the next call can
    # pass the trigger: 0.85 x the window, less the output cap of that call (FRE-1863).
    # Layers above Stage 7 (which runs at request entry); this catches in-flight growth
    # caused by tool results and reasoning. No card: the owner removed the question for
    # within-turn compaction on 2026-12-16 (its default, "Stop here", ended an unattended
    # long turn at the point where compaction was the way to finish it).
    _mark_turn_request(ctx)
    # FRE-1997: the safe point holds for this pass only. A retry or a forced answer starts clean.
    _safe_point = ctx.midturn_safe_point
    ctx.midturn_safe_point = False
    await _compact_within_turn_if_needed(ctx)

    # Determine which model to call
    if ctx.gateway_output is not None and ctx.selected_model_role is None:
        # Gateway-driven path: always use PRIMARY role (ADR-0033)
        model_role = ModelRole.PRIMARY
        ctx.selected_model_role = model_role
        log.info(
            "step_llm_call_gateway_model",
            trace_id=ctx.trace_id,
            model_role=model_role.value,
            task_type=ctx.gateway_output.intent.task_type.value,
        )
    elif ctx.selected_model_role is None:
        # First LLM call: always PRIMARY (ADR-0033)
        model_role = _determine_initial_model_role(ctx)
    else:
        # Continuation — use previously selected role
        model_role = ctx.selected_model_role

    # ADR-0138 D1/D2/D6 (FRE-1283), FRE-1549, ADR-0156 D2 (FRE-1577): the static system prompt
    # (grounding contract, reasoning discipline, deployment context, operator stanza and skill
    # catalog) has one builder, shared with the prefix warm-up (FRE-1815).
    from personal_agent.orchestrator.prompt_prefix import assemble_base_system_prompt

    # FRE-1892: the prompt names only the tools that the turn passes, so the tool list is
    # decided first.
    _prompt_tools = _prompt_tool_names(ctx)
    _base_prompt = assemble_base_system_prompt(
        ctx.operator_stanza, _prompt_tools, _catalog_tool_names(ctx)
    )
    system_prompt: str | None = _base_prompt.text

    # Prompt-identity component presence flags (ADR-0078 D1, FRE-405). Set as the
    # corresponding fragments are spliced in; consumed at the respond() call to
    # build the orchestrator.primary PromptIdentity.
    _skill_catalog = _base_prompt.skill_catalog
    _skill_index_present = bool(_skill_catalog)
    tool_awareness = ""

    # FRE-1004: the turn evidence record names the skill bodies inlined into the prompt. Since
    # ADR-0156 D2 (FRE-1577) none is inlined: a body reaches the model only as a read_skill
    # result, which the route trace records from ctx.loaded_skills.
    _skill_body_names: tuple[str, ...] = ()

    log.info(
        "skill_index_assembled",
        index_chars=len(_skill_catalog),
        trace_id=ctx.trace_id,
    )

    # Create span for LLM call
    span_ctx, span_id = trace_ctx.new_span()

    step_start_time = time.time()
    log.info(
        STEP_PLANNING_STARTED,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        span_id=span_id,
        parent_span_id=trace_ctx.parent_span_id,
        model_role=model_role.value,
        channel=ctx.channel.value,
    )

    try:
        # Create LLM client — LiteLLMClient for every placement (ADR-0141 D1)
        # ADR-0101 §5/§8a + ADR-0102 §3: an image or document attachment always
        # routes to the pinned `vision` role (ADR-0121 T5) instead of the
        # calling role's own selection — resolved here, inside the try block,
        # so a fail-closed AttachmentUnsupportedError is caught by the except
        # below rather than propagating uncaught above the state machine.
        # Both sides must resolve to a DEPLOYMENT key or the equality below
        # breaks: role_key was a role name while the attachment path returns a
        # catalog key, so every plain turn would take the escalation branch —
        # picking a client via get_llm_client_for_key and logging escalated=True
        # for a turn that escalated nothing.
        from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415
        from personal_agent.llm_client.factory import get_llm_client
        from personal_agent.orchestrator.attachment_resolution import RASTER_CONTENT_TYPES

        role_key, _ = resolve_role_target(
            model_role.value,
            model_key=get_current_selection(model_role.value),
        )
        effective_model_key = _effective_attachment_routing_key(ctx, model_role.value)
        _withhold_history(ctx, "answering_model", effective_model_key)
        _withhold_pieces(ctx, effective_model_key)

        # ADR-0074 §8c / FRE-693: log the routing decision only when this turn
        # carries a raster image (always evaluated by _resolve_vision_routing_key,
        # a real decision point even if it's a no-op) or a document actually
        # forced a routing decision (ctx.document_effective_model_key set — a
        # Tier-1-only PDF never reaches this, so it must not be logged as a
        # routing decision that never happened; code-review finding).
        if (
            any(a.content_type in RASTER_CONTENT_TYPES for a in ctx.attachments)
            or ctx.document_effective_model_key is not None
        ):
            log.info(
                "vision_routing_decision",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                task_id=None,
                model_role=model_role.value,
                role_key=role_key,
                effective_model_key=effective_model_key,
                escalated=effective_model_key != role_key,
            )

        # ADR-0157 D5: the primary requests its Seshat effort level's mode on both paths
        # (the level's mode where the answering deployment declares it, else default_mode).
        # Only the primary: a level never changes another role's mode.
        from personal_agent.config.seshat_effort import primary_mode_for  # noqa: PLC0415

        is_primary = model_role is ModelRole.PRIMARY
        if effective_model_key == role_key:
            llm_client = get_llm_client(
                role_name=model_role.value,
                mode=primary_mode_for(role_key) if is_primary else None,
            )
            respond_role = model_role
        else:
            from personal_agent.cost_gate import budget_role_for
            from personal_agent.llm_client.factory import get_llm_client_for_key
            from personal_agent.llm_client.litellm_client import LiteLLMClient

            llm_client = get_llm_client_for_key(
                effective_model_key,
                budget_role=budget_role_for(ModelRole.VISION.value),
                mode=primary_mode_for(effective_model_key) if is_primary else None,
            )
            # FRE-1037: relabel the call's telemetry role to VISION only when
            # it's provably safe — LiteLLMClient's model is fixed at
            # construction, so `role` is label-only there. A client that
            # re-resolves its deployment from role.value internally would risk
            # a second, divergent resolution if `vision` is ever rebound to a
            # local deployment (ADR-0141 D1 unified all placements onto
            # LiteLLMClient, but the guard stays — defensive against any
            # future client shape, not this specific historical split).
            respond_role = ModelRole.VISION if isinstance(llm_client, LiteLLMClient) else model_role

        # ADR-0138 D5 (FRE-1284): stamp the deployment key that actually serves this
        # generation, so the compliance metric attributes the turn to the model that made
        # the claims rather than to the role that nominally owns them. Assigned on every
        # pass, so a tool loop's last generation — the one whose reply is verified — is
        # the one recorded.
        ctx.answering_model_key = effective_model_key
        if is_primary:
            # ADR-0157 D8: the mode the answering client requests, after the level's request.
            ctx.primary_mode = _client_mode_name(llm_client)

        # ADR-0138 D5 (FRE-1285): choose light or heavy from the model's MEASURED
        # compliance, before this turn generates anything. Once per turn — the call
        # no-ops on every later pass — because the level describes how the turn was
        # generated, not how its most recent pass would have been.
        await _select_enforcement(ctx)

        # Get tools for this model role and mode
        # ReAct loop: always offer tools so the model can chain calls until it
        # decides to synthesize on its own.  Bounded by orchestrator_max_tool_iterations
        # in step_tool_execution, which forces TaskState.SYNTHESIS when the limit is hit.
        is_synthesizing = False

        # ── Strategy-aware tool setup (ADR-0032) ──────────────────────
        from personal_agent.llm_client.models import ToolCallingStrategy

        model_config = llm_client.model_configs.get(effective_model_key)
        tool_strategy = (
            model_config.effective_tool_strategy if model_config else ToolCallingStrategy.NATIVE
        )

        tools: list[dict[str, Any]] | None = None
        _prompt_injected_tool_text: str | None = None  # filled for PROMPT_INJECTED only

        # ADR-0151 D3 (FRE-1509): the grounding retry cites, it does not retrieve. The
        # request below takes the forced-synthesis tool path: the tool list stays (the
        # prompt cache, ADR-0149 D6) and tool_choice is pinned to "none". Any leftover
        # limit-forcing is cleared so its "tool call limit" prompt is not added too.
        cite_only_retry = ctx.grounding_retry_pending
        if cite_only_retry:
            ctx.grounding_retry_pending = False
            ctx.force_synthesis_from_limit = False
            ctx.force_synthesis_from_context = False
            log.info(
                "grounding_cite_only_retry",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                attempt=ctx.grounding_attempts,
            )

        # Forced synthesis: iteration limit fired — disable tools and inject a synthesis prompt
        # so the LLM produces a real answer from gathered results instead of a useless fallback.
        # FRE-1801: a forced last answer that came back as a broken tool call is forced again
        # (force_synthesis_retry). It takes the same tool withdrawal, and the limit message that
        # is already in history is not added a second time.
        forced_retry = ctx.force_synthesis_retry
        ctx.force_synthesis_retry = False
        limit_forced = ctx.force_synthesis_from_limit
        context_forced = ctx.force_synthesis_from_context
        if limit_forced or context_forced or forced_retry:
            ctx.force_synthesis_from_limit = False
            ctx.force_synthesis_from_context = False
            is_synthesizing = True
            if context_forced and not forced_retry:
                # The compaction could not make room (FRE-1863). Say so: the model must not
                # tell the owner that it ran out of tool calls.
                ctx.messages.append({"role": "user", "content": _CONTEXT_FULL_PROMPT})
                log.info(
                    "force_synthesis_injected",
                    trace_id=ctx.trace_id,
                    iteration=ctx.tool_iteration_count,
                    reason="working_context_full",
                )
            if limit_forced and not context_forced and not forced_retry:
                # FRE-1865: the gate answered the pending calls, so a tool result ends the
                # list and the prompt rides on it.
                _deliver_note(
                    ctx,
                    "You have reached the tool call limit. "
                    "Do NOT call any more tools. "
                    "Using only the tool results already in this conversation, "
                    "synthesize a complete, helpful answer to the user's original request.",
                )
                log.info(
                    "force_synthesis_injected",
                    trace_id=ctx.trace_id,
                    iteration=ctx.tool_iteration_count,
                )

        # Budget warning: when 2 calls from the turn's ceiling, ask the LLM to wrap up
        elif (
            not is_synthesizing
            and not cite_only_retry
            and ctx.tool_iteration_count >= _resolve_max_iterations(ctx) - 2
        ):
            _effective_max = _resolve_max_iterations(ctx)
            _budget_remaining = _effective_max - ctx.tool_iteration_count
            budget_message = _tool_budget_message(_budget_remaining)
            _deliver_note(ctx, budget_message)
            log.info(
                "tool_budget_warning_injected",
                trace_id=ctx.trace_id,
                remaining=_budget_remaining,
            )

        # FRE-1997 (stage 2): the safe point. The tool results of the last round are in, the notes
        # are delivered, and the request is not built yet. A forced answer and a cite-only retry
        # take nothing.
        _may_take = _safe_point and not (is_synthesizing or cite_only_retry)
        # FRE-1997 (repair): on the first call after the helpers, the block of the turn is not inlined
        # yet. The inline step targets the newest user message, so a message taken now would become
        # its target. That call takes after the inline step, below. Every other call is unchanged.
        _take_after_inline = _may_take and not ctx.turn_context_inlined
        if _may_take and not _take_after_inline:
            await _take_midturn_messages(ctx, llm_client)

        if not is_synthesizing and tool_strategy != ToolCallingStrategy.DISABLED:
            # Load tool definitions from registry
            global _tool_registry
            if _tool_registry is None:
                _tool_registry = get_default_registry()

            # Per ADR-0063 §D1 (FRE-260), governance is mode-only — the
            # TaskType→tool-filter wire is severed. Every turn sees every tool
            # the active mode allows, plus the skill-provided tools that this
            # session revealed (ADR-0156 A5.8).
            tool_defs = _primary_tool_definitions(ctx)

            if tool_strategy == ToolCallingStrategy.NATIVE:
                # Pass tools in the API request — model uses native function calling
                tools = tool_defs if tool_defs else None
            elif tool_strategy == ToolCallingStrategy.PROMPT_INJECTED:
                # Render tools as text for the system prompt instead of the API parameter.
                # The model's chat template doesn't support the tools array.
                from personal_agent.llm_client.tool_prompt_renderer import render_tools_for_prompt

                _prompt_injected_tool_text = render_tools_for_prompt(tool_defs)
                tools = None  # do NOT send tools array in the API request

            log.debug(
                "tools_passed_to_llm",
                trace_id=ctx.trace_id,
                model_role=model_role.value,
                tool_strategy=tool_strategy.value,
                tool_count=len(tool_defs) if tool_defs else 0,
                tool_names=[t.get("function", {}).get("name") for t in (tool_defs or [])],
                mode=ctx.mode.value,
                prompt_injected=(_prompt_injected_tool_text is not None),
            )
        else:
            log.debug(
                "tools_not_passed",
                trace_id=ctx.trace_id,
                model_role=model_role.value,
                tool_strategy=tool_strategy.value,
                reason="synthesizing" if is_synthesizing else "disabled",
            )

        # ADR-0149 AC-6: cache retention on forced synthesis. When the backend
        # supports cache, keep tools= with tool_choice="none" for prefix reuse.
        tool_choice: str | dict[str, Any] | None = None
        if is_synthesizing:
            dialect = llm_client.dialect_for_role(model_role)
            _synthesis_tool_defs = (
                _primary_tool_definitions(ctx) if synthesis_retains_tools(dialect) else None
            )
            tools, tool_choice = _forced_synthesis_tool_overrides(
                llm_client=llm_client,
                model_role=model_role,
                messages=ctx.messages,
                tool_defs=_synthesis_tool_defs,
            )
            if tools:
                log.info(
                    "force_synthesis_tools_retained",
                    trace_id=ctx.trace_id,
                    tool_count=len(tools),
                )

        # ADR-0151 D3 (FRE-1509): the cite-only retry keeps this turn's tool list, and the
        # prompt-injected tool text, unchanged, so the prompt cache holds (ADR-0149 D6).
        # It pins tool_choice="none" where a tool list reaches the request. A strategy
        # that cannot carry the pin is covered after the response: tool calls on a
        # cite-only retry are dropped, never executed.
        if cite_only_retry and tools:
            tool_choice = "none"

        # ADR-0081 D1: Volatility-gradient layout — build memory_section locally
        # without injecting it yet; it will be appended last as the VOLATILE tail.
        # This ensures the KV-cache boundary sits between the stable prefix and
        # the per-turn dynamic content, fixing the cross-turn reuse ≈ 0 issue.
        memory_section: str | None = None
        # FRE-1004: the identities this render actually emitted, so a dropped candidate
        # stays distinguishable from a used one in the evidence record (ADR-0125 D3
        # item 5). FRE-1010: one renderer for every kind — the previous pair of branches
        # was selected by the FIRST item's type, so a mixed set was rendered wholesale
        # by whichever renderer its top item picked, and entities fell through the
        # conversation renderer as empty bullets.
        _rendered_memory_ids: tuple[str, ...] = ()
        if ctx.memory_context:
            _section_text, _rendered_memory_ids, _render_report = _render_memory_section_with_ids(
                ctx.memory_context, ctx.source_registry
            )
            memory_section = _section_text or None
            if memory_section is None:
                _rendered_memory_ids = ()
            # ADR-0148 D1 (FRE-1478): the renderer's own report replaces the mirror
            # `classify_recall_admission` inferred at context assembly (before the
            # renderer existed to speak for itself) with the fact of what actually
            # rendered.
            ctx.memory_status = replace(ctx.memory_status, render=_render_report)

        # ADR-0148 D2/D5 (FRE-1478): the memory section is always present — silence
        # stops being a state. In the three non-populated states it carries one line
        # naming the state, a hint for the model rather than enforcement (D5). Placed
        # after the render call above so a POPULATED turn whose context was only
        # standing behavioural stances (no recall content) still gets the line: the
        # status is scoped to the recall layer (D2), not to whether a section rendered.
        # FRE-1895: a probe turn renders its own line (memory not read by design), never
        # "could not be reached". The section rides the memory_recall tool result after the
        # current user turn (below), the volatile tail, so the line never touches the cached
        # prompt start (FRE-1815).
        # FRE-1900: a turn that read no memory has no recall to hand over, so the model must not
        # see a tool call that it did not make. Its line, written by the harness, goes into the
        # volatile fence of the user turn instead. This holds only while the section carries
        # nothing but the line: recalled items and the operator profile are graph content,
        # which stays a tool result (ADR-0140 T2).
        _state_line = memory_state_line(ctx.memory_status)
        _memory_line_in_fence: str | None = None
        if (
            _state_line is not None
            and (ctx.probe_turn or is_probe_turn())
            and not memory_section
            and not ctx.operator_profile
        ):
            _memory_line_in_fence = _state_line
        elif _state_line is not None:
            memory_section = f"{memory_section}\n\n{_state_line}" if memory_section else _state_line

        # FRE-1566 (ADR-0140 T2): the user's :Person profile facts are knowledge-graph
        # content, so they ride the memory_recall tool result with the rest of the graph's
        # output, never the system prompt the operator stanza sits in. They head the
        # section: who the user is, then what was recalled.
        if ctx.operator_profile:
            memory_section = (
                f"{ctx.operator_profile}\n\n{memory_section}"
                if memory_section
                else ctx.operator_profile
            )

        # If we are passing tools (native or prompt-injected), include tool-use guidance
        # in the system prompt to reduce malformed tool calls and looping (ADR-0032).
        # The tool section (STATIC rules, then the SEMI-STATIC tool list) sits between the head
        # of the base prompt (Who you are, How you work) and its body (FRE-1929). Memory
        # (VOLATILE) is appended last — see below.
        if tools or _prompt_injected_tool_text:
            from personal_agent.orchestrator.prompt_prefix import prepend_tool_prompts

            system_prompt, tool_awareness = prepend_tool_prompts(
                _base_prompt,
                tool_strategy=tool_strategy,
                prompt_injected_tool_text=_prompt_injected_tool_text,
                tool_names=_prompt_tools,
            )

        # Capture the cacheable prefix AFTER all STATIC/SEMI-STATIC assembly
        # (incl. the stable skill index) and BEFORE the VOLATILE tail — this is
        # what the static_prefix_hash covers (ADR-0081 D1 + D4).
        inner_system_before_memory = system_prompt or ""

        # FRE-1298: current date/time, rendered from the timestamp captured once at
        # request ingress (ctx.turn_started_at) so every model call in this turn
        # — this assembly reruns per tool-loop iteration — renders the identical
        # value. VOLATILE tail only; never spliced above this capture point.
        from personal_agent.orchestrator.prompts import render_current_datetime_block

        _current_datetime_block = render_current_datetime_block(
            ctx.turn_started_at,
            ctx.turn_place,
            # The tool is registered only with location_enabled, and a mode or the probe list
            # can still withhold it (FRE-1892): the line names it only when the turn holds it.
            # Both inputs are fixed for the turn, so every model call renders the same line.
            get_location_available=settings.location_enabled and "get_location" in _prompt_tools,
            # FRE-1990: with the kept turns, an earlier block stays in the request as it was sent.
            of_this_turn=settings.conversation_keep_tool_results,
        )

        # ADR-0081 §D2 (FRE-434): frozen append-only layout — the sole layout since
        # the cache_frozen_layout_enabled A/B flag was retired (FRE-941; frozen won
        # decisively, quality flat). Per-turn volatile (selected skill bodies +
        # usage-directives + D3 salient highlights) rides the CURRENT user turn, and
        # recalled memory rides a tool result right after it (FRE-1360, below) —
        # neither touches the system head. message[0] stays exactly
        # inner_system_before_memory, so the wire prefix is byte-stable and prior
        # turns replay as a strict forward extension — the property local KV reuse
        # requires.
        #
        # The block is inlined into ctx.messages in place so the history persisted
        # at end of turn (update_session) equals the wire form sent now. _inline_…
        # is a no-op when the block is empty or the last message is not a user turn
        # (e.g. post-tool synthesis, where the current user query — already inlined
        # on the tool-request call — still carries the volatile earlier in the
        # sequence).
        #
        # FRE-1529: inlined ONCE per turn, on the turn's first primary call. The owner
        # is that call's last user message: the user's own query, or on an expansion
        # turn the worker-synthesis prompt step_init appends before the call. Later
        # rounds never inline, because the cite-only retry and the context-full prompt
        # append a user-role message that would otherwise become the "last user
        # message" and take a full second copy (trace 91b57b5c: four copies, 154,096
        # prompt tokens). The budget warning, the forced-synthesis prompt and the
        # broken-call and cut-call notes ride on a tool result (FRE-1524, FRE-1865).
        # The owner's bytes never change afterwards, so the sequence stays a forward
        # extension.
        # Fence order (ADR-0081 §D4/§D3): D3 salient highlights → the ADR-0122 §5
        # artifact-builder planning note → current date. Skill bodies left the fence in
        # ADR-0156 D2 (FRE-1577): a body arrives only as a read_skill result.
        #
        # FRE-1360 (ADR-0140 T2): recalled memory is not in the fence. Graph content is
        # agent-writable, so it is untrusted input, and untrusted input reaches the model
        # only as a tool result — never as user or system text. Once the fence lands, the
        # memory section is appended as a harness tool exchange (an assistant tool call
        # plus the tool result answering it). It is the last context before the model
        # generates, so it stays the context nearest the query (ADR-0081 §D3/§D4), with
        # the same items in the same order. Appended once, in the same once-per-turn
        # branch as the fence, and never rewritten, so the sequence stays a forward
        # extension. The other fence members stay: the planning note and the date are
        # harness-authored, and the highlights summarize this session.
        _volatile_block = "\n\n".join(
            p
            for p in (
                ctx.salient_highlights,
                ctx.artifact_builder_planning_note or "",
                _current_datetime_block,
                # FRE-2015: the outline of the conversation. Empty when there is none, so a
                # conversation without an outline sends the same request as before.
                ctx.outline_block,
                _memory_line_in_fence or "",
            )
            if p
        )
        if ctx.turn_context_inlined:
            _inline_outcome = InlineOutcome.ALREADY_WRAPPED
        else:
            ctx.messages, _inline_outcome = _inline_volatile_with_outcome(
                ctx.messages, _volatile_block
            )
            ctx.turn_context_inlined = _inline_outcome in (
                InlineOutcome.INLINED,
                InlineOutcome.ALREADY_WRAPPED,
            )
            if ctx.turn_context_inlined and memory_section:
                ctx.memory_result_call_id = harness_call_id("mem", ctx.trace_id)
                ctx.messages = [
                    *ctx.messages,
                    *harness_tool_exchange(
                        call_id=ctx.memory_result_call_id,
                        tool_name=MEMORY_RECALL_TOOL,
                        content=recalled_memory_result(memory_section),
                    ),
                ]
            if (
                ctx.turn_context_inlined
                and ctx.retrieved_pieces
                and _reads_stored_results(effective_model_key)
            ):
                # FRE-1990: pieces of results that the history limit removed. Page text is
                # untrusted, so it rides a tool result (ADR-0140 T2), after the memory exchange
                # and before the first round, and it is part of what the turn sent.
                ctx.messages = [
                    *ctx.messages,
                    *harness_tool_exchange(
                        call_id=harness_call_id("fnd", ctx.trace_id),
                        tool_name=EARLIER_RESULTS_TOOL,
                        content=earlier_results_result(ctx.retrieved_pieces),
                    ),
                ]
            if ctx.turn_context_inlined and ctx.fact_decisions:
                # FRE-2016: what the person decided on a checked statement since the last note in view.
                # The text can come from a web page, so it rides a tool result (ADR-0140 T2), once, after
                # the user message. A turn with nothing new sends the request of before.
                _corrections = note_text(ctx.fact_decisions, ctx.messages)
                if _corrections is not None:
                    ctx.messages = [
                        *ctx.messages,
                        *harness_tool_exchange(
                            call_id=harness_call_id("cor", ctx.trace_id),
                            tool_name=USER_CORRECTIONS_TOOL,
                            content=user_corrections_result(_corrections),
                        ),
                    ]

        if _take_after_inline:
            # FRE-1997 (repair): the block is in the instruction message now, and the memory,
            # earlier-result and correction exchanges follow it. The message goes last, as the
            # newest user message, after a tool result.
            if _inline_outcome is InlineOutcome.INLINED:
                await _take_midturn_messages(ctx, llm_client)
            else:
                log.info(
                    "midturn_take_skipped", trace_id=ctx.trace_id, reason="context_not_inlined"
                )

        # Call the unified client's respond()
        # Pass previous_response_id for stateful /v1/responses API
        max_retries_override: int | None = 1 if tools else None

        # /no_think injection for tool flow (per user preference):
        # - Tool-request call: append suffix to the last user message.
        # - Post-tool synthesis: append a short user nudge ending with the suffix (tool outputs are last).
        #   IMPORTANT: Skip synthesis nudge for Mistral models - they expect direct synthesis after tool results
        #   Note: We always inject the suffix when tools are present. LM Studio ignores extra_body
        #   chat_template_kwargs, so the suffix is the only working thinking control for Qwen3.5.
        request_messages = ctx.messages

        if tools:
            request_messages = _append_no_think_to_last_user_message(request_messages)

        # Validate and fix conversation role alternation for strict models (e.g., Mistral).
        request_messages = _validate_and_fix_conversation_roles(request_messages)

        # Debug: log message roles for conversation validation
        message_roles = [msg.get("role", "unknown") for msg in request_messages]
        log.info(
            "llm_call_messages_debug",
            trace_id=ctx.trace_id,
            span_id=span_id,
            model_role=model_role.value,
            message_count=len(request_messages),
            message_roles=message_roles,
            # FRE-1566: no preview of a harness tool result. The memory result opens with
            # the user's :Person profile (location, pronouns, role, languages), and this
            # event ships to the text-indexed log store on every primary call.
            # FRE-1813: a get_location result opens with exact coordinates. The preview rounds
            # them to two decimals before the cut, so the log index never holds a precise position.
            messages_preview=[
                {
                    "role": msg.get("role"),
                    "content_preview": None
                    if is_harness_tool_result(msg)
                    else round_coordinates(get_text_content(msg.get("content", "")))[:100] or None,
                    "has_tool_calls": bool(msg.get("tool_calls")),
                }
                for msg in request_messages
            ],
        )
        from personal_agent.llm_client.prompt_identity import derive_orchestrator_prompt_identity

        # Build the orchestrator.primary PromptIdentity (ADR-0078 D1/D4, FRE-405).
        # After ADR-0081 D1, inner_system_before_memory IS the full cacheable prefix:
        # head (Who you are, How you work) → tool rules (STATIC) → tool list (SEMI-STATIC) →
        # body → decomposition.
        # The volatile memory tail is appended after this capture point.
        _static_prefix = inner_system_before_memory
        _component_ids: list[str] = []
        # ADR-0138 (FRE-1283): unconditional, unlike every other entry below — recorded
        # anyway so the audit trail names every component actually spliced in, not only
        # the conditional ones.
        _component_ids.append("grounding_contract")
        if tool_awareness:
            _component_ids.append("tool_awareness")
        if settings.environment == Environment.PRODUCTION:
            _component_ids.append("deployment_context")
        if ctx.operator_stanza:
            _component_ids.append("operator_stanza")
        if _skill_index_present:
            _component_ids.append("skill_index")
        if memory_section:
            # FRE-1150: keyed on what was actually spliced, not on ctx.memory_context
            # being non-empty. A turn whose candidates all rendered blank set the flag
            # while contributing no bytes — harmless while this list was log-only, but
            # this diff promotes it to the capture's audit surface, where a component
            # named but not present is the same class of false negative the ticket exists
            # to close. Safe: component_ids feeds neither hash in derive_prompt_identity.
            _component_ids.append("memory_section")
        if ctx.salient_highlights:
            # FRE-1008: contributes bytes to _volatile_block (line ~4679) same as the
            # other VOLATILE markers above; was missing from the audit trail entirely.
            _component_ids.append("salient_highlights")
        if ctx.artifact_builder_planning_note:
            # ADR-0122 §5/T6: distinct VOLATILE marker — turn-scoped, never enters
            # static_prefix_hash.
            _component_ids.append("artifact_builder_planning_note")
        # FRE-1298: unconditional, like grounding_contract — the current-date/time
        # block is always injected, every turn.
        _component_ids.append("current_datetime")
        if tool_awareness:
            _component_ids.append("tool_use_rules")
        # FRE-1008: dynamic_hash must cover what is actually sent — request_messages
        # (which carries the ADR-0081 volatile tail inlined into the current user
        # turn) and tools — not a precomputed candidate string, since the inline step
        # can no-op and diverge from it. Same request_messages/tools values passed to
        # llm_client.respond() below.
        _prompt_identity = derive_orchestrator_prompt_identity(
            static_prefix=_static_prefix,
            request_messages=request_messages,
            tools=tools,
            component_ids=tuple(_component_ids),
        )

        # ── The admission point (ADR-0125 D3 items 5 and 6, FRE-1004) ────────────
        # Recorded once per turn, on the first primary call — the one that serializes
        # context assembly's output after all trimming and compaction. Later calls in
        # the tool/hybrid loop are continuations, not fresh assemblies, so recording
        # them would produce a record describing a different model call than the one
        # the recall admission belongs to.
        if ctx.tool_iteration_count == 0 and ctx.turn_evidence is None:
            _record_turn_evidence(
                ctx,
                system_prompt=system_prompt or "",
                request_messages=request_messages,
                rendered_memory_ids=_rendered_memory_ids,
                inline_outcome=_inline_outcome,
                skill_body_names=_skill_body_names,
                prompt_component_ids=tuple(_component_ids),
            )

        # FRE-973: bound this call to the turn's remaining wall-clock budget so a
        # slow primary generation cannot run past the SLM/tunnel read-timeout with
        # no partial output salvaged (incident: a 1013s turn hard-failed on a
        # Cloudflare 524 on a single 251s call, with an iteration-count-only gate
        # that never tripped). If the budget is already gone, don't even attempt
        # the call — stop and salvage what's gathered so far.
        # ADR-0142 D4a (FRE-1392): also bound this call to the absolute lifetime
        # cap — never extended by a credited pause, unlike _deadline_remaining —
        # so the tighter of the two always wins.
        _deadline_remaining = _turn_deadline_remaining(ctx)
        _lifetime_remaining = _turn_lifetime_remaining(ctx)
        _remaining: float = min(_deadline_remaining, _lifetime_remaining)
        if _remaining <= 0:
            if _lifetime_remaining <= _deadline_remaining:
                log.warning(
                    "turn_lifetime_cap_exhausted",
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    span_id=span_id,
                    budget_seconds=settings.orchestrator_turn_lifetime_seconds,
                )
                _stop_turn_for_lifetime_cap(ctx)
            else:
                log.warning(
                    "turn_wall_clock_budget_exhausted",
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    span_id=span_id,
                    budget_seconds=settings.orchestrator_task_timeout_seconds,
                )
                _stop_turn_for_deadline(ctx)
            # ADR-0074 §I3: pair the STEP_PLANNING_STARTED emitted above this try
            # with a completion, matching the success/error exits below.
            log.info(
                STEP_PLANNING_COMPLETED,
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                span_id=span_id,
                parent_span_id=trace_ctx.parent_span_id,
                model_role=model_role.value,
                channel=ctx.channel.value,
                status="deadline_exceeded",
                next_state="synthesis",
            )
            return TaskState.SYNTHESIS

        # ADR-0123 §2 (FRE-934): bracket the primary inference as a transport
        # phase so the client can name the wait instead of showing silence. The
        # first round (no tool has run yet) is the PLANNING inference; a post-tool
        # round is the "final synthesis" inference. Tight scope — the span closes
        # when respond() returns/raises, before tool processing or the expansion
        # hook — so it never overlaps the EXPANSION parent phase.
        from personal_agent.transport.events import Phase  # noqa: PLC0415

        # FRE-1634: after an expansion the first primary call still has
        # `tool_iteration_count == 0`, but it writes over the helpers' work, not a
        # plan. `sub_agents_dispatched` also covers a fan-out whose workers all
        # raised, which appends no synthesis message.
        _after_expansion = ctx.synthesis_appended or ctx.sub_agents_dispatched > 0
        _inference_phase = (
            Phase.SYNTHESIS if ctx.tool_iteration_count > 0 or _after_expansion else Phase.PLANNING
        )
        # FRE-937 (master PR #758 bounce, ADR-0123 owner comment 2026-07-28): a
        # multi-round tool loop re-enters SYNTHESIS once per pass, and every pass
        # was emitted with no `detail` — the client rendered the same generic
        # label N times with no way to tell them apart. `tool_iteration_count` is
        # already incremented per round by the time this fires (line ~4940 in the
        # prior pass), so it is a cheap, always-available round distinguisher.
        _inference_detail: str | None
        if ctx.tool_iteration_count > 0:
            _inference_detail = f"round {ctx.tool_iteration_count}"
        elif ctx.synthesis_appended:
            _inference_detail = "helpers"
        else:
            _inference_detail = None
        try:
            call_result = await _call_primary_llm(
                ctx,
                llm_client,
                respond_role=respond_role,
                messages=request_messages,
                system_prompt=system_prompt,
                tools=tools,
                tool_choice=tool_choice,
                span_ctx=span_ctx,
                max_retries_override=max_retries_override,
                prompt_identity=_prompt_identity,
                remaining=_remaining,
                phase=_inference_phase,
                detail=_inference_detail,
                span_id=span_id,
                trace_ctx=trace_ctx,
                model_role=model_role,
            )
        except TimeoutError:
            # ADR-0142 D4a (FRE-1392): the same tighter-bound reasoning as the
            # pre-call gate above — the call was bounded by _remaining, so a
            # timeout here means whichever of the two was the binding one fired.
            return _handle_llm_call_deadline_timeout(
                ctx,
                model_role=model_role,
                trace_ctx=trace_ctx,
                span_id=span_id,
                lifetime_remaining=_lifetime_remaining,
                deadline_remaining=_deadline_remaining,
            )

        if isinstance(call_result, TaskState):
            return call_result  # SYNTHESIS via user cancel

        await _confirm_midturn_read(ctx)

        return await _finalize_llm_call_success(
            ctx,
            call_result,
            model_role=model_role,
            trace_ctx=trace_ctx,
            span_id=span_id,
            cite_only_retry=cite_only_retry,
            tool_strategy=tool_strategy,
            step_start_time=step_start_time,
            generation_bound=_local_generation_bound(llm_client),
            output_cap=_cloud_output_cap(llm_client),
            provider=_client_provider(llm_client),
            forced_answer=is_synthesizing,
        )

    except Exception as e:
        # FRE-1527: a context-window rejection is not the end of the turn. Trim the
        # oldest tool results (all but the newest) once and retry the exact same call
        # on the trimmed history — persisted onto ctx.messages so a later round in this
        # same tool loop does not immediately re-overflow. Only one retry: a second
        # rejection (including another context-window one) falls through to the
        # ordinary error handling below, same as any other failure.
        if is_context_window_error(e):
            estimated_prompt_tokens = estimate_messages_tokens(ctx.messages)
            trimmed_messages, dropped_results, dropped_chars = _trim_messages_for_context_retry(
                ctx.messages, keep_call_ids=frozenset(ctx.skill_call_ids)
            )
            if dropped_results:
                ctx.messages = trimmed_messages
                ctx.turn_rewritten = True  # FRE-1990: the turn is not what was sent
                retry_messages = ctx.messages
                if tools:
                    retry_messages = _append_no_think_to_last_user_message(retry_messages)
                retry_messages = _validate_and_fix_conversation_roles(retry_messages)
                # The trim changed what is actually sent — recompute rather than reuse
                # the pre-trim _prompt_identity, so cache telemetry describes this call.
                retry_prompt_identity = derive_orchestrator_prompt_identity(
                    static_prefix=_static_prefix,
                    request_messages=retry_messages,
                    tools=tools,
                    component_ids=tuple(_component_ids),
                )
                log.warning(
                    PRIMARY_CONTEXT_WINDOW_TRIMMED,
                    trace_id=ctx.trace_id,
                    session_id=ctx.session_id,
                    span_id=span_id,
                    estimated_prompt_tokens=estimated_prompt_tokens,
                    context_length=_resolve_context_max(),
                    dropped_results=dropped_results,
                    dropped_chars=dropped_chars,
                )
                # Recomputed rather than reusing the pre-call _remaining/_deadline_remaining/
                # _lifetime_remaining: the failed first attempt already spent some of the
                # turn's budget.
                _retry_deadline_remaining = _turn_deadline_remaining(ctx)
                _retry_lifetime_remaining = _turn_lifetime_remaining(ctx)
                _retry_remaining = min(_retry_deadline_remaining, _retry_lifetime_remaining)
                if _retry_remaining <= 0:
                    # The rejected first attempt itself exhausted the turn's budget —
                    # the same graceful stop the pre-call gate and a mid-call timeout
                    # both give this, not a dispatched-then-cancelled second call
                    # (codex review, PR #1183: this previously fell through to the
                    # generic failure path below instead).
                    return _handle_llm_call_deadline_timeout(
                        ctx,
                        model_role=model_role,
                        trace_ctx=trace_ctx,
                        span_id=span_id,
                        lifetime_remaining=_retry_lifetime_remaining,
                        deadline_remaining=_retry_deadline_remaining,
                    )
                try:
                    retry_call_result = await _call_primary_llm(
                        ctx,
                        llm_client,
                        respond_role=respond_role,
                        messages=retry_messages,
                        system_prompt=system_prompt,
                        tools=tools,
                        tool_choice=tool_choice,
                        span_ctx=span_ctx,
                        max_retries_override=max_retries_override,
                        prompt_identity=retry_prompt_identity,
                        remaining=_retry_remaining,
                        phase=_inference_phase,
                        detail=_inference_detail,
                        span_id=span_id,
                        trace_ctx=trace_ctx,
                        model_role=model_role,
                    )
                except TimeoutError:
                    # Same graceful-stop treatment as the original call's own
                    # TimeoutError branch — a retry that runs out of budget is not
                    # a failure any more than the first attempt running out is.
                    return _handle_llm_call_deadline_timeout(
                        ctx,
                        model_role=model_role,
                        trace_ctx=trace_ctx,
                        span_id=span_id,
                        lifetime_remaining=_retry_lifetime_remaining,
                        deadline_remaining=_retry_deadline_remaining,
                    )
                except Exception as retry_exc:
                    # Python implicitly chains retry_exc.__context__ to `e` (the
                    # ContextWindowExceededError this except block is handling) since
                    # this raise happens while that block is active — sever it, or an
                    # unrelated retry failure (rate limit, connection drop) would
                    # still walk back to the original rejection via
                    # is_context_window_error's own __context__ fallback and get
                    # misclassified as context_window below (codex review, PR #1183).
                    # __cause__ is untouched: a deliberate `raise ... from origin`
                    # inside the retry's own call stack is a real, meaningful chain
                    # and stays intact.
                    retry_exc.__context__ = None
                    e = retry_exc
                else:
                    # In its own `else`, not inside the `try`: a bug in
                    # _finalize_llm_call_success itself must not be caught by the
                    # `except Exception as retry_exc` above and misattributed to the
                    # retry call (same reasoning as the __context__ severing).
                    if isinstance(retry_call_result, TaskState):
                        return retry_call_result  # SYNTHESIS via user cancel
                    await _confirm_midturn_read(ctx)
                    return await _finalize_llm_call_success(
                        ctx,
                        retry_call_result,
                        model_role=model_role,
                        trace_ctx=trace_ctx,
                        span_id=span_id,
                        cite_only_retry=cite_only_retry,
                        tool_strategy=tool_strategy,
                        step_start_time=step_start_time,
                        generation_bound=_local_generation_bound(llm_client),
                        output_cap=_cloud_output_cap(llm_client),
                        provider=_client_provider(llm_client),
                        forced_answer=is_synthesizing,
                    )

        log.error(
            MODEL_CALL_ERROR,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            error=str(e),
            error_type=type(e).__name__,
        )
        ctx.error = e

        # FRE-398: classify the error and salvage any gathered tool results.
        from personal_agent.error_classification import classify_error

        classified = classify_error(e)

        classified = _with_slm_health_hint(e, classified, ctx)

        classified = _salvage_partial_reply(
            ctx,
            classified,
            lead="The model call failed before I could finish, but here's what I gathered:",
        )
        ctx.classified_error = classified

        error_step: OrchestratorStep = {
            "type": "warning",
            "description": f"LLM call failed: {classified.reason}",
            "metadata": {
                "error": classified.reason,
                "error_type": type(e).__name__,
                "error_category": classified.category,
                "span_id": span_id,
            },
        }
        ctx.steps.append(error_step)
        # ADR-0074 §I3: emit STEP_PLANNING_COMPLETED on error path so traces
        # have a matching completion for every started event.
        log.info(
            STEP_PLANNING_COMPLETED,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            span_id=span_id,
            parent_span_id=trace_ctx.parent_span_id,
            model_role=model_role.value,
            channel=ctx.channel.value,
            status="error",
            error_type=type(e).__name__,
            error_category=classified.category,
        )
        return TaskState.FAILED


async def _dispatch_announced(
    dispatch: Callable[[], Awaitable[dict[str, Any]]],
    *,
    tool_name: str,
    tool_call_id: str,
    session_id: str | None,
    trace_id: str,
) -> dict[str, Any]:
    """Run one tool dispatch between a ``TOOL_CALL_START`` and its ``TOOL_CALL_END``.

    ADR-0123 §2 derives the tool rows of the live panel from these events, and the turn's
    stored call history (FRE-1543) reads the same envelopes, so both show the tool
    (FRE-1547). The end fires on every exit, so a raising dispatch never leaves a row
    spinning. Arguments are not sent: the panel never shows them, and tool arguments
    (file content, commands) must not be copied into ``session_events``.

    Args:
        dispatch: Zero-arg factory for the dispatch coroutine.
        tool_name: The tool being called.
        tool_call_id: The LLM's id for this call. Both events carry it, so a panel can pair
            an end with its start when parallel calls of one tool finish out of order.
        session_id: The turn's session, or ``None`` (no panel, no events).
        trace_id: The turn's trace id, for logs.

    Returns:
        The dispatch result.
    """
    if not session_id:
        return await dispatch()
    from personal_agent.transport.events import ToolEndEvent, ToolStartEvent  # noqa: PLC0415

    await emit_tool_event(
        ToolStartEvent(
            tool_name=tool_name, args={}, session_id=session_id, tool_call_id=tool_call_id
        ),
        trace_id=trace_id,
    )
    summary = "failed"
    failure: ToolErrorDetail | None = None
    try:
        result = await dispatch()
        if result.get("success"):
            summary = ""
        else:
            # FRE-1930: the contract's code and message travel with the failed end, so the
            # user sees why the call failed. Permission refusals come back here too.
            failure = failure_detail(str(result.get("content", "")))
        return result
    except Exception as exc:
        failure = tool_exception_error(tool_name, exc)
        raise
    finally:
        await emit_tool_event(
            ToolEndEvent(
                tool_name=tool_name,
                result_summary=summary,
                session_id=session_id,
                tool_call_id=tool_call_id,
                error_code=failure.code if failure else None,
                error_message=failure.message if failure else None,
            ),
            trace_id=trace_id,
        )


async def step_tool_execution(
    ctx: ExecutionContext, session_manager: SessionManager, trace_ctx: TraceContext
) -> TaskState:
    """Execute tool calls, append results to context.

    This step:
    1. Extracts tool calls from the last assistant message
    2. Executes each tool via ToolExecutionLayer
    3. Appends tool results to ctx.messages as tool role messages
    4. Adds tool execution steps to ctx.steps
    5. Transitions back to LLM_CALL for synthesis

    Args:
        ctx: Execution context.
        session_manager: Session manager.
        trace_ctx: Trace context.

    Returns:
        Next state (LLM_CALL for synthesis, or FAILED on error).
    """
    # Reset before any early-return path — the driver loop's step-span closure
    # reads this back once this function returns something other than
    # TOOL_EXECUTION, and a stale nonzero value from a *previous* round's
    # successful dispatch must not survive onto this round's (possibly
    # zero-tool) exit.
    ctx.last_tool_execution_count = 0

    # ADR-0076 / FRE-1375: Stop button checkpoint — if the user cancelled mid-turn,
    # synthesize from results gathered so far instead of running more tools. Goes
    # straight to SYNTHESIS, never back through another LLM_CALL (AC-3: Stop must
    # never itself schedule more model work).
    if ctx.session_id and _is_turn_cancelled(ctx.session_id):
        await _emit_turn_cancelled(session_id=ctx.session_id, trace_id=ctx.trace_id)
        _stop_turn_for_cancel(ctx)
        return TaskState.SYNTHESIS

    # Loop governance: prevent infinite tool execution cycles
    ctx.tool_iteration_count += 1
    # ADR-0076: push the freshly-incremented tool count to the status bar.
    await _report_turn_progress(ctx)
    _max_iters = _resolve_max_iterations(ctx)

    # ADR-0142 D2/D3 (FRE-1393): ask once when spend crosses a threshold below the
    # ceiling — the drift control for a turn whose iteration count would otherwise
    # run unchecked to the ceiling with no chance for the user to intervene. The
    # threshold always sits below the ceiling: AppConfig refuses a threshold at or
    # above orchestrator_max_tool_iterations, and a grant only raises the ceiling.
    # FRE-1863: not on a local primary. A local round has no price to review, so the card
    # has no purpose there. The turn runs on to the ceiling (50), where the limit pause
    # still applies.
    _spend_review_applies = not _answering_is_local(ctx)
    if (
        not _spend_review_applies
        and ctx.tool_iteration_count == settings.orchestrator_spend_threshold
    ):
        log.info(
            "spend_threshold_not_applicable",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            iteration=ctx.tool_iteration_count,
            threshold=settings.orchestrator_spend_threshold,
            reason="answering_deployment_is_local",
            asked_user=False,
        )
    if (
        _spend_review_applies
        and not ctx.spend_pause_raised
        and ctx.tool_iteration_count >= settings.orchestrator_spend_threshold
    ):
        ctx.spend_pause_raised = True
        log.info(
            "spend_threshold_crossed",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            iteration=ctx.tool_iteration_count,
            threshold=settings.orchestrator_spend_threshold,
        )
        # FRE-973 / ADR-0142 D4a: same no-time-left-to-ask treatment as the
        # tool_iteration_limit check below.
        if min(_turn_deadline_remaining(ctx), _turn_lifetime_remaining(ctx)) <= 0:
            log.info(
                "spend_threshold_pause_skipped_deadline_exceeded",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                iteration=ctx.tool_iteration_count,
            )
            spend_action_id = None
        else:
            spend_action_id = await _maybe_pause_for_constraint(
                session_id=ctx.session_id,
                trace_id=ctx.trace_id,
                user_id=ctx.user_id,
                constraint="spend_threshold",
                context=(
                    f"This turn has used {ctx.tool_iteration_count} tool calls, crossing "
                    f"the {settings.orchestrator_spend_threshold}-call review point."
                ),
                allow_preference=False,
                ctx=ctx,
            )
        if ctx.turn_stopped_early:
            return TaskState.SYNTHESIS
        if spend_action_id != "continue_turn":
            ctx.steps.append(
                {
                    "type": "warning",
                    "description": "Spend threshold reached; forcing LLM synthesis pass",
                    "metadata": {
                        "iteration": ctx.tool_iteration_count,
                        "threshold": settings.orchestrator_spend_threshold,
                    },
                }
            )
            _answer_pending_calls_at_limit(ctx, limit="spend limit")
            ctx.force_synthesis_from_limit = True
            return TaskState.LLM_CALL

    if ctx.tool_iteration_count > _max_iters:
        log.warning(
            "tool_iteration_limit_reached",
            trace_id=ctx.trace_id,
            iteration=ctx.tool_iteration_count,
            max_iterations=_max_iters,
        )
        # ADR-0076: ask the user whether to continue past the limit or finish
        # now, instead of silently forcing synthesis. Stored preferences and
        # the no-WS fallback are handled inside the helper.
        # FRE-973: unless the turn's wall-clock budget is already exhausted —
        # there's no time left to spend asking, so treat it as an automatic
        # decline rather than pausing for a decision the turn can't act on.
        # ADR-0142 D4a (FRE-1392): same treatment for the absolute lifetime cap.
        if min(_turn_deadline_remaining(ctx), _turn_lifetime_remaining(ctx)) <= 0:
            log.info(
                "tool_iteration_limit_pause_skipped_deadline_exceeded",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                iteration=ctx.tool_iteration_count,
            )
            action_id = None
        else:
            action_id = await _maybe_pause_for_constraint(
                session_id=ctx.session_id,
                trace_id=ctx.trace_id,
                user_id=ctx.user_id,
                constraint="tool_iteration_limit",
                context=f"Reached {ctx.tool_iteration_count} tool calls on this turn.",
                ctx=ctx,
            )
        # ADR-0142 D4a (FRE-1392): the lifetime cap can bind while this pause is
        # in flight — stop straight to synthesis rather than granting a bonus or
        # routing back through LLM_CALL for a turn that is already ending.
        if ctx.turn_stopped_early:
            return TaskState.SYNTHESIS
        if action_id == "continue_10":
            ctx.tool_iteration_bonus += 10
            log.info(
                "tool_iteration_limit_extended",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                iteration=ctx.tool_iteration_count,
                new_max=_resolve_max_iterations(ctx),
            )
            # Fall through to execute the pending tool calls under the raised limit.
        else:
            ctx.steps.append(
                {
                    "type": "warning",
                    "description": "Tool loop limit reached; forcing LLM synthesis pass",
                    "metadata": {
                        "iteration": ctx.tool_iteration_count,
                        "max_iterations": _max_iters,
                    },
                }
            )
            # Route back to LLM_CALL with tools disabled so the model synthesizes
            # from all gathered results rather than returning a useless fallback.
            _answer_pending_calls_at_limit(ctx, limit="tool call limit")
            ctx.force_synthesis_from_limit = True
            return TaskState.LLM_CALL

    # Get tool execution layer
    tool_layer = _get_tool_execution_layer()

    # Extract tool calls from the last assistant message
    if not ctx.messages:
        log.error(
            "no_messages_for_tool_execution",
            trace_id=ctx.trace_id,
            error="No messages in context to extract tool calls from",
        )
        ctx.error = ValueError("No messages in context to extract tool calls from")
        return TaskState.FAILED

    last_message = ctx.messages[-1]
    if last_message.get("role") != "assistant":
        log.error(
            "last_message_not_assistant",
            trace_id=ctx.trace_id,
            error="Last message is not from assistant",
        )
        ctx.error = ValueError("Last message is not from assistant")
        return TaskState.FAILED

    # Extract tool calls (OpenAI format)
    tool_calls = last_message.get("tool_calls", [])
    if not tool_calls:
        log.warning(
            "no_tool_calls_in_message",
            trace_id=ctx.trace_id,
            message="No tool calls found in assistant message, transitioning to synthesis",
        )
        return TaskState.SYNTHESIS

    log.info(
        STEP_EXECUTED,
        trace_id=ctx.trace_id,
        tool_count=len(tool_calls),
    )

    # ── Phase 1: Sequential gate check ────────────────────────────────────────
    # Gate FSM mutations must be sequential so call-count and consecutive-count
    # thresholds are correct before any I/O is dispatched (ADR-0062).
    # Mark the start of a new turn so that within-turn parallel dispatch (e.g.
    # 14 bash calls in one assistant message) does not inflate consecutive_count
    # — only cross-turn repeats of the same tool advance the counter.
    ctx.loop_gate.begin_turn()

    tool_results: list[dict[str, Any]] = []  # blocked + error results (immediate)
    allowed_plans: list[dict[str, Any]] = []  # tool calls cleared for async dispatch
    # ADR-0085 / FRE-475: per-result {tool_name, success, arguments} keyed by
    # tool_call_id — the success bit + path arg the transcript message does not
    # carry, needed by the intra-turn digest pass for read→write pinning.
    digest_sidecar: dict[str, dict[str, Any]] = {}
    raw_contents: dict[str, str] = {}

    for tool_call in tool_calls:
        tool_call_id = tool_call.get("id", "")
        function_info = tool_call.get("function", {})
        tool_name = function_info.get("name", "")
        arguments_str = function_info.get("arguments", "{}")

        if not tool_name:
            log.warning("tool_call_missing_name", trace_id=ctx.trace_id, tool_call_id=tool_call_id)
            continue

        # Parse arguments JSON
        try:
            arguments = json.loads(arguments_str)
        except json.JSONDecodeError as e:
            log.error(
                "tool_call_invalid_arguments",
                trace_id=ctx.trace_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                error=str(e),
            )
            # Concise, neutral error — avoids poisoning the model's confidence
            # in tool use on subsequent turns (ADR-0032 §3.1).
            tool_results.append(
                {
                    "tool_call_id": tool_call_id,
                    "role": "tool",
                    "name": tool_name,
                    "content": undispatched_failure(
                        tool_name,
                        dispatch_error(
                            "invalid_json_arguments",
                            f"Arguments for {tool_name} were malformed JSON.",
                            retryable=True,
                            next_action=f"Call {tool_name} again with valid JSON arguments.",
                        ),
                        trace_id=ctx.trace_id,
                    ),
                }
            )
            # FRE-947: the raw string, since parsing it is what failed.
            _record_undispatched_invocation(
                ctx,
                tool_name=tool_name,
                arguments=arguments_str,
                error=f"malformed argument JSON: {e}",
            )
            continue

        # FRE-1969: an old parameter name becomes the current one here, before the skill checks,
        # the loop gate hash, the logs and the dispatch read the arguments.
        arguments = canonical_arguments(tool_name, arguments)

        # ADR-0156 A5.5 steps 2 and 3: a skill-provided tool runs for the primary only after
        # its reveal, and only in a mode that allows it. Both are checked before the loop
        # gate, so a refused call creates no approval card and no loop count. Phase 3 adds a
        # reveal only after every call of this response has passed this point, so a call
        # beside the revealing read_skill is refused whatever the order of execution.
        _skill_refusal = _skill_provided_refusal(ctx, tool_name)
        if _skill_refusal is not None:
            tool_results.append(
                {
                    "tool_call_id": tool_call_id,
                    "role": "tool",
                    "name": tool_name,
                    "content": undispatched_failure(
                        tool_name, _skill_refusal, trace_id=ctx.trace_id
                    ),
                }
            )
            _record_undispatched_invocation(
                ctx,
                tool_name=tool_name,
                arguments=arguments,
                error=f"refused before the loop gate: {_skill_refusal.code}",
            )
            continue

        # FRE-1900: a probe turn loads only the skills of its own catalog. Refused before the
        # loop gate, like the unrevealed tool above.
        _skill_name_refusal = _read_skill_refusal(ctx, tool_name, arguments)
        if _skill_name_refusal is not None:
            tool_results.append(
                {
                    "tool_call_id": tool_call_id,
                    "role": "tool",
                    "name": tool_name,
                    "content": undispatched_failure(
                        tool_name, _skill_name_refusal, trace_id=ctx.trace_id
                    ),
                }
            )
            _record_undispatched_invocation(
                ctx,
                tool_name=tool_name,
                arguments=arguments,
                error=f"refused before the loop gate: {_skill_name_refusal.code}",
            )
            continue

        # Gate pre-check (sequential — FSM state mutations happen here)
        args_hash = stable_hash(arguments)
        loop_policy = _get_tool_loop_policy(tool_name)
        gate_result = ctx.loop_gate.check_before(tool_name, args_hash, loop_policy)
        log.info(
            "tool_loop_gate",
            trace_id=ctx.trace_id,
            decision=gate_result.decision.value,
            tool_name=gate_result.tool_name,
            state_before=gate_result.state_before.value,
            state_after=gate_result.state_after.value,
            reason=gate_result.reason,
            consecutive_count=gate_result.consecutive_count,
            consecutive_failures=gate_result.consecutive_failures,
            total_calls=gate_result.total_calls,
        )
        if gate_result.decision in (
            GateDecision.BLOCK_IDENTITY,
            GateDecision.BLOCK_OUTPUT,
            GateDecision.BLOCK_CONSECUTIVE,
        ):
            tool_results.append(
                _gate_blocked_result(tool_call_id, tool_name, gate_result, trace_id=ctx.trace_id)
            )
            _record_undispatched_invocation(
                ctx,
                tool_name=tool_name,
                arguments=arguments,
                error=f"blocked by loop gate: {gate_result.decision.value}",
            )
            continue

        allowed_plans.append(
            {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "arguments": arguments,
                "args_hash": args_hash,
                "loop_policy": loop_policy,
                "gate_result": gate_result,
            }
        )

    # FRE-1930: a call refused before dispatch never runs between a start and an end event.
    # Announce each one now, so the user sees it like any other failed call.
    for refused in tool_results:
        await announce_failed_call(
            tool_name=refused["name"],
            tool_call_id=refused["tool_call_id"],
            content=refused["content"],
            session_id=ctx.session_id,
            trace_id=ctx.trace_id,
        )

    # FRE-1999: a build with no builder choice asks first, here, before any call is dispatched.
    if any(p["tool_name"] == "artifact_draft" for p in allowed_plans):
        if await _ask_builder_before_build(ctx):
            return TaskState.SYNTHESIS
    # FRE-1999: the pages of this round record the model that makes them (artifact_write,
    # workspace_publish). The tools read its key from the carrier, set in this parent task.
    from personal_agent.orchestrator.constraint_options import (  # noqa: PLC0415
        set_artifact_answering_model as _publish_answering_model,
    )

    _publish_answering_model(ctx.answering_model_key)

    # ── Phase 2: Parallel async dispatch ──────────────────────────────────────
    # I/O-bound tool executions (network, ES, Neo4j) run concurrently; the gate
    # FSM has already been updated sequentially in Phase 1.
    _phase2_start = time.time()
    raw_dispatch: list[Any] = []
    if allowed_plans:
        raw_dispatch = list(
            await asyncio.gather(
                *[
                    _dispatch_announced(
                        functools.partial(
                            dispatch_tool_call,
                            tool_call_id=p["tool_call_id"],
                            tool_name=p["tool_name"],
                            arguments=p["arguments"],
                            tool_layer=tool_layer,
                            trace_ctx=trace_ctx,
                            trace_id=ctx.trace_id,
                            session_id=ctx.session_id,
                            loaded_skills=ctx.loaded_skills,
                            args_hash=p["args_hash"],
                            gate_result=p["gate_result"],
                            loop_policy=p["loop_policy"],
                            revealed_tools=frozenset(ctx.revealed_tools),
                        ),
                        tool_name=p["tool_name"],
                        tool_call_id=p["tool_call_id"],
                        session_id=ctx.session_id,
                        trace_id=ctx.trace_id,
                    )
                    for p in allowed_plans
                ],
                return_exceptions=True,
            )
        )

    # ── Phase 3: Sequential record + result assembly ───────────────────────────
    # gate.record_output and ctx mutations are sequential to preserve gate-FSM
    # invariants and ordering guarantees. Results are appended in allowed_plans order.
    _total_serial_ms = 0
    _max_dispatch_ms = 0
    # FRE-402: first dispatched result that declared a non-recoverable failure.
    terminal_failure: dict[str, Any] | None = None
    for i, raw in enumerate(raw_dispatch):
        plan = allowed_plans[i]

        if isinstance(raw, BaseException):
            # Unexpected exception escaped _dispatch_tool_call's internal handler
            log.error(
                "tool_dispatch_unexpected_exception",
                trace_id=ctx.trace_id,
                tool_name=plan["tool_name"],
                error=str(raw),
            )
            tool_results.append(
                {
                    "tool_call_id": plan["tool_call_id"],
                    "role": "tool",
                    "name": plan["tool_name"],
                    "content": undispatched_failure(
                        plan["tool_name"],
                        tool_exception_error(plan["tool_name"], raw),
                        trace_id=ctx.trace_id,
                    ),
                }
            )
            _record_undispatched_invocation(
                ctx,
                tool_name=plan["tool_name"],
                arguments=plan["arguments"],
                error=f"dispatch raised {type(raw).__name__}: {raw}",
            )
            ctx.loop_gate.record_result(plan["tool_name"], failed=True)
            continue

        dr: dict[str, Any] = raw

        # FRE-402: capture the first terminal (non-recoverable) tool failure so we
        # can short-circuit after assembly instead of looping back to the model.
        if terminal_failure is None and dr.get("terminal"):
            terminal_failure = dr

        # FRE-1956: the terminal stop counts failed calls in a row. A success resets it.
        ctx.loop_gate.record_result(
            dr["tool_name"], failed=call_failed(dr["success"], dr["tool_layer_output"])
        )

        # Gate: record output for output-identity detection (success only)
        if dr["success"] and dr["output_hash"] is not None:
            ctx.loop_gate.record_output(
                dr["tool_name"], dr["args_hash"], dr["output_hash"], dr["loop_policy"]
            )

        content: str = dr["content"]
        # FRE-1990: the result as the tool layer returned it, before the gate advice and the
        # citation marker of this turn. A later turn reads this form.
        raw_contents[dr["tool_call_id"]] = content

        # Inject gate advisory hint into content for advisory decisions
        _ADVISORY_DECISIONS = frozenset(
            {GateDecision.WARN_CONSECUTIVE, GateDecision.ADVISE_IDENTITY}
        )
        if dr["gate_result"].decision in _ADVISORY_DECISIONS:
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict):
                    if dr["gate_result"].decision == GateDecision.WARN_CONSECUTIVE:
                        parsed["_gate_warning"] = (
                            f"{dr['tool_name']} called {dr['gate_result'].consecutive_count} times "
                            "consecutively. Consider synthesizing from gathered results."
                        )
                    else:  # ADVISE_IDENTITY
                        parsed["_gate_warning"] = (
                            f"{dr['tool_name']} called with the same args "
                            f"{dr['gate_result'].total_calls}x. "
                            "Consider whether the result is stable or use prior output."
                        )
                    content = render_json(parsed)
            except json.JSONDecodeError, TypeError:
                pass

        # Persist in ctx.tool_results and ctx.steps (sequential — shared state)
        # FRE-2004: a tool with a private parameter puts masks in the capture, not the words.
        _captured_arguments, _captured_output, _captured_error = _capture_view(
            dr["tool_name"], plan["arguments"], dr["tool_layer_output"], dr["tool_layer_error"]
        )
        ctx.tool_results.append(
            {
                "tool_name": dr["tool_name"],
                "success": dr["success"],
                "output": _captured_output,
                "error": _captured_error,
                "latency_ms": dr["latency_ms"],
                # FRE-947 (ADR-0124 AC-8): the summariser's prompt must carry each
                # invocation's arguments. They previously survived only in the
                # intra-turn digest sidecar and were dropped before the capture.
                "arguments": _captured_arguments,
            }
        )
        # ADR-0138 D2 item 2/3 (FRE-1280). The arguments travel with the content: a tool
        # result is a source only to the extent it is not the model's own arguments
        # returning, and `content` alone cannot answer that.
        _citation_identifier = _register_tool_source(
            ctx,
            tool_name=dr["tool_name"],
            arguments=plan["arguments"],
            content=content,
            success=dr["success"],
        )
        # ADR-0138 D3(a) (FRE-1296): the identifier is only citable if the model can
        # see it. FRE-1280 minted it and stopped there — nothing rendered it into the
        # content the model actually reads. FRE-1662: a web_search entry gets its own marker.
        if _citation_identifier:
            content = _with_entry_sources(
                ctx,
                tool_name=dr["tool_name"],
                arguments=plan["arguments"],
                content=content,
                call_identifier=_citation_identifier,
            )
        ctx.steps.append(
            {
                "type": "tool_call",
                "description": f"Executed tool: {dr['tool_name']}",
                "metadata": {
                    "tool_name": dr["tool_name"],
                    "tool_call_id": dr["tool_call_id"],
                    "success": dr["success"],
                    "latency_ms": dr["latency_ms"],
                },
            }
        )

        # ADR-0156 D2.4 (FRE-1577): a skill body or file loaded in this turn stays verbatim.
        if dr["tool_name"] == "read_skill" and dr["success"]:
            ctx.skill_call_ids.add(dr["tool_call_id"])
            # ADR-0156 A5.3: the loaded skill reveals its tools for the session.
            await _reveal_skill_tools(ctx, dr["tool_layer_output"])

        _total_serial_ms += dr["latency_ms"]
        _max_dispatch_ms = max(_max_dispatch_ms, dr["latency_ms"])

        tool_results.append(
            {
                "tool_call_id": dr["tool_call_id"],
                "role": "tool",
                "name": dr["tool_name"],
                "content": content,
            }
        )
        digest_sidecar[dr["tool_call_id"]] = {
            "tool_name": dr["tool_name"],
            "success": dr["success"],
            "arguments": plan["arguments"],
        }

    # Emit parallel-dispatch telemetry for Kibana efficiency tracking
    if allowed_plans:
        _actual_wall_ms = int((time.time() - _phase2_start) * 1000)
        log.info(
            "tools_dispatched_parallel",
            trace_id=ctx.trace_id,
            count=len(allowed_plans),
            blocked_count=len(tool_calls) - len(allowed_plans),
            max_latency_ms=_max_dispatch_ms,
            total_serial_equivalent_ms=_total_serial_ms,
            actual_wall_ms=_actual_wall_ms,
        )

    # ADR-0085 / FRE-475: intra-turn tool-result digest pass — BIRTH-TIME (case-a).
    # Runs on the fresh `tool_results` batch BEFORE the extend below, so the verbatim
    # bytes of a digested result never enter ctx.messages (no cached-prefix
    # invalidation). Flag-off (default) ⇒ skipped entirely ⇒ zero behaviour change.
    # FRE-1886: a probe turn keeps its results verbatim, so it writes no object to the store.
    if settings.tool_result_compression_enabled and not ctx.probe_turn:
        from personal_agent.orchestrator.tool_result_digest import (  # noqa: PLC0415
            apply_intra_turn_digest,
        )
        from personal_agent.storage.artifact_store import get_artifact_store  # noqa: PLC0415

        _digest_store = get_artifact_store()
        if _digest_store is not None:
            await apply_intra_turn_digest(
                ctx,
                tool_results,
                digest_sidecar,
                trace_ctx=trace_ctx,
                store=_digest_store,
                bus=None,
            )

    # FRE-1990: keep the results that a later turn may read.
    if settings.conversation_keep_tool_results:
        _record_retained_calls(ctx, tool_calls, raw_contents, tool_layer.registry)

    # Append all tool results to messages (digested in place above when enabled).
    ctx.messages.extend(tool_results)

    # ADR-0129 D3 / AC-5: this step's tool count moves onto the step span as an
    # attribute (set by the driver loop's close_step_span call) instead of a
    # separate "tool_execution_completed" log record — the parent-with-no-span_id
    # duplication D3 collapses. See ExecutionContext.last_tool_execution_count.
    ctx.last_tool_execution_count = len(tool_calls)

    # FRE-402: a tool declared a non-recoverable (terminal) failure — short-circuit
    # the reasoning loop instead of routing the error back through the model (which
    # would spend a full primary-model call to produce a "sorry, it failed" reply).
    # Mirrors the step_llm_call failure path: set ctx.error + ctx.classified_error +
    # ctx.final_reply and return FAILED; the shipped execute_task_safe then emits the
    # RUN_ERROR event and surfaces the deterministic reply (FRE-398 machinery).
    if terminal_failure is not None:
        from personal_agent.error_classification import ClassifiedError
        from personal_agent.tools.executor import ToolExecutionError

        classified = ClassifiedError(
            category="tool_failure",
            reason=terminal_failure["terminal_reason"],
            next_step=terminal_failure["terminal_next_step"],
            actions=("retry", "stop"),
        )
        ctx.classified_error = classified
        ctx.final_reply = f"{classified.reason} {classified.next_step}"
        ctx.error = ToolExecutionError(
            terminal_failure.get("tool_layer_error") or "terminal tool failure"
        )
        log.warning(
            "tool_terminal_short_circuit",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tool_name=terminal_failure["tool_name"],
            error_category="tool_failure",
        )
        return TaskState.FAILED

    # Transition back to LLM_CALL for synthesis using the same model that made the tool call.
    last_llm_role: ModelRole | None = None
    for step in reversed(ctx.steps):
        if step.get("type") == "llm_call":
            role_str = (step.get("metadata") or {}).get("model_role")
            if isinstance(role_str, str):
                last_llm_role = ModelRole.from_str(role_str)
            break
    ctx.selected_model_role = last_llm_role or ModelRole.PRIMARY
    # FRE-1997: the normal exit. Every early exit above (a limit, a stop, a failure) leaves the mark
    # clear, so no message reaches a turn that is about to answer or to end.
    ctx.midturn_safe_point = True
    return TaskState.LLM_CALL


async def step_synthesis(
    ctx: ExecutionContext, session_manager: SessionManager, trace_ctx: TraceContext
) -> TaskState:
    """Finalize response.

    This step ensures the final reply is set and completes the task.

    Args:
        ctx: Execution context.
        session_manager: Session manager.
        trace_ctx: Trace context.

    Returns:
        Terminal state (COMPLETED).
    """
    # Ensure final reply is set (should already be set from LLM call)
    if not ctx.final_reply:
        ctx.final_reply = "Task completed"  # Fallback

    # ADR-0138 D3/D4 (FRE-1282): the inline checks, then D4's decision. Placed here
    # because this is where the turn's reply is final and the registry is complete;
    # a retry returns to LLM_CALL, which the driver loop already allows.
    # FRE-1375: skipped entirely once turn_stopped_early — a salvaged reply from a
    # deadline or user Stop is not a generated claim to verify, and enforce mode's
    # retry path (back to TaskState.LLM_CALL) would otherwise issue exactly the
    # extra model call a Stop must never produce (AC-3).
    mode = settings.grounding_verification_mode
    if mode != "off" and not ctx.turn_stopped_early:
        ctx.grounding_attempts += 1
        verification = await _verify_grounding(ctx, trace_ctx)
        turn_shape = _record_grounding(ctx, verification, mode)
        # FRE-1325, ADR-0151 D4 (FRE-1507): computed in `observe` and `enforce`. Held on
        # ctx, not appended here: execute_task_safe adds it after the capture is written.
        ctx.grounding_disclosure = _unsourced_assertion_disclosure(verification, turn_shape)

        if mode == "enforce":
            decision = decide(
                verification,
                shape=turn_shape,
                attempt=ctx.grounding_attempts,
                max_attempts=settings.grounding_max_generation_attempts,
            )
            log.info(
                "grounding_enforcement_decision",
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                decision=decision.decision.value,
                attempt=decision.attempt,
                max_attempts=decision.max_attempts,
                blocking_outcomes=[o.value for o in decision.blocking_outcomes],
            )
            if decision.decision is TurnDecision.RETRY_CITE_ONLY:
                # ADR-0151 D3: one cite-only retry. No tool round is granted, and
                # step_llm_call pins tool_choice="none" on the retry request. The next
                # attempt verifies a new generation and recomputes the note.
                ctx.grounding_disclosure = None
                ctx.messages.append(
                    {"role": "user", "content": build_retry_directive(verification)}
                )
                ctx.grounding_retry_pending = True
                ctx.reply_before_cite_retry = ctx.final_reply
                ctx.final_reply = None
                return TaskState.LLM_CALL
            # ADR-0151 D4: no refusal. The turn delivers this generation, and the note
            # computed above declares what it could not ground.

        # ADR-0138 D3(d)'s sampled offline arm (FRE-1286). Reached only on the delivery
        # branch — the retry above already returned to LLM_CALL — so a turn that retried
        # is sampled once, against its final reply. It runs in the background and never
        # touches this turn: it measures the residue containment cannot see, and its
        # miss rate is the evidence for any future decision to promote entailment inline
        # more generally.
        _schedule_offline_entailment(ctx, verification, trace_ctx)

    # FRE-1990: what the turn sent is read before the markers go. The strip changes the text of
    # assistant messages, and the stored turn must be the bytes that the server cached.
    if settings.conversation_keep_tool_results and not ctx.turn_rewritten:
        from personal_agent.orchestrator.session_history import (  # noqa: PLC0415
            capture_sent_turn,
        )

        ctx.sent_turn = capture_sent_turn(
            ctx.messages, ctx.turn_request_index, ctx.noted_call_ids, ctx.midturn_texts
        )
        ctx.sent_turn_taken = True
    # Markers are protocol and verification has now consumed them — in every mode,
    # since the leak predates the checks that read them.
    _strip_markers_from_turn(ctx)

    # ADR-0101 §6 / FRE-690: guardrail alterations (downscale/drop) are disclosed
    # in the response, deterministically — never left to the model to relay.
    # FRE-928 AC-3 extends the same rule to a constraint default applied without a
    # user decision: silence is what made the first occurrence invisible.
    from personal_agent.orchestrator.constraint_options import (  # noqa: PLC0415
        get_decision_disclosures,
    )

    all_disclosures = list(ctx.attachment_disclosures) + get_decision_disclosures()
    if all_disclosures:
        disclosure_text = "\n\n".join(f"Note: {d}" for d in all_disclosures)
        ctx.final_reply = f"{ctx.final_reply}\n\n{disclosure_text}"

    # ADR-0149 D4 (FRE-1484): the trailer for an incomplete fan-out resolved
    # answer_from_partial — appended last, so it is the final answer's closing
    # lines. Unlike a disclosure, it is written into the persisted assistant
    # message too, not only ctx.final_reply, so the persisted history equals the
    # wire form (ADR-0081) and the next turn replays it as a forward extension.
    # Cleared once consumed: a fresh turn on a fresh ctx sets its own, and
    # nothing on this ctx should re-render a trailer already delivered.
    if ctx.fanout_trailer:
        trailer = ctx.fanout_trailer
        ctx.fanout_trailer = None
        ctx.final_reply = f"{ctx.final_reply}{trailer}"
        if ctx.messages and ctx.messages[-1].get("role") == "assistant":
            # Sync FROM the now-finalized final_reply rather than appending onto
            # messages[-1]'s own content: final_reply is the source of truth for
            # the wire reply (marker stripping and disclosures above write it), so
            # history takes that text plus the trailer rather than a copy that may
            # disagree on more than just the trailer.
            ctx.messages[-1]["content"] = ctx.final_reply
        # Else: no assistant message exists on this turn to carry it (a
        # deadline/lifetime-cap/cancel salvage never appends one) — the wire
        # reply still carries the trailer; persisted history does not, the
        # same as every other salvaged reply on this turn.

    # Update session with new messages
    session_manager.update_session(ctx.session_id, messages=ctx.messages)

    return TaskState.COMPLETED


async def execute_task_safe(
    ctx: ExecutionContext, session_manager: SessionManager
) -> OrchestratorResult:
    """Wrapper with top-level error handling.

    This is the public entry point that ensures the orchestrator never
    raises exceptions. All errors are captured and returned as part of
    the OrchestratorResult.

    Args:
        ctx: Execution context.
        session_manager: Session manager.

    Returns:
        OrchestratorResult with reply, steps, and trace_id.
    """
    try:
        # Note: MCP initialization moved to CLI startup for singleton pattern
        ctx = await execute_task(ctx, session_manager)

        # FRE-1325: the unsourced-assertion note joins the outgoing reply here and nowhere
        # earlier. execute_task has already written the capture from ctx.final_reply, so
        # consolidation never reads this system-written line as something the model said.
        # An errored turn gets none: its reply may be the classified error, not the answer
        # the verdict describes.
        reply = ctx.final_reply or "Task completed"
        if ctx.grounding_disclosure is not None and ctx.error is None:
            reply = f"{reply}\n\nNote: {ctx.grounding_disclosure}"

        # Build result
        result: OrchestratorResult = {
            "reply": reply,
            "steps": ctx.steps,
            "trace_id": ctx.trace_id,
        }
        # FRE-1990: what the service stores for the next turns. Keys are absent when the
        # switch is off, so the result is the one of today.
        if ctx.turn_tool_rounds:
            result["tool_rounds"] = ctx.turn_tool_rounds
        if settings.conversation_keep_tool_results:
            from personal_agent.orchestrator.session_history import (  # noqa: PLC0415
                capture_sent_turn,
            )

            if ctx.turn_rewritten:
                _sent = None
            elif ctx.sent_turn_taken:
                _sent = ctx.sent_turn  # read before the markers were removed
            else:
                _sent = capture_sent_turn(
                    ctx.messages, ctx.turn_request_index, ctx.noted_call_ids, ctx.midturn_texts
                )
            if _sent is not None:
                result["sent_turn"] = _sent
        if ctx.evicted_results:
            result["evicted_results"] = ctx.evicted_results

        if ctx.error:
            # FRE-398: use pre-classified error when available (set by step_llm_call);
            # fall back to classifying here for errors that bypass that path.
            from personal_agent.error_classification import classify_error

            classified = ctx.classified_error or classify_error(ctx.error)
            log.warning(
                TASK_FAILED,
                trace_id=ctx.trace_id,
                session_id=ctx.session_id,
                error=classified.reason,
                error_type=type(ctx.error).__name__,
                error_category=classified.category,
            )
            result["error_category"] = classified.category
            if not ctx.final_reply:
                # No partial work was salvaged — surface the classified message.
                result["reply"] = f"{classified.reason} {classified.next_step}"
            # else: result["reply"] already holds the salvaged partial reply (set above).
            result["steps"].append(
                {
                    "type": "error",
                    "description": classified.reason,
                    "metadata": {
                        "error_type": type(ctx.error).__name__,
                        "error_category": classified.category,
                    },
                }
            )
            await _emit_classified_error(ctx, classified)
            # FRE-1527 AC-4: a failed turn's capture must record what the user
            # actually saw. ctx.final_reply may still be None here (nothing
            # salvaged) even though result["reply"] now holds the classified
            # fallback text the user is about to receive — materialize it before
            # writing, or the capture would wrongly say no reply was given.
            ctx.final_reply = result["reply"]
            _write_task_capture(ctx, outcome="failed")

        # ADR-0081 §D3 Decision 3: the reactive 0.65 soft compaction trigger was
        # removed with the cache_frozen_layout_enabled flag (FRE-941) — the
        # cache-aware scheduler (step_init `_maybe_frozen_reset`) subsumes it;
        # firing reactive compaction here would rewrite history off-schedule and
        # break the forward-extension.
        # CAVEAT (FRE-944, 2026-07-22): "subsumes it" does not hold in production
        # today. `_maybe_frozen_reset` sits below the gateway branch's unconditional
        # return in step_init, so its reset half is unreachable on gateway-driven
        # turns — which is all of them — and `frozen_reset_fired` is at zero. Nothing
        # currently performs the scheduled reset the removed trigger was traded for;
        # only the decision emit was restored (evaluate-and-log). Gateway Stage 7
        # `apply_budget` still trims, so context is bounded, but not by this. See
        # ADR-0092 open item 7.

        log.info(
            REPLY_READY,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            reply_length=len(result["reply"]),
        )
        return result

    except Exception as e:
        log.critical(
            ORCHESTRATOR_FATAL_ERROR,
            trace_id=ctx.trace_id,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        # FRE-398: classify and surface a structured, actionable reply. Prefer
        # ctx.classified_error when execute_task already classified this failure
        # (it may also have salvaged a partial reply — never reclassify over that).
        from personal_agent.error_classification import classify_error

        classified = ctx.classified_error or classify_error(e)
        # FRE-973: this is a last-resort net — execute_task's own except normally
        # salvages first, so this is idempotent (no-op) when ctx.final_reply is
        # already set. It only does real work if execute_task itself raised
        # before reaching its own handler.
        classified = _salvage_partial_reply(
            ctx,
            classified,
            lead="The turn failed before I could finish, but here's what I gathered:",
        )
        log.error(
            TASK_FAILED,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            error=classified.reason,
            error_type=type(e).__name__,
            error_category=classified.category,
        )
        log.info(
            REPLY_READY,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            reply_length=len(ctx.final_reply or ""),
            fatal_error=True,
        )
        await _emit_classified_error(ctx, classified)
        # FRE-1527 AC-4: this is the one path a completely unexpected exception
        # (escaping execute_task itself, not just a modeled turn failure) reaches
        # — codex review of PR #1183 found it previously wrote no capture at all.
        # Materialize the same fallback the returned reply uses before writing.
        ctx.final_reply = ctx.final_reply or f"{classified.reason} {classified.next_step}"
        _write_task_capture(ctx, outcome="failed")
        return {
            # FRE-973: surface any salvaged partial reply instead of always the
            # bare classified message (this previously ignored ctx.final_reply
            # unconditionally).
            "reply": ctx.final_reply,
            # FRE-973: preserve steps recorded before the fatal exception instead
            # of discarding them (this previously replaced ctx.steps outright).
            "steps": [
                *ctx.steps,
                {
                    "type": "error",
                    "description": classified.reason,
                    "metadata": {
                        "error_type": type(e).__name__,
                        "error_category": classified.category,
                    },
                },
            ],
            "trace_id": ctx.trace_id,
        }
