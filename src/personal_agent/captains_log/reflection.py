"""LLM-based reflection generation for Captain's Log.

This module generates reflection entries using DSPy ChainOfThought for structured
outputs, with automatic fallback to manual JSON parsing if DSPy fails.

Based on:
- ADR-0010: Structured LLM Outputs (DSPy adoption)
- ADR-0014: Structured Metrics (deterministic extraction, no LLM for metrics)
- E-008 Test Case A evaluation (100% reliability, ~30-40% code reduction)
"""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, cast

from personal_agent.captains_log.corroboration import stamp_corroboration, suppresses_proposal
from personal_agent.captains_log.dedup import compute_proposal_fingerprint
from personal_agent.captains_log.metrics_extraction import (
    extract_metrics_from_summary,
)
from personal_agent.captains_log.models import (
    CaptainLogEntry,
    CaptainLogEntryType,
    CaptainLogStatus,
    ChangeCategory,
    ChangeScope,
    ProposalSource,
    ProposedChange,
    TelemetryRef,
)
from personal_agent.captains_log.prompt_manifest import build_prompt_manifest
from personal_agent.captains_log.turn_evidence import mark_truncated
from personal_agent.config import settings
from personal_agent.llm_client import ModelRole
from personal_agent.llm_client.dspy_adapter import resolve_dspy_target
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.sysgraph import SysgraphRepository, get_default_sysgraph_repo
from personal_agent.sysgraph.dedup import ReadBeforeEmitDecision, check_before_emit
from personal_agent.sysgraph.repository import ProposalRecord
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.metrics import get_trace_events
from personal_agent.telemetry.trace import SystemTraceContext

log = get_logger(__name__)

# Import DSPy implementation (may not be available)
try:
    from personal_agent.captains_log.reflection_dspy import generate_reflection_dspy

    DSPY_AVAILABLE = True
except ImportError:
    DSPY_AVAILABLE = False
    log.warning(
        "dspy_reflection_unavailable",
        message="DSPy not available, will use manual JSON parsing fallback",
        component="reflection",
    )


# ---------------------------------------------------------------------------
# Phase 2 — Failure-path reflection types (ADR-0056 §D6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FailedToolCall:
    """One failed tool call extracted from a trace (ADR-0056 Phase 2).

    Attributes:
        name: Tool name (e.g. ``"fetch_url"``).
        arguments: Tool arguments at the time of the failure.
        error_message: Exception message or status description.
        trace_id: Trace ID for ES correlation.
    """

    name: str
    arguments: Mapping[str, Any]
    error_message: str
    trace_id: str


@dataclass
class FailureExcerpt:
    """Failure-path summary extracted from a single trace (ADR-0056 Phase 2).

    Attributes:
        failed_tool_calls: Tool calls that ended in error or timeout.
        error_summary: Short human-readable summary of the failure (≤ 200 chars).
        recovery_actions: What the agent did after each failure (retry, fallback, etc.).
        degradation_events: Failures that are not tool calls, one per event, as
            ``"<event> (<detail>)"``: a model call error, a failed planner, a degraded turn.
    """

    failed_tool_calls: list[FailedToolCall] = field(default_factory=list)
    error_summary: str = ""
    recovery_actions: list[str] = field(default_factory=list)
    degradation_events: list[str] = field(default_factory=list)


# Events that record a turn that ran but did not finish cleanly. Each is a failure of the turn,
# not of one tool call. Names are the production event names (FRE-1608 read them from
# ``agent-logs-*``). Each maps to the one field that carries its detail, or ``None``.
_DEGRADATION_EVENTS: Mapping[str, str | None] = {
    "model_call_error": "error_type",
    "planner_failed": "reason",
    "fallback_planner_used": "reason",
    "graceful_degradation_triggered": "reason",
    "turn_degraded": "reason",
    "turn_wall_clock_budget_exceeded_mid_call": None,
    "turn_lifetime_cap_exceeded_mid_call": None,
}
_FAILED_STATUSES: frozenset[str] = frozenset({"error", "timeout", "failed"})


def _tool_failure_events(trace_events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return one event per failed tool call in a trace.

    A call that ran and failed logs ``tool_call_failed`` and then
    ``tool_call_completed`` with ``success=False`` (ADR-0156 D6.3). A call refused before
    it ran logs only the second. A trace recorded before ADR-0156 holds only the first.
    So the failures of one tool are the larger of the two counts, and the
    ``tool_call_failed`` event is kept first because it carries the error text.

    Args:
        trace_events: Trace events, oldest first.

    Returns:
        The failure events, with a failed call counted once.
    """
    failed = [e for e in trace_events if e.get("event") == "tool_call_failed"]
    mirrored: dict[str, int] = {}
    for e in failed:
        name = str(e.get("tool_name", "unknown"))
        mirrored[name] = mirrored.get(name, 0) + 1

    unmirrored: list[Mapping[str, Any]] = []
    for e in trace_events:
        if e.get("event") != "tool_call_completed" or e.get("success") is not False:
            continue
        name = str(e.get("tool_name", "unknown"))
        if mirrored.get(name, 0) > 0:
            mirrored[name] -= 1
        else:
            unmirrored.append(e)
    return [*failed, *unmirrored]


def _degradation_notes(trace_events: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return one note per failure of the turn that is not a tool call.

    Args:
        trace_events: Trace events, oldest first.

    Returns:
        Notes of the form ``"<event> (<detail>)"``, or the bare event name when the event
        carries no detail.
    """
    notes: list[str] = []
    for e in trace_events:
        name = str(e.get("event", ""))
        if name.startswith("tool_call_"):
            continue
        if name in _DEGRADATION_EVENTS:
            detail_key = _DEGRADATION_EVENTS[name]
            detail = e.get(detail_key) if detail_key else None
        elif name == "expansion_controller_complete" and e.get("degraded") is True:
            detail = "degraded"
        elif str(e.get("status", "")) in _FAILED_STATUSES:
            detail = f"status={e.get('status')}"
        else:
            continue
        notes.append(f"{name} ({detail})" if detail else name)
    return notes


def _extract_failure_excerpt(trace_events: Sequence[dict[str, Any]]) -> FailureExcerpt | None:
    """Extract a failure-path excerpt from a trace's raw events.

    Covers every failure a production trace records: a failed tool call
    (``tool_call_failed`` or ``tool_call_completed`` with ``success=False``, counted once),
    and the failures of the turn itself (``model_call_error``, ``planner_failed``,
    degraded turns and any event with a failed ``status``). For each failed tool call,
    checks the next tool event to detect retries or fallback strategies.

    Returns ``None`` when the trace has no failure (Phase 2 should skip).

    Args:
        trace_events: List of structlog event dicts from ``get_trace_events()``.

    Returns:
        ``FailureExcerpt`` when at least one failure is present, else ``None``.
    """
    failed_calls: list[FailedToolCall] = []
    recovery_actions: list[str] = []
    last_error: str = ""

    failure_ids = {id(e) for e in _tool_failure_events(trace_events)}
    for i, event in enumerate(trace_events):
        if id(event) not in failure_ids:
            continue

        tool_name = str(event.get("tool_name", "unknown"))
        # ``tool_call_failed`` carries the text in ``error``. A refused call logs only
        # ``error_code``.
        error_msg = str(event.get("error") or event.get("error_code") or "unknown error")
        trace_id = str(event.get("trace_id", ""))

        failed_calls.append(
            FailedToolCall(
                name=tool_name,
                arguments={},
                error_message=error_msg,
                trace_id=trace_id,
            )
        )
        last_error = error_msg

        # Check for recovery in the next tool event. The call's own mirror
        # (``tool_call_completed success=False`` right after ``tool_call_failed``) is
        # the same failure, not a retry.
        nxt = i + 1
        if (
            event.get("event") == "tool_call_failed"
            and nxt < len(trace_events)
            and trace_events[nxt].get("event") == "tool_call_completed"
            and trace_events[nxt].get("success") is False
            and trace_events[nxt].get("tool_name") == event.get("tool_name")
        ):
            nxt += 1
        if nxt < len(trace_events):
            next_ev = trace_events[nxt]
            next_tool = (
                str(next_ev.get("tool_name", ""))
                if str(next_ev.get("event", "")).startswith("tool_call_")
                else ""
            )
            if next_tool == tool_name:
                recovery_actions.append(f"Retried {tool_name} with same arguments")
            elif next_tool:
                recovery_actions.append(f"Switched from {tool_name} to {next_tool}")

    degradation = _degradation_notes(trace_events)
    if not failed_calls and not degradation:
        return None

    if last_error:
        error_summary = mark_truncated(last_error, 200)
    elif failed_calls:
        error_summary = f"{len(failed_calls)} tool failure(s)"
    else:
        error_summary = mark_truncated(degradation[-1], 200)
    return FailureExcerpt(
        failed_tool_calls=failed_calls,
        error_summary=error_summary,
        recovery_actions=recovery_actions,
        degradation_events=degradation,
    )


def _build_failure_path_input(trace_events: Sequence[dict[str, Any]]) -> tuple[bool, str]:
    """Build the failure-path inputs of a reflection from a trace's events.

    Args:
        trace_events: Trace events, oldest first.

    Returns:
        ``(had_errors, failure_excerpt_json)``. A trace with no failure gives
        ``(False, "")``.
    """
    excerpt = _extract_failure_excerpt(trace_events)
    if excerpt is None:
        return False, ""
    return True, json.dumps(
        {
            "failed_tool_calls": [
                {
                    "name": fc.name,
                    "error_message": fc.error_message,
                    "trace_id": fc.trace_id,
                }
                for fc in excerpt.failed_tool_calls
            ],
            "degradation_events": excerpt.degradation_events,
            "error_summary": excerpt.error_summary,
            "recovery_actions": excerpt.recovery_actions,
        },
        ensure_ascii=False,
    )


REFLECTION_PROMPT = """You are a personal AI agent analyzing your own task execution to generate insights and improvement proposals.

## Task Context
- **User Message**: {user_message}
- **Trace ID**: {trace_id}
- **Steps Completed**: {steps_count}
- **Final State**: {final_state}
- **Reply Length**: {reply_length} characters

## Telemetry Events
{telemetry_summary}

## Prompt Composition (this turn)
{prompt_manifest}

## Your Task
Analyze this task execution and generate a structured reflection entry with:

1. **Rationale**: What happened? Key observations about the execution.
2. **Supporting Metrics**: Specific metrics that stand out (e.g., "llm_call_duration: 2.3s", "tool_executions: 3")
3. **Proposed Change** (if any): Concrete, actionable improvement suggestion based on evidence
   - What to change
   - Why it would help
   - How to implement it
4. **Impact Assessment**: Expected benefits if the change is implemented

Focus on:
- Performance patterns (slow operations, repeated calls)
- Error patterns (failures, retries)
- Tool usage patterns (which tools, success rates, unnecessary calls, permission issues)
- Tool effectiveness (did tool calls provide value or could LLM handle directly?)
- Mode/governance interactions
- Opportunities for optimization (caching, parallelization, reduced tool calls)
- Prompt composition patterns (unused components, unstable static prefix hash); when proposing a prompt change, name the specific component_id from the
  taxonomy and set scope to llm_client or orchestrator

If this was a simple, successful task with no issues, keep the reflection lightweight.
If there were errors, inefficiencies, or interesting patterns, provide deeper analysis.

Respond with ONLY valid JSON in this exact format:
{{
  "rationale": "string",
  "proposed_change": {{
    "what": "string",
    "why": "string",
    "how": "string",
    "category": "performance|reliability|concurrency|knowledge|cost|ux|observability|architecture|safety",
    "scope": "llm_client|orchestrator|second_brain|captains_log|brainstem|tools|telemetry|governance|insights|config|cross_cutting"
  }} | null,
  "supporting_metrics": ["metric1: value1", "metric2: value2"],
  "impact_assessment": "string" | null,
  "related_adrs": [],
  "related_experiments": []
}}

Do not include markdown formatting, explanations, or any text outside the JSON object."""


# FRE-1034: agent-logs-* has index.refresh_interval=5s (not the 1s default —
# confirmed on both the live index and docker/elasticsearch/index-template.json).
# Reflection fires ~1.5s after task completion, inside that window, so querying
# immediately would silently return fewer events than the trace actually has —
# missing exactly the newest events of the trace being reflected on. Waiting out
# the window is free: this reflection trigger is fire-and-forget
# (orchestrator/executor.py's run_in_background) with nothing awaiting it.
ES_REFRESH_WAIT_SECONDS = 5.5


async def _fetch_trace_events(trace_id: str) -> list[dict[str, Any]]:
    """Fetch trace events for reflection: ES hot path, file fallback (FRE-1034).

    Waits out the ES refresh window (see ``ES_REFRESH_WAIT_SECONDS``), then queries
    Elasticsearch directly with a plain ``await`` — genuine async I/O that
    parallelizes across concurrent reflections, unlike the file-based path (which
    stays thread-offloaded below but serializes under the GIL on its pure-Python
    substring scan). Falls back to the file-based path only if Elasticsearch is
    unreachable; this is a deliberate, logged fallback, not the normal path.

    Args:
        trace_id: Trace identifier to reconstruct.

    Returns:
        Trace events from Elasticsearch, or from the local log file if ES fails.
    """
    await asyncio.sleep(ES_REFRESH_WAIT_SECONDS)
    from personal_agent.telemetry import TelemetryQueries

    queries = TelemetryQueries()
    try:
        return await queries.get_trace_events(trace_id)
    except Exception:
        log.warning(
            "es_trace_fetch_failed_falling_back_to_file",
            trace_id=trace_id,
            component="reflection",
            exc_info=True,
        )
        # Deliberate fallback (FRE-1034): file-based get_trace_events already has
        # its own line_filter prefilter and stays thread-offloaded here so this
        # degraded path still doesn't block the event loop.
        return await asyncio.to_thread(get_trace_events, trace_id=trace_id)
    finally:
        # This creates its own AsyncElasticsearch client per call (a fresh one
        # every reflection, since this is a fire-and-forget background task with
        # no natural place to share/pool one) — close it explicitly so it doesn't
        # leak a connection per turn (FRE-1034: this ticket's whole theme is
        # per-turn resource hygiene on this exact hot path).
        await queries.disconnect()


def _binding_mode() -> str | None:
    """Return the ``captains_log`` binding's ``mode``, or ``None`` when it declares none.

    ``resolve_role_model_key`` returns a deployment key, so the binding's mode does not reach
    the DSPy call or the factory unless the call site passes it (FRE-1911, as FRE-1907 did for
    ``session_summary``).

    Returns:
        The mode name, or ``None``.
    """
    from personal_agent.config import load_model_config  # noqa: PLC0415

    binding = load_model_config().roles.get("captains_log")
    return binding.mode if binding is not None else None


async def generate_reflection_entry(
    user_message: str,
    trace_id: str,
    steps_count: int,
    final_state: str | None,
    reply_length: int,
    metrics_summary: dict[str, Any] | None = None,
    hit_iteration_limit: bool = False,
    task_type: str = "",
    iteration_count: int = 0,
    max_iterations: int = 0,
    session_id: str | None = None,
    eval_mode: bool = False,
    sysgraph_repo: SysgraphRepository | None = None,
) -> CaptainLogEntry:
    """Generate an LLM-based reflection entry analyzing task execution.

    Uses DSPy ChainOfThought for structured output generation (ADR-0010).
    Falls back to manual JSON parsing if DSPy is unavailable or fails.

    Includes request-scoped metrics summary (ADR-0012) for performance context.

    Args:
        user_message: The user's original message.
        trace_id: Trace ID for the task execution.
        steps_count: Number of orchestrator steps executed.
        final_state: Final task state (e.g., "COMPLETED", "FAILED"), or None if not available.
        reply_length: Length of the agent's reply.
        metrics_summary: Optional request-scoped metrics summary from RequestMonitor (ADR-0012).
        hit_iteration_limit: True when the agent was forced to stop by the tool iteration cap.
            When True, the reflection model is nudged to propose raising the global ceiling.
        task_type: TaskType value string (e.g. "analysis"), context for the reflection only.
        iteration_count: Actual tool iterations consumed this request.
        max_iterations: Effective cap that was applied.
        session_id: Optional session ID for the task; threaded through to the
            ``missing_skill_requested`` warnings emitted on capability-gap
            recognition (FRE-328) so the ≥2-distinct-sessions clustering
            threshold can be evaluated.
        eval_mode: True when the task originated from an eval run (FRE-523).
            Stamped onto the returned entry so the promotion pipeline skips it
            (no Linear issues filed off eval prompts).
        sysgraph_repo: Optional connected SysgraphRepository for the ADR-0105
            D9/FRE-721 generation-time read-before-emit check. When ``None``
            (the default), falls back to the process-level shared repository
            via ``get_default_sysgraph_repo()`` — never blocks reflection
            generation when sysgraph is unwired or unreachable.

    Returns:
        A rich CaptainLogEntry with LLM-generated insights.

    Notes:
        - Prefers DSPy ChainOfThought (E-008: 0% parse failures)
        - Falls back to manual approach if DSPy unavailable/fails
        - Final fallback: basic reflection with task metadata only
        - Includes performance metrics for richer context (ADR-0012)
    """
    # Query telemetry for this trace (needed for both DSPy and manual). FRE-1034:
    # Elasticsearch hot path (genuine async I/O, parallelizes under concurrency),
    # falling back to the thread-offloaded file path only if ES is unreachable.
    trace_events = await _fetch_trace_events(trace_id)
    telemetry_summary = _summarize_telemetry(trace_events, metrics_summary)

    # FRE-409: Build prompt-composition manifest from already-fetched trace events.
    prompt_manifest = build_prompt_manifest(trace_events)
    log.info(
        "reflection_prompt_manifest_built",
        trace_id=trace_id,
        manifest_available=prompt_manifest != "Prompt manifest: unavailable",
        component="reflection",
    )

    # Ensure final_state is a string (DSPy expects string, not None)
    effective_final_state = final_state or "UNKNOWN"

    # Resolve the configured model for Captain's Log (ADR-0031).
    # DSPy handles both local and cloud models via configure_dspy_lm() — no
    # separate cloud branch needed (FRE-253).
    from personal_agent.config import resolve_role_model_key

    _captains_log_role = resolve_role_model_key("captains_log")
    _captains_log_mode = _binding_mode()

    # Phase 2: failure-path excerpt (ADR-0056 §D6; on by default since FRE-1608)
    failure_excerpt_json = ""
    had_errors = False
    if settings.failure_path_reflection_enabled:
        had_errors, failure_excerpt_json = _build_failure_path_input(trace_events)
    # FRE-1612: what the entry records. Unknown (None) when the failure path is off,
    # because ``had_errors`` is then False for every turn, failed or not.
    recorded_had_errors = had_errors if settings.failure_path_reflection_enabled else None
    telemetry_available = bool(trace_events)

    # Try DSPy approach first (if available)
    if DSPY_AVAILABLE:
        try:
            log.info(
                "attempting_dspy_reflection",
                trace_id=trace_id,
                had_errors=had_errors,
                failure_path_enabled=settings.failure_path_reflection_enabled,
                component="reflection",
            )
            _dspy_kwargs: dict[str, Any] = {
                "user_message": user_message,
                "trace_id": trace_id,
                "steps_count": steps_count,
                "final_state": effective_final_state,
                "reply_length": reply_length,
                "telemetry_summary": telemetry_summary,
                "metrics_summary": metrics_summary,  # ADR-0014: Deterministic extraction
                "captains_log_role": _captains_log_role,
                "captains_log_mode": _captains_log_mode,
                "failure_excerpt_json": failure_excerpt_json,
                "had_errors": had_errors,
                "hit_iteration_limit": hit_iteration_limit,
                "task_type": task_type,
                "iteration_count": iteration_count,
                "max_iterations": max_iterations,
                "prompt_manifest": prompt_manifest,
            }

            # FRE-989 finding eight: DSPy calls its provider directly, so this
            # channel reserved nothing and wrote no api_costs row — reflection
            # on `captains_log` (cloud: claude_sonnet then, gpt-6.1-sol since FRE-1646) was spending
            # invisibly, on the very role behind the FRE-987 incident.
            #
            # Only the CLOUD placement is gated: a local DSPy call is free and
            # must not consume a paid lane's headroom (mirrors the unified
            # client's local/cloud placement split, ADR-0141 D7). Reservation
            # failure lands
            # inside this try, so a denial degrades exactly like any other DSPy
            # failure — through to the manual client below, which is itself
            # gated and will deny again, honouring captains_log's `nack`.
            _dspy_role = _captains_log_role or ModelRole.CAPTAINS_LOG.value
            _, _dspy_def, _dspy_is_cloud = resolve_dspy_target(_dspy_role)

            if _dspy_is_cloud:
                from personal_agent.cost_gate import budget_role_for
                from personal_agent.llm_client.dspy_gate import gated_dspy_job

                # Size the reservation from EVERY input DSPy will put in the
                # prompt, not just the user message — the signature also carries
                # the telemetry summary, the metrics and any failure excerpt,
                # which together dwarf it. Sizing on user_message alone
                # under-counted input tokens by a large factor, and the estimate
                # is what gets committed whenever the real cost can't be read.
                _sizing_prompt = "\n".join(
                    part
                    for part in (
                        user_message,
                        telemetry_summary,
                        str(metrics_summary or ""),
                        failure_excerpt_json,
                        prompt_manifest,
                    )
                    if part
                )
                async with gated_dspy_job(
                    budget_role=budget_role_for(ModelRole.CAPTAINS_LOG.value),
                    model=f"{_dspy_def.provider}/{_dspy_def.id}",
                    messages=[{"role": "user", "content": _sizing_prompt}],
                    max_tokens=_dspy_def.max_tokens or 4096,
                    trace_ctx=SystemTraceContext.new(
                        "captains_log_reflection", session_id=session_id
                    ),
                ) as _cost_sink:
                    entry, missing_skill_names = await asyncio.to_thread(
                        generate_reflection_dspy, cost_sink=_cost_sink, **_dspy_kwargs
                    )
            else:
                # FRE-1911: DSPy calls the local server directly, so it took no slot and ranked
                # with owner chat. Take one as BACKGROUND on the deployment, as the client does.
                from personal_agent.llm_client.concurrency import (
                    InferencePriority as _SlotPriority,
                )
                from personal_agent.llm_client.concurrency import (
                    get_inference_concurrency_controller,
                )

                async with get_inference_concurrency_controller().request_slot(
                    role=_dspy_role,
                    priority=_SlotPriority.BACKGROUND,
                    timeout=120.0,
                    trace_id=trace_id,
                ):
                    entry, missing_skill_names = await asyncio.to_thread(
                        generate_reflection_dspy, **_dspy_kwargs
                    )
            log.info(
                "dspy_reflection_succeeded",
                trace_id=trace_id,
                has_proposal=entry.proposed_change is not None,
                metrics_count=len(entry.supporting_metrics),
                component="reflection",
            )
            # FRE-328 follow-up — emit gap-recognition warnings to agent-logs-*.
            # session_id is required by the ≥2-distinct-sessions clustering
            # threshold in InsightsEngine.detect_missing_skill_patterns.
            # Emitted here on the main loop because that is where the thread
            # returns to, not because it has to be: FRE-1055 made the ES handler
            # deliver from any thread.
            if missing_skill_names:
                from personal_agent.captains_log.reflection_dspy import (
                    emit_missing_skill_warnings,
                )

                emit_missing_skill_warnings(
                    missing_skill_names,
                    trace_id=trace_id,
                    session_id=session_id,
                )
            entry.eval_mode = eval_mode  # FRE-523 provenance
            entry.had_errors = recorded_had_errors
            entry.telemetry_available = telemetry_available
            # FRE-1340: persist the signal on the entry itself, not just the log
            # warning above — the warning is ephemeral and depends on
            # InsightsEngine's clustering job running before logs age out.
            entry.missing_skill_names = missing_skill_names
            await _apply_read_before_emit(
                entry, sysgraph_repo, trace_id=trace_id, eval_mode=eval_mode
            )
            return entry
        except Exception as e:
            # DSPy failed, fallback to manual
            log.warning(
                "dspy_reflection_failed_fallback_manual",
                trace_id=trace_id,
                error_type=type(e).__name__,
                error_message=str(e),
                component="reflection",
            )
            # Continue to manual approach below

    # Manual approach (fallback or DSPy not available)
    try:
        log.info(
            "attempting_manual_reflection",
            trace_id=trace_id,
            dspy_available=DSPY_AVAILABLE,
            component="reflection",
        )

        # Manual approach: Create reflection prompt
        prompt = REFLECTION_PROMPT.format(
            user_message=mark_truncated(user_message, 400),
            trace_id=trace_id,
            steps_count=steps_count,
            final_state=effective_final_state,
            reply_length=reply_length,
            telemetry_summary=telemetry_summary,
            prompt_manifest=prompt_manifest,
        )

        from personal_agent.llm_client.concurrency import InferencePriority

        # FRE-1037: route via the factory using the already-resolved captains_log
        # model key. The bare local-only client this used to sit beside is gone
        # (ADR-0141 D1) — it could not honour a cloud captains_log binding, and
        # the DSPy fallback that was its only remaining consumer now resolves
        # placement through configure_dspy_lm instead.
        manual_client = get_llm_client_for_key(
            _captains_log_role, budget_role="captains_log", mode=_captains_log_mode
        )

        # Call LLM with manual prompt (reasoning model)
        response = await manual_client.respond(
            role=ModelRole.CAPTAINS_LOG,
            messages=[{"role": "user", "content": prompt}],
            # FRE-1440: the `temperature=0.3` that stood here was a live latent
            # defect. captains_log bound claude_sonnet (model_roles.yaml), whose
            # dialect is anthropic_adaptive, and Sonnet 5 rejects every sampler
            # as deprecated — litellm raises for that pair with or without
            # allowed_openai_params (FRE-1430 F5/F6). It went unnoticed because
            # this is the manual fallback beneath reflection's DSPy path. A
            # sampler now lives only in a mode on the model (ADR-0145 D3a), and
            # anthropic_adaptive accepts none, so there is nothing to declare.
            # Since FRE-1646 the binding is gpt-6.1-sol, which takes no sampler either.
            max_tokens=3000,  # Increased for reasoning models with thinking process
            # FRE-1007: the hard-coded reasoning_effort="medium" that stood here is
            # removed — the depth is declared on the deployment now, so this fallback
            # and reflection's primary DSPy path finally agree. They did not before:
            # this path sent medium while the DSPy path sent nothing and inherited the
            # provider's default. Both now carry the declared value.
            trace_ctx=SystemTraceContext.new("captains_log_reflection", session_id=session_id),
            priority=InferencePriority.BACKGROUND,
            priority_timeout=30.0,
        )

        # Parse LLM response (manual JSON parsing)
        # Log the response structure for debugging
        raw_response = response.get("raw", {})
        log.info(
            "reflection_llm_raw_response",
            response_keys=list(response.keys()),
            content_type=type(response.get("content")).__name__,
            content_value=response.get("content")[:100] if response.get("content") else None,
            raw_keys=list(raw_response.keys()) if raw_response else [],
            trace_id=trace_id,
        )

        content = response.get("content", "")
        reasoning_trace = response.get("reasoning_trace", "")

        # DeepSeek R1 and similar models put actual content in raw.choices[0].message.reasoning_content
        raw_response = response.get("raw", {})
        reasoning_content = None
        if raw_response and "choices" in raw_response:
            first_choice = raw_response["choices"][0] if raw_response["choices"] else {}
            message = first_choice.get("message", {})
            reasoning_content = message.get("reasoning_content")

        log.info(
            "reflection_llm_response_received",
            content_length=len(content) if content else 0,
            reasoning_length=len(reasoning_trace) if reasoning_trace else 0,
            reasoning_content_length=len(reasoning_content) if reasoning_content else 0,
            has_content=bool(content),
            has_reasoning=bool(reasoning_trace),
            has_reasoning_content=bool(reasoning_content),
            trace_id=trace_id,
        )

        # Priority: content (actual response) > reasoning_trace > reasoning_content (thinking process)
        if content:
            # Content already set, this is the actual response
            pass
        elif reasoning_trace:
            content = reasoning_trace
            log.info("using_reasoning_trace_as_content", trace_id=trace_id)
        elif reasoning_content:
            content = reasoning_content
            log.info("using_reasoning_content", trace_id=trace_id)

        if not content:
            raise ValueError(
                "LLM returned empty response (no content, reasoning_trace, or reasoning_content)"
            )

        reflection_data = _parse_reflection_response(content, trace_id=trace_id)

        # Extract metrics deterministically (ADR-0014) - NO LLM INVOLVED
        # This overrides any metrics the LLM might have generated in the JSON
        string_metrics, structured_metrics = extract_metrics_from_summary(metrics_summary)

        # Create entry with BOTH metric formats (ADR-0014)
        title = f"Task: {user_message[:50]}" if len(user_message) > 50 else f"Task: {user_message}"

        proposed_change = _build_proposed_change(reflection_data.get("proposed_change"))

        entry = CaptainLogEntry(
            entry_id="",  # Will be generated by manager
            timestamp=datetime.now(timezone.utc),
            type=CaptainLogEntryType.REFLECTION,
            title=title,
            rationale=reflection_data["rationale"],
            proposed_change=proposed_change,
            supporting_metrics=string_metrics,  # Deterministic extraction (ADR-0014)
            metrics_structured=structured_metrics if structured_metrics else None,  # ADR-0014
            impact_assessment=reflection_data.get("impact_assessment"),
            status=CaptainLogStatus.AWAITING_APPROVAL,
            related_adrs=reflection_data.get("related_adrs", []),
            related_experiments=reflection_data.get("related_experiments", []),
            telemetry_refs=[TelemetryRef(trace_id=trace_id, metric_name=None, value=None)],
        )

        log.info(
            "manual_reflection_generated",
            trace_id=trace_id,
            has_proposal=entry.proposed_change is not None,
            metrics_count=len(entry.supporting_metrics),
            metrics_structured_count=len(entry.metrics_structured)
            if entry.metrics_structured
            else 0,
            deterministic_metrics=True,  # ADR-0014
            component="reflection",
        )

        entry.eval_mode = eval_mode  # FRE-523 provenance
        entry.had_errors = recorded_had_errors
        entry.telemetry_available = telemetry_available
        await _apply_read_before_emit(entry, sysgraph_repo, trace_id=trace_id, eval_mode=eval_mode)
        return entry

    except Exception as e:
        # Final fallback to basic reflection if both DSPy and manual fail
        log.warning(
            "all_reflection_methods_failed_fallback_basic",
            trace_id=trace_id,
            error_type=type(e).__name__,
            error_message=str(e),
            component="reflection",
        )
        return _create_basic_reflection_entry(
            user_message,
            trace_id,
            steps_count,
            effective_final_state,
            reply_length,
            eval_mode=eval_mode,
            had_errors=recorded_had_errors,
            telemetry_available=telemetry_available,
        )


def _build_proposed_change(raw: dict[str, str] | None) -> ProposedChange | None:
    """Build a ProposedChange with ADR-0030 category/scope/fingerprint from parsed JSON.

    Gracefully handles missing or invalid category/scope values.

    Args:
        raw: Dict with at least what/why/how keys, optionally category and scope.

    Returns:
        ProposedChange with fingerprint if category and scope are valid, else None.
    """
    if not raw:
        return None

    category: ChangeCategory | None = None
    scope: ChangeScope | None = None
    try:
        category = ChangeCategory(raw.get("category", ""))
    except ValueError:
        pass
    try:
        scope = ChangeScope(raw.get("scope", ""))
    except ValueError:
        pass

    fingerprint = None
    if category and scope:
        fingerprint = compute_proposal_fingerprint(category, scope, raw["what"])

    return ProposedChange(
        what=raw["what"],
        why=raw["why"],
        how=raw["how"],
        category=category,
        scope=scope,
        source=ProposalSource.REFLECTION,
        fingerprint=fingerprint,
        first_seen=datetime.now(timezone.utc),
    )


async def _apply_read_before_emit(
    entry: CaptainLogEntry,
    sysgraph_repo: SysgraphRepository | None,
    *,
    trace_id: str | None,
    eval_mode: bool = False,
) -> None:
    """ADR-0105 D9/FRE-721: suppress `entry.proposed_change` for a decided/awaiting equivalent.

    Mutates `entry` in place — sets `proposed_change` to `None` when an equivalent
    idea is already decided or still awaiting *below the promotion bar* (the
    rationale/metrics still flow through, "at most an annotation" per AC-9). No-op
    when the entry carries no proposal, or its category/scope don't resolve to known
    enums.

    FRE-1354: a reinforcement at or above ``settings.promotion_min_seen_count`` is
    kept and stamped with the canonical row's corroboration instead. Erasing it was
    what made the most corroborated proposal in the system the one that could never
    promote — see :mod:`personal_agent.captains_log.corroboration`.

    Args:
        entry: The reflection entry about to be returned to the caller.
        sysgraph_repo: Explicit repo override, or None to use the shared
            process-level singleton (``get_default_sysgraph_repo()``).
        trace_id: Originating request trace_id for log correlation (ADR-0074 §I3).
        eval_mode: True when the entry came from an eval run. The check is skipped: it
            increments or inserts a production sysgraph row on most branches, and an eval
            turn must not change production state (FRE-1608). The proposal stays on the
            entry, and promotion skips every ``eval_mode`` entry (FRE-523).
    """
    if eval_mode:
        return

    pc = entry.proposed_change
    if pc is None or pc.category is None or pc.scope is None or not pc.fingerprint:
        return

    repo = sysgraph_repo if sysgraph_repo is not None else get_default_sysgraph_repo()
    result = await check_before_emit(
        repo,
        source=ProposalSource.REFLECTION.value,
        category=pc.category.value,
        scope=pc.scope.value,
        proposal=ProposalRecord(
            source=ProposalSource.REFLECTION.value,
            category=pc.category.value,
            fingerprint=pc.fingerprint,
            what=pc.what,
            why=pc.why,
            how=pc.how,
            seen_count=1,
            scope=pc.scope.value,
        ),
        trace_id=trace_id,
    )
    if suppresses_proposal(result, min_seen_count=settings.promotion_min_seen_count):
        log.info(
            "reflection_proposal_suppressed_by_read_before_emit",
            decision=result.decision.value,
            seen_count=result.seen_count,
            trace_id=trace_id,
        )
        entry.proposed_change = None
        return

    if result.decision is ReadBeforeEmitDecision.REINFORCED:
        entry.proposed_change = stamp_corroboration(pc, result)
        log.info(
            "reflection_proposal_corroborated_for_promotion",
            seen_count=result.seen_count,
            fingerprint=result.fingerprint,
            trace_id=trace_id,
        )


def _summarize_telemetry(
    events: list[dict[str, Any]], metrics_summary: dict[str, Any] | None = None
) -> str:
    """Summarize telemetry events and metrics for inclusion in LLM prompt.

    Combines traditional telemetry events with request-scoped metrics summary
    (ADR-0012) to provide comprehensive performance context.

    Args:
        events: List of telemetry events.
        metrics_summary: Optional request-scoped metrics from RequestMonitor.

    Returns:
        Human-readable summary string.
    """
    if not events:
        summary_parts = ["No telemetry events found for this trace."]
    else:
        # Extract key events
        event_types: dict[str, int] = {}
        for event in events:
            event_name = event.get("event", "unknown")
            event_types[event_name] = event_types.get(event_name, 0) + 1

        model_calls = [e for e in events if e.get("event") == "model_call_completed"]
        errors = [e for e in events if "error" in str(e.get("event", "")).lower()]

        summary_parts = [
            f"**Event Counts**: {json.dumps(event_types, indent=2)}",
        ]

        # Per-call duration is not in telemetry events: it is a Tempo span attribute
        # (ADR-0129). Say so. Printing 0ms for a missing value reads as a fast call.
        if model_calls:
            summary_parts.append(
                f"**LLM Calls**: {len(model_calls)} calls (duration: not available)"
            )

        # A failed call that logs both events is one call (ADR-0156 D6.3): the failure
        # event consumes the mirrored ``tool_call_completed success=False``.
        tool_names = [
            str(e.get("tool_name", "unknown"))
            for e in events
            if e.get("event") == "tool_call_completed"
        ]
        mirrored: dict[str, int] = {}
        for e in events:
            if e.get("event") == "tool_call_completed" and e.get("success") is False:
                name = str(e.get("tool_name", "unknown"))
                mirrored[name] = mirrored.get(name, 0) + 1
        for e in events:
            if e.get("event") != "tool_call_failed":
                continue
            name = str(e.get("tool_name", "unknown"))
            if mirrored.get(name, 0) > 0:
                mirrored[name] -= 1
            else:
                tool_names.append(name)

        if tool_names:
            summary_parts.append(
                f"**Tools Used**: {len(tool_names)} calls - {', '.join(sorted(set(tool_names)))}"
                " (duration: not available)"
            )

        tool_failures = _tool_failure_events(events)
        if tool_failures:
            failed_names = sorted({str(e.get("tool_name", "unknown")) for e in tool_failures})
            summary_parts.append(
                f"**Tool Failures**: {len(tool_failures)} failures - {', '.join(failed_names)}"
            )

        if errors:
            error_messages = [
                f"{e.get('event')} ({mark_truncated(str(e.get('error_type') or e.get('error') or 'no detail'), 120)})"
                for e in errors[:3]
            ]
            summary_parts.append(f"**Errors**: {len(errors)} errors - {'; '.join(error_messages)}")

        # Events named ``*_error`` are on the Errors line already.
        degraded = [
            note
            for note in _degradation_notes(events)
            if "error" not in note.split(" (")[0].lower()
        ]
        if degraded:
            summary_parts.append(
                f"**Degraded**: {len(degraded)} events - {'; '.join(degraded[:5])}"
            )

    # Add request-scoped metrics summary (ADR-0012)
    if metrics_summary:
        summary_parts.append("\n**System Performance (Request-Scoped)**:")
        summary_parts.append(f"- Duration: {metrics_summary.get('duration_seconds', 0):.1f}s")
        summary_parts.append(
            f"- Samples: {metrics_summary.get('samples_collected', 0)} metric snapshots"
        )

        if "cpu_avg" in metrics_summary:
            summary_parts.append(
                f"- CPU: avg={metrics_summary['cpu_avg']:.1f}%, "
                f"min={metrics_summary.get('cpu_min', 0):.1f}%, "
                f"max={metrics_summary.get('cpu_max', 0):.1f}%"
            )

        if "memory_avg" in metrics_summary:
            summary_parts.append(
                f"- Memory: avg={metrics_summary['memory_avg']:.1f}%, "
                f"min={metrics_summary.get('memory_min', 0):.1f}%, "
                f"max={metrics_summary.get('memory_max', 0):.1f}%"
            )

        if "gpu_avg" in metrics_summary:
            summary_parts.append(
                f"- GPU: avg={metrics_summary['gpu_avg']:.1f}%, "
                f"min={metrics_summary.get('gpu_min', 0):.1f}%, "
                f"max={metrics_summary.get('gpu_max', 0):.1f}%"
            )

        violations = metrics_summary.get("threshold_violations", [])
        if violations:
            summary_parts.append(f"- **Threshold Violations**: {', '.join(violations)}")

    return "\n".join(summary_parts)


def _parse_reflection_response(content: str, *, trace_id: str | None = None) -> dict[str, Any]:
    """Parse LLM reflection response.

    Args:
        content: LLM response content (should be JSON).
        trace_id: Originating request trace_id for log correlation (ADR-0074 §I3).

    Returns:
        Parsed reflection data dictionary.

    Raises:
        ValueError: If response cannot be parsed.
    """
    try:
        # Try to extract JSON from markdown code blocks
        if "```json" in content:
            content = content.split("```json")[1].split("```")[0].strip()
        elif "```" in content:
            content = content.split("```")[1].split("```")[0].strip()

        data = json.loads(content)
        return cast(dict[str, Any], data)
    except (json.JSONDecodeError, IndexError) as e:
        log.warning(
            "reflection_parse_failed",
            error=str(e),
            content=content[:200],
            trace_id=trace_id,
        )
        raise ValueError(f"Failed to parse reflection response: {e}") from e


def _create_basic_reflection_entry(
    user_message: str,
    trace_id: str,
    steps_count: int,
    final_state: str,
    reply_length: int,
    eval_mode: bool = False,
    had_errors: bool | None = None,
    telemetry_available: bool | None = None,
) -> CaptainLogEntry:
    """Create a basic reflection entry without LLM analysis (fallback).

    Args:
        user_message: The user's original message.
        trace_id: Trace ID for the task execution.
        steps_count: Number of orchestrator steps executed.
        final_state: Final task state.
        reply_length: Length of the agent's reply.
        eval_mode: True when the task originated from an eval run (FRE-523).
        had_errors: Whether the turn had a failure; ``None`` when unknown (FRE-1612).
        telemetry_available: Whether the turn had telemetry events (FRE-1612).

    Returns:
        Basic CaptainLogEntry.
    """
    title = f"Task: {user_message[:50]}" if len(user_message) > 50 else f"Task: {user_message}"

    return CaptainLogEntry(
        entry_id="",  # Will be generated by manager
        timestamp=datetime.now(timezone.utc),
        type=CaptainLogEntryType.REFLECTION,
        title=title,
        rationale=f"Completed task with {steps_count} steps. Trace ID: {trace_id}",
        proposed_change=None,
        supporting_metrics=[
            f"steps_count: {steps_count}",
            f"reply_length: {reply_length}",
            f"final_state: {final_state}",
        ],
        impact_assessment=None,
        status=CaptainLogStatus.AWAITING_APPROVAL,
        telemetry_refs=[TelemetryRef(trace_id=trace_id, metric_name=None, value=None)],
        eval_mode=eval_mode,
        had_errors=had_errors,
        telemetry_available=telemetry_available,
    )
