"""LLM-based reflection generation for Captain's Log.

One reflection is one structured call through ``LiteLLMClient`` on the ``captains_log`` role
(FRE-1938, which removed DSPy). The answer is a forced tool call validated against
:class:`~personal_agent.captains_log.reflection_output.ReflectionOutput`. A failed call or an
invalid answer gives a basic reflection built from the task metadata.

Based on:
- ADR-0010: Structured LLM outputs via Pydantic (status note: DSPy removed 2026-12-22)
- ADR-0014: Structured Metrics (deterministic extraction, no LLM for metrics)
"""

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, cast

from personal_agent.captains_log.corroboration import stamp_corroboration, suppresses_proposal
from personal_agent.captains_log.dedup import compute_proposal_fingerprint
from personal_agent.captains_log.metrics_extraction import (
    extract_metrics_from_summary,
    format_metrics_string,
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
from personal_agent.captains_log.reflection_output import (
    REFLECTION_SYSTEM_PROMPT,
    REFLECTION_TOOL_NAME,
    ReflectionInputs,
    ReflectionOutput,
    reflection_tool,
    reflection_tool_choice,
    render_reflection_prompt,
)
from personal_agent.captains_log.turn_evidence import mark_truncated
from personal_agent.config import settings
from personal_agent.llm_client import ModelRole
from personal_agent.llm_client.concurrency import InferencePriority
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.llm_client.forced_tool import can_force_tool
from personal_agent.sysgraph import SysgraphRepository, get_default_sysgraph_repo
from personal_agent.sysgraph.dedup import ReadBeforeEmitDecision, check_before_emit
from personal_agent.sysgraph.repository import ProposalRecord
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.metrics import get_trace_events
from personal_agent.telemetry.trace import SystemTraceContext

log = get_logger(__name__)

#: Output ceiling of one reflection call. Thinking counts toward it, so it is sized for the
#: local Qwen4 in its ``default`` mode (thinking on), not for the answer alone. FRE-1911
#: measured the longest reflection at 104 s.
_REFLECTION_MAX_TOKENS = 16384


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
    the factory unless the call site passes it (FRE-1911, as FRE-1907 did for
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

    Makes one structured call through ``LiteLLMClient`` on the ``captains_log`` role and falls
    back to a basic reflection when the call fails or its answer is invalid (FRE-1938).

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
        - One structured call; the cost gate, egress guard, tracing and retries are the client's
        - Fallback: basic reflection with task metadata only
        - Includes performance metrics for richer context (ADR-0012)
    """
    # Query telemetry for this trace. FRE-1034: Elasticsearch hot path (genuine async I/O,
    # parallelizes under concurrency), falling back to the thread-offloaded file path only if
    # ES is unreachable.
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

    effective_final_state = final_state or "UNKNOWN"

    # Resolve the configured model for Captain's Log (ADR-0031). One client serves a local and
    # a cloud binding alike: placement decides how it dispatches (ADR-0141 D1).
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

    try:
        log.info(
            "attempting_reflection",
            trace_id=trace_id,
            had_errors=had_errors,
            failure_path_enabled=settings.failure_path_reflection_enabled,
            component="reflection",
        )
        # Extract metrics deterministically (ADR-0014) - NO LLM INVOLVED
        string_metrics, structured_metrics = extract_metrics_from_summary(metrics_summary)

        # Prepend the iteration-limit signal to the telemetry summary so the model is nudged
        # to propose a raise of the global ceiling. The task type is context only: it does not
        # allocate capability (ADR-0142 D1, FRE-1394).
        if hit_iteration_limit:
            limit_note = (
                f"[ITERATION LIMIT HIT] task_type={task_type or 'unknown'} "
                f"used {iteration_count}/{max_iterations} iterations. "
                "Agent was forced to stop before completing analysis. "
                "Consider proposing a raise of the global tool-iteration ceiling "
                "(orchestrator_max_tool_iterations); there is no per-TaskType cap."
            )
            telemetry_summary = f"{limit_note}\n{telemetry_summary}"

        prompt = render_reflection_prompt(
            ReflectionInputs(
                user_message=mark_truncated(user_message, 400),
                steps_count=steps_count,
                final_state=effective_final_state,
                reply_length=reply_length,
                telemetry_summary=telemetry_summary,
                # Pre-formatted and deterministic: the model reads metrics, it does not write them.
                metrics_summary=format_metrics_string(string_metrics),
                failure_excerpt=failure_excerpt_json,
                had_errors=had_errors,
                prompt_manifest=prompt_manifest,
            )
        )

        # budget_role stays captains_log. The client reserves and settles the cost of a cloud
        # binding, applies the egress guard and the concurrency slot; a local binding is free.
        client = get_llm_client_for_key(
            _captains_log_role, budget_role="captains_log", mode=_captains_log_mode
        )
        # A deployment that refuses a forced choice gets ``auto`` with the same single tool
        # (FRE-1647). A reply with no tool call then goes to the same parse as any other.
        response = await client.respond(
            role=ModelRole.CAPTAINS_LOG,
            messages=[{"role": "user", "content": prompt}],
            system_prompt=REFLECTION_SYSTEM_PROMPT,
            tools=[reflection_tool()],
            tool_choice=reflection_tool_choice() if can_force_tool(client) else "auto",
            max_tokens=_REFLECTION_MAX_TOKENS,
            trace_ctx=SystemTraceContext.new("captains_log_reflection", session_id=session_id),
            priority=InferencePriority.BACKGROUND,
            priority_timeout=120.0,
        )
        output = _parse_reflection_output(response, trace_id=trace_id)

        entry = _entry_from_output(
            output,
            user_message=user_message,
            trace_id=trace_id,
            string_metrics=string_metrics,
            structured_metrics=structured_metrics,
            had_errors=had_errors,
        )
        log.info(
            "reflection_succeeded",
            trace_id=trace_id,
            has_proposal=entry.proposed_change is not None,
            metrics_count=len(entry.supporting_metrics),
            metrics_structured_count=len(entry.metrics_structured)
            if entry.metrics_structured
            else 0,
            deterministic_metrics=True,  # ADR-0014
            component="reflection",
        )

        # FRE-328 follow-up — capability-gap recognition during reflection.
        # session_id is required by the ≥2-distinct-sessions clustering threshold in
        # InsightsEngine.detect_missing_skill_patterns.
        missing_skill_names = parse_missing_skill_names(
            output.missing_skill_names, trace_id=trace_id
        )
        if missing_skill_names:
            log.info(
                "reflection_missing_skills_parsed",
                trace_id=trace_id,
                count=len(missing_skill_names),
                names=missing_skill_names,
                component="reflection",
            )
            emit_missing_skill_warnings(
                missing_skill_names, trace_id=trace_id, session_id=session_id
            )
        entry.eval_mode = eval_mode  # FRE-523 provenance
        entry.had_errors = recorded_had_errors
        entry.telemetry_available = telemetry_available
        # FRE-1340: persist the signal on the entry itself, not just the log warning above —
        # the warning is ephemeral and depends on InsightsEngine's clustering job running
        # before logs age out.
        entry.missing_skill_names = missing_skill_names
        await _apply_read_before_emit(entry, sysgraph_repo, trace_id=trace_id, eval_mode=eval_mode)
        return entry

    except Exception as e:
        # The call failed or its answer is invalid: a basic reflection from the task metadata.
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


_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def _parse_reflection_output(response: Mapping[str, Any], *, trace_id: str) -> ReflectionOutput:
    """Read the structured answer of a reflection call.

    The answer is the arguments of the reflection tool call. A model that answers in text
    anyway (a deployment that refused the forced choice) is read from its content as JSON,
    with one markdown fence removed. A reply that was cut off at the output ceiling is refused:
    its JSON is incomplete by construction.

    Args:
        response: The normalised reply of ``LiteLLMClient.respond``.
        trace_id: Trace ID for log correlation (ADR-0074 §I3).

    Returns:
        The validated answer.

    Raises:
        ValueError: The reply was truncated, empty, or does not validate.
    """
    if response.get("finish_reason") == "length":
        raise ValueError("reflection reply reached the output ceiling")

    payload = ""
    for call in response.get("tool_calls") or []:
        if call.get("name") == REFLECTION_TOOL_NAME and call.get("arguments"):
            payload = str(call["arguments"])
            break
    if not payload:
        payload = str(response.get("content") or "").strip()
        fenced = _FENCE_RE.match(payload)
        if fenced:
            payload = fenced.group(1)
    if not payload:
        raise ValueError("reflection reply holds no tool call and no content")
    try:
        return ReflectionOutput.model_validate_json(payload)
    except ValueError as e:  # pydantic's ValidationError is a ValueError
        log.warning(
            "reflection_parse_failed",
            error=str(e)[:200],
            trace_id=trace_id,
            component="reflection",
        )
        raise ValueError(f"Failed to parse reflection response: {e}") from e


def _parse_enum(enum_cls: type, raw: str) -> object | None:
    """Safely parse a model-produced string into an enum value.

    Args:
        enum_cls: The enum class.
        raw: The model's string.

    Returns:
        The member, or ``None`` when the string is empty or matches no member.
    """
    raw = raw.strip().lower()
    if not raw:
        return None
    try:
        return cast(object, enum_cls(raw))
    except ValueError:
        return None


def _entry_from_output(
    output: ReflectionOutput,
    *,
    user_message: str,
    trace_id: str,
    string_metrics: list[str],
    structured_metrics: Sequence[Any],
    had_errors: bool,
) -> CaptainLogEntry:
    """Build the stored reflection from the model's answer and the deterministic parts.

    Args:
        output: The validated answer.
        user_message: The user's original message (the title takes its first 50 characters).
        trace_id: Trace ID of the reflected task.
        string_metrics: Human-readable metrics, extracted without the model (ADR-0014).
        structured_metrics: Typed metrics, extracted without the model (ADR-0014).
        had_errors: Whether the trace held a failure; gates the failure-path fix.

    Returns:
        The entry, with ``entry_id`` empty (the manager assigns it).
    """
    proposed_change = None
    if output.proposed_change_what.strip():
        category = _parse_enum(ChangeCategory, output.proposed_change_category)
        scope = _parse_enum(ChangeScope, output.proposed_change_scope)
        fingerprint = None
        if category and scope:
            fingerprint = compute_proposal_fingerprint(
                cast(ChangeCategory, category),
                cast(ChangeScope, scope),
                output.proposed_change_what,
            )
        proposed_change = ProposedChange(
            what=output.proposed_change_what,
            why=output.proposed_change_why,
            how=output.proposed_change_how,
            category=cast(ChangeCategory | None, category),
            scope=cast(ChangeScope | None, scope),
            source=ProposalSource.REFLECTION,
            fingerprint=fingerprint,
            first_seen=datetime.now(timezone.utc),
        )

    # Phase 2: surgical fix suggestion (ADR-0056 §D6)
    fix_what = output.failure_path_fix_what.strip()
    fix_location = output.failure_path_fix_location.strip()
    potential_impl: list[str] | None = None
    if fix_what and had_errors:
        potential_impl = [fix_what]
        if fix_location:
            potential_impl.append(f"Location: {fix_location}")

    title = f"Task: {user_message[:50]}" if len(user_message) > 50 else f"Task: {user_message}"
    return CaptainLogEntry(
        entry_id="",  # Will be generated by manager
        timestamp=datetime.now(timezone.utc),
        type=CaptainLogEntryType.REFLECTION,
        status=CaptainLogStatus.AWAITING_APPROVAL,
        title=title,
        rationale=output.rationale or "No rationale",
        proposed_change=proposed_change,
        supporting_metrics=string_metrics,  # Deterministic extraction (ADR-0014)
        metrics_structured=list(structured_metrics) if structured_metrics else None,  # ADR-0014
        impact_assessment=output.impact_assessment.strip() or None,
        related_adrs=[],
        related_experiments=[],
        telemetry_refs=[TelemetryRef(trace_id=trace_id)] if trace_id else [],
        potential_implementation=potential_impl,
    )


_MISSING_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,79}$")
_MISSING_SKILL_MAX = 3


def parse_missing_skill_names(raw: str, trace_id: str = "") -> list[str]:
    """Parse the ``missing_skill_names`` field into a clean, capped list.

    Pure validation step: lowercases, dedupes (case-insensitively), rejects
    anything that doesn't match the kebab-case regex, and caps at
    ``_MISSING_SKILL_MAX`` names. It emits no warning event: the caller owns that, through
    ``emit_missing_skill_warnings``.

    Args:
        raw: The model's ``missing_skill_names`` answer (comma-separated names).
        trace_id: Trace ID, used only for debug logging on rejection.

    Returns:
        Deduped, validated list of kebab-case skill names (max ``_MISSING_SKILL_MAX``).
    """
    if not raw or not raw.strip():
        return []
    seen: set[str] = set()
    accepted: list[str] = []
    for token in raw.split(","):
        name = token.strip().lower()
        if not name or name in seen:
            continue
        if not _MISSING_SKILL_NAME_RE.match(name):
            log.debug(
                "missing_skill_name_rejected_by_validator",
                requested_name=name,
                trace_id=trace_id,
                component="reflection",
            )
            continue
        seen.add(name)
        accepted.append(name)
        if len(accepted) >= _MISSING_SKILL_MAX:
            break
    return accepted


def emit_missing_skill_warnings(
    names: list[str], trace_id: str, session_id: str | None = None
) -> None:
    """Emit one ``missing_skill_requested`` warning per name.

    The events land in agent-logs-* — the index
    ``InsightsEngine.detect_missing_skill_patterns`` aggregates over.

    Args:
        names: Validated names from ``parse_missing_skill_names``.
        trace_id: Trace ID of the reflection's source task.
        session_id: Session ID of the reflection's source task.  Required for
            the ≥2-distinct-sessions threshold in
            ``InsightsEngine.detect_missing_skill_patterns``.
    """
    for name in names:
        log.warning(
            "missing_skill_requested",
            trace_id=trace_id,
            session_id=session_id,
            requested_name=name,
            source="reflection",
            component="reflection",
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
