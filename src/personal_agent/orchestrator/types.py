"""Core types for the orchestrator.

This module defines the data structures used throughout the orchestrator:
- TaskState: State machine states
- ExecutionContext: Mutable state container passed through execution steps
- OrchestratorStep: Individual step metadata
- OrchestratorResult: Final result returned to UI
- RoutingDecision: Router decision types (HANDLE, DELEGATE)
- RoutingResult: Router decision output with format detection and parameters
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from personal_agent.captains_log.turn_evidence import (
    GroundingRecord,
    RecallCandidateRecord,
    TurnEvidence,
)
from personal_agent.geo.turn_place import TurnPlace
from personal_agent.governance.models import Mode
from personal_agent.grounding.enforcement_selection import EnforcementSelection
from personal_agent.grounding.source_registry import SourceRegistry
from personal_agent.llm_client import ModelRole
from personal_agent.observability.route_trace.types import (
    PlannerDecision,
    PlannerFailureReason,
    PlannerGateReason,
)
from personal_agent.orchestrator.loop_gate import ToolLoopGate
from personal_agent.request_gateway.memory_status import MemoryStatusReport
from personal_agent.request_gateway.types import GatewayOutput

if TYPE_CHECKING:
    from personal_agent.error_classification import ClassifiedError
    from personal_agent.fact_check.conversation_note import DecidedItem
    from personal_agent.orchestrator.channels import Channel
    from personal_agent.orchestrator.constraint_options import ConstraintDecision
    from personal_agent.orchestrator.expansion_types import ExpansionPlan, PhaseResult, SkipReason
    from personal_agent.orchestrator.session_history import RetainedCall, SentTurn
    from personal_agent.orchestrator.sub_agent_types import SubAgentResult
    from personal_agent.transport.turn_summary import TurnNote


@dataclass(frozen=True)
class MidTurnBatch:
    """The messages that the owner sent during a turn and that the turn took at a safe point.

    FRE-1997, stage 2. The service stores the messages in the conversation and marks them taken in
    one transaction, then hands the batch to the executor. The executor never imports the service.

    Attributes:
        ids: The ids of the queued messages in the batch, oldest first.
        text: The one user message of the batch: the texts joined by a blank line.
    """

    ids: tuple[str, ...]
    text: str


#: Takes the waiting messages that fit in ``headroom_tokens`` and stores them. ``None``: none taken.
MidTurnTake = Callable[[int], Awaitable[MidTurnBatch | None]]
#: Tells the client that the model call that held the batch has returned.
MidTurnConfirm = Callable[[MidTurnBatch], Awaitable[None]]


class TaskState(str, Enum):
    """State machine states for task execution."""

    INIT = "init"
    PLANNING = "planning"
    LLM_CALL = "llm_call"
    TOOL_EXECUTION = "tool_execution"
    SYNTHESIS = "synthesis"
    COMPLETED = "completed"
    FAILED = "failed"


class RoutingDecision(str, Enum):
    """Router decision types.

    Router is delegate-only; DELEGATE sends to STANDARD/REASONING/CODING.
    HANDLE retained for backward compatibility in RoutingResult.
    """

    HANDLE = "HANDLE"  # Legacy; router no longer answers directly
    DELEGATE = "DELEGATE"  # Delegate to specialized model


class HeuristicRoutingPlan(TypedDict):
    """Result of deterministic pre-router heuristic gate.

    Used to skip LLM router when confidence is high.
    """

    target_model: ModelRole
    confidence: float
    reason: str
    used_heuristics: bool


class RecommendedParams(TypedDict, total=False):
    """Recommended parameters from router for downstream model calls.

    Phase 2 enhancement: Router can recommend parameters based on
    detected output format and query complexity.

    Fields:
        max_tokens: Recommended maximum tokens for response.
        temperature: Recommended sampling temperature.
        timeout_multiplier: Multiplier for base timeout (1.0 = default).
    """

    max_tokens: int
    temperature: float
    timeout_multiplier: float


class RoutingResult(TypedDict, total=False):
    """Router decision output with format detection and parameters.

    This TypedDict contains the router model's decision about how to
    handle a query, including model selection and parameter recommendations.

    Fields:
        decision: HANDLE (router answers) or DELEGATE (use specialized model).
        target_model: If DELEGATE, which model to use (REASONING, CODING).
        confidence: Router's confidence in decision (0.0-1.0).
        reasoning_depth: Estimated complexity on 1-10 scale.

        # Output format detection (Phase 2)
        detected_format: Detected output format (summary, detailed, etc.).
        format_confidence: Confidence in format detection (0.0-1.0).
        format_keywords_matched: Keywords that triggered format detection.

        # Parameter recommendations (Phase 2)
        recommended_params: Recommended parameters for downstream call.

        # Direct response (if HANDLE)
        response: Router's direct response text (if decision=HANDLE).

        # Explanation
        reason: Brief explanation of routing decision.
    """

    # Required fields
    decision: RoutingDecision
    confidence: float
    reasoning_depth: int
    reason: str

    # Delegation fields (if decision=DELEGATE)
    target_model: ModelRole | None

    # Format detection (Phase 2)
    detected_format: str | None
    format_confidence: float | None
    format_keywords_matched: list[str] | None

    # Parameter recommendations (Phase 2)
    recommended_params: RecommendedParams | None

    # Direct response (if decision=HANDLE)
    response: str | None


@dataclass(frozen=True)
class ToolResultPin:
    """A verbatim ``read`` result held back from digestion (ADR-0085 §D4).

    The most-recent ``read`` of a file path is kept verbatim while a dependent
    ``write`` against that path may still be issued (the read→write hazard). The
    pin is released on a successful ``write`` to the path or after
    ``tool_result_digest_pin_ttl_turns`` rounds (abandonment).

    Attributes:
        path: The file path the pinned read targeted.
        round_pinned: ``tool_iteration_count`` when the pin was recorded.
    """

    path: str
    round_pinned: int


@dataclass(frozen=True)
class ConstraintResolutionRecord:
    """One resolved constraint pause within a turn (ADR-0142 D3/D4a, FRE-1391).

    ``ExecutionContext.constraint_resolutions`` holds one of these per pause, in the
    order they resolved — a list, because D4a permits several pauses in one turn and a
    scalar field would silently record only the last one.

    Attributes:
        constraint: Which constraint raised the pause.
        action_id: The resolved action identifier applied — a user choice, a timeout
            default, or the no-client safe default. A preference-bypassed decision never
            reaches this list: no pause occurred, so there is nothing to record here.
    """

    constraint: str
    action_id: str


@dataclass(frozen=True)
class PlannerInputChars:
    """Characters of each input the planner received (ADR-0154 D1/D6).

    Attributes:
        system: Length of the planner system prompt.
        history: Length of the rendered conversation history.
        digest: Length of the memory digest.
        message: Length of the user message.
    """

    system: int
    history: int
    digest: int
    message: int


@dataclass(frozen=True)
class PlannerRunRecord:
    """What one planner run decided and what it cost (ADR-0154 D6, FRE-1512).

    ``ExecutionContext.planner_run`` holds one of these when the planner ran; the
    route-trace assembler copies it onto the row. ``None`` on the context means the
    planner did not run.

    Attributes:
        decision: ``declined``, ``expanded`` or ``failed``.
        failure_reason: Why the run failed; set only when ``decision == "failed"``.
        deployment: Deployment key of the planner call.
        mode: Catalog mode of the planner call.
        reasoning_chars: Reasoning characters the response carried.
        duration_ms: Wall clock of the planner call.
        prompt_tokens: The engine's prompt-token count.
        completion_tokens: The engine's completion-token count.
        input_chars: Characters of each planner input; set on every attempt.
        is_fallback: Whether the failed run went on to the fallback planner, whose plan
            then dispatched workers. Only possible off ``planner_asked`` (ADR-0154 D2).
    """

    decision: PlannerDecision
    failure_reason: PlannerFailureReason | None = None
    deployment: str | None = None
    mode: str | None = None
    reasoning_chars: int | None = None
    duration_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    input_chars: PlannerInputChars | None = None
    is_fallback: bool = False


@dataclass(frozen=True)
class AttachmentRef:
    """Structured reference to a completed upload (FRE-661 / ADR-0101 §2, §8a).

    Carried on ``ExecutionContext.attachments``, separate from ``ctx.user_message``,
    so attachment metadata never pollutes the clean task text that Captain's Log
    and entity extraction read (AC-5).

    Attributes:
        artifact_id: Postgres ``artifacts.id`` of the completed upload.
        content_type: MIME type of the upload.
        title: Display filename.
        r2_key: Object key for the credentialed ``store.get(r2_key)`` byte fetch (§3).
        requested_pages: Optional 1-indexed page numbers to force-select for a
            Tier-2 PDF, bypassing salience auto-selection (ADR-0102 §4 /
            FRE-685). A resolution directive, not upload metadata — set only
            when re-resolving an already-stored document for a continuation
            request (the offered-and-honored follow-up for pages dropped by
            the per-turn page budget). ``None`` for a normal upload.
    """

    artifact_id: str
    content_type: str
    title: str
    r2_key: str
    requested_pages: tuple[int, ...] | None = None


@dataclass(frozen=True)
class PendingCloudAttachmentConfirmation:
    """Short-lived pending confirmation state for cloud-vision cost gate re-injection (FRE-749 / ADR-0101 §8b).

    When the pre-flight cost gate pauses due to image cost exceeding the threshold,
    this record carries the already-resolved attachment refs and cloud-vision model
    key across turns. On the next turn, if the user's message is an affirmative
    confirmation, the attachments are re-injected into the new ExecutionContext and
    proceed to cloud-vision call; otherwise, the pending state is dropped.

    Attributes:
        attachments: Tuple of AttachmentRef from the paused turn (immutable).
        cloud_vision_model_key: Model key to route cloud vision to (from _resolve_vision_routing_key).
        estimate_usd: Pre-flight cost estimate disclosed to user.
        created_at: Unix timestamp when the gate paused.
        ttl_seconds: Seconds before this pending state expires.
        original_trace_id: Trace ID of the paused turn (for telemetry correlation).
    """

    attachments: tuple[AttachmentRef, ...]
    cloud_vision_model_key: str
    estimate_usd: float
    created_at: float  # Unix timestamp
    ttl_seconds: int
    original_trace_id: str


@dataclass(frozen=True)
class DocumentContinuationOffer:
    """Facts needed to offer/serve a continuation for one budget-dropped PDF (ADR-0102 §4, FRE-685).

    Emitted by ``document_resolution.resolve_documents`` whenever a Tier-2
    document has pages the per-turn page budget did not include — either the
    initial auto-selection or a further-truncated continuation request.
    Carries no session/turn identity; the caller (``executor.py``) wraps this
    into the durable ``PendingDocumentContinuation`` record.

    Attributes:
        artifact_id: Postgres ``artifacts.id`` of the document.
        content_type: MIME type (``application/pdf`` for this record).
        title: Display filename, echoed in disclosures.
        r2_key: Object key for the credentialed ``store.get(r2_key)`` re-fetch.
        dropped_pages: 1-indexed page numbers not included this turn.
    """

    artifact_id: str
    content_type: str
    title: str
    r2_key: str
    dropped_pages: tuple[int, ...]


@dataclass(frozen=True)
class PendingDocumentContinuation:
    """Durable session state offering to deliver previously budget-dropped PDF pages (ADR-0102 §4, FRE-685).

    Saved when ``resolve_documents`` drops Tier-2 pages under the per-turn
    page budget (the disclose-and-offer-to-continue behaviour). Holds every
    offer from the offering turn, not just one — a turn can have more than
    one over-budget document sharing the same page budget. On a later turn,
    if the user's message names a page range (or a broad affirmative), the
    matching artifact(s) are re-resolved with ``AttachmentRef.requested_pages``
    set to exactly the requested/dropped intersection — no re-upload needed,
    since the artifact is already in R2 under ``r2_key``.

    Attributes:
        offers: One offer per over-budget document from the turn that made it.
        created_at: Unix timestamp when the offer(s) were saved.
        ttl_seconds: Seconds before this pending state expires.
        original_trace_id: Trace ID of the turn that made the offer.
    """

    offers: tuple[DocumentContinuationOffer, ...]
    created_at: float  # Unix timestamp
    ttl_seconds: int
    original_trace_id: str


def _current_effort_level() -> str | None:
    """Return the turn's Seshat effort level, or ``None`` outside a chat turn (ADR-0157 D8)."""
    from personal_agent.config.seshat_effort import get_current_effort  # noqa: PLC0415

    spec = get_current_effort()
    return spec.level if spec is not None else None


@dataclass
class ExecutionContext:
    """Mutable state container passed through execution steps.

    This dataclass holds all state that flows through the orchestrator's
    state machine. It is intentionally mutable to allow step functions to
    update state as execution progresses.

    Attributes:
        session_id: Unique identifier for the session.
        trace_id: Unique identifier for this task's trace (for telemetry).
        user_message: The user's input message.
        mode: Current operational mode from governance.
        channel: Communication channel (CHAT, CODE_TASK, SYSTEM_HEALTH).
        messages: OpenAI-style chat history (system, user, assistant, tool).
        current_plan: Optional execution plan (for future planning features).
        tool_results: List of tool execution results.
        final_reply: The final response text to return to user.
        error: Exception if task failed, None otherwise.
        steps: List of OrchestratorStep records for observability.
        state: Current state in the state machine.

    # Routing state (Day 11.5)
    selected_model_role: Model role selected by router (if delegated).
    routing_history: History of routing decisions for this task.

    # Request monitoring (ADR-0012)
    metrics_summary: Aggregated system metrics summary from RequestMonitor.
    """

    session_id: str
    trace_id: str
    user_message: str
    mode: Mode
    channel: "Channel"  # Forward reference, defined in channels.py
    messages: list[dict[str, Any]] = field(default_factory=list)
    current_plan: dict[str, Any] | None = None
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    final_reply: str | None = None
    error: Exception | None = None
    classified_error: ClassifiedError | None = None
    steps: list["OrchestratorStep"] = field(default_factory=list)
    state: TaskState = TaskState.INIT
    metrics_summary: dict[str, Any] | None = None  # ADR-0012: Request-scoped metrics

    # Routing state (Day 11.5)
    selected_model_role: ModelRole | None = None
    routing_history: list[RoutingResult] = field(default_factory=list)

    # LLM response tracking (for stateful /v1/responses API)
    last_response_id: str | None = None

    # Tool loop governance (per-request)
    tool_iteration_count: int = 0
    loop_gate: ToolLoopGate = field(default_factory=ToolLoopGate)
    # FRE-973: monotonic timestamp marking turn start, for the wall-clock deadline
    # enforced in step_llm_call (a runaway turn is bounded by elapsed time, not just
    # tool-call count). Stamped at construction — in production this happens
    # immediately before execute_task_safe is invoked (orchestrator.py).
    turn_started_monotonic: float = field(default_factory=time.monotonic)
    # FRE-1298: request-ingress instant for the current-date/time prompt block.
    # Stamped once here — like turn_started_monotonic above — and reused verbatim
    # for every model call in the turn (a tool loop calls step_llm_call repeatedly
    # against this same ctx); rendering from this field rather than re-reading the
    # wall clock per call is what keeps the value identical across those calls.
    turn_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # FRE-1883: where this turn takes place (time zone, town, position), built once at the
    # same ingress from the request and rendered into every model call of the turn, and
    # into every sub-agent's task message. The default is the unknown place in the fallback
    # zone, so a caller without a request (CLI, warm-up) renders no invented place.
    turn_place: TurnPlace = field(default_factory=TurnPlace)
    # Set True when the iteration limit fires so step_llm_call performs a no-tool synthesis pass
    force_synthesis_from_limit: bool = False
    # FRE-973/FRE-1375: set by _stop_turn_for_deadline / _stop_turn_for_cancel. Tells
    # step_synthesis to skip grounding verification/retry — an early-stopped reply is
    # a salvage of gathered results, not a generated claim, and enforcement's retry
    # path (back to TaskState.LLM_CALL) would otherwise issue exactly the extra model
    # call a deadline stop or a user Stop must never produce.
    turn_stopped_early: bool = False
    # FRE-1676: length stops inside a tool call that this turn has already answered with a note
    # (_finalize_llm_call_success). The first such stop returns to the model once. A second one
    # ends the turn as FRE-1562 does.
    length_stop_retries: int = 0
    # FRE-1801: replies that held only a tool call as unreadable text and that this turn has
    # already answered with a note. A separate counter from length_stop_retries: the two faults
    # are independent. The first such reply returns to the model once. A second one fails the turn.
    broken_tool_call_retries: int = 0
    # FRE-1801: set when the one return to the model after a broken reply must be a forced last
    # answer again, because the broken reply was one. step_llm_call reads it once. It withdraws the
    # tools as force_synthesis_from_limit does, but it adds no limit message: that one stands once.
    force_synthesis_retry: bool = False
    # FRE-1801: the reply of this turn that step_synthesis held back when it ordered a grounding
    # cite-only retry (it sets final_reply to None for the retry). A broken retry restores exactly
    # this reply. History cannot say which message it was: a reply from the reasoning channel
    # has empty content there, and earlier turns of the session sit in the same list.
    reply_before_cite_retry: str | None = None
    # FRE-1953: the note that the accepted tool-call reply of the call in flight became
    # (``_finalize_llm_call_success`` sets it, and its wrapper hands it to the answer stream and
    # clears it). ``None`` between calls and for a reply that is no note.
    pending_note: TurnNote | None = None
    # ADR-0076: extra iterations granted when the user picks "Continue" at a
    # tool_iteration_limit constraint pause. Added on top of the resolved max.
    tool_iteration_bonus: int = 0
    # ADR-0142 (FRE-1391): the post-grant ceiling _resolve_max_iterations last computed
    # for this turn, stamped on every call so the last stamp before turn end reflects
    # any bonus granted mid-turn. Populated whenever that resolver ran at least once —
    # including a tool-free turn, since the resolver also backs the Captain's Log
    # reflection-cadence check — so None only means it never ran at all this turn.
    effective_tool_iteration_ceiling: int | None = None
    # ADR-0142 (FRE-1391): one entry per constraint pause this turn raised, in the order
    # they resolved. See ConstraintResolutionRecord for why this is a list, not a scalar.
    constraint_resolutions: list[ConstraintResolutionRecord] = field(default_factory=list)
    # ADR-0142 (FRE-1391): pause accounting the future D4a credited-pause bound will read.
    # Both start at an explicit zero rather than None, so a quiet turn's row can be told
    # apart from one where the accounting never ran.
    credited_pause_seconds: float = 0.0
    pause_count: int = 0
    # ADR-0142 D3 (FRE-1393): the spend_threshold pause fires at most once per turn —
    # this is the gate. Set the instant the turn decides to raise it, before awaiting
    # the pause, so the crossing is recorded as a one-time event regardless of how
    # the pause itself resolves (continue, decline, timeout, or lifetime-cap preempt).
    spend_pause_raised: bool = False
    # ADR-0076: accumulated LLM spend for this turn (USD), surfaced live via the
    # turn_status STATE_DELTA so the user sees cost as it accrues.
    turn_cost_usd: float = 0.0
    # FRE-1326: the real, provider-reported input-token count from the most recently
    # completed primary model call this turn (step_llm_call sets this from
    # response["usage"]["prompt_tokens"] when positive). Sticky across tool-loop
    # iterations within a turn; _report_turn_progress prefers this over the pre-call
    # estimate once a call has resolved with real usage.
    last_prompt_tokens: int = 0
    # FRE-1863: what the last primary call carried beyond ``estimate_messages_tokens`` of its
    # messages: the system prompt, the tool definitions and the estimator's own error. Set from
    # the call's real ``prompt_tokens``; the within-turn compaction gate adds it to the estimate
    # of the current messages, so it stays right after the list is compacted. 0 before the
    # turn's first call.
    prompt_overhead_tokens: int = 0
    # FRE-1990: the calls of this turn whose results a later turn may read, one list for each
    # assistant message. Filled only when ``conversation_keep_tool_results`` is on. The service
    # stores them after the turn.
    turn_tool_rounds: list[list[RetainedCall]] = field(default_factory=list)
    # FRE-1990: ``(trace_id, call_id)`` of each replayed result that this turn replaced by a stub
    # before the compressor ran. The service stores the mark.
    evicted_results: list[tuple[str, str]] = field(default_factory=list)
    # FRE-1990: True once a compaction or a trim rewrote the messages of this turn. The turn is
    # then not stored as it was sent.
    turn_rewritten: bool = False
    # FRE-1990: the ids of the tool results that carry a note of the harness. The store does not
    # keep such a result as sent.
    noted_call_ids: set[str] = field(default_factory=set)
    # FRE-1990: what the last request sent, read before the citation markers were removed from
    # the assistant messages. ``sent_turn_taken`` tells that the read happened.
    sent_turn: SentTurn | None = None
    sent_turn_taken: bool = False
    # FRE-1990: pieces of earlier results that the service found for this turn's question, as the
    # text of the earlier_results tool result. None when the search is off or found nothing.
    retrieved_pieces: str | None = None
    # FRE-1997 (stage 2): how this turn takes a message that the owner sends while it runs. The
    # service sets both; a turn without them (the warm-up, the CLI, a probe) takes nothing, and a
    # helper loop has no context of this kind.
    midturn_take: MidTurnTake | None = None
    midturn_confirm: MidTurnConfirm | None = None
    # Set by ``step_tool_execution`` at its normal exit only, read and cleared at the start of
    # ``step_llm_call``. A retry or a forced answer never sees a stale mark.
    midturn_safe_point: bool = False
    # The texts that the turn took, oldest first. The capture, the memory extraction and the source
    # check read them as words of the owner; the compaction keeps them word for word.
    midturn_texts: list[str] = field(default_factory=list)
    # The batch that the last call held, until that call returns.
    midturn_unread: MidTurnBatch | None = None
    # FRE-1863: set when a within-turn compaction left the prompt at or over the trigger and the
    # turn was sent to its answer. The gate then does not compact again on the answering call.
    compaction_gave_up: bool = False
    # FRE-1863: set with ``compaction_gave_up``. The next call is a tool-less answer, and its
    # prompt says the working context is full. It is not the "tool call limit" message
    # (``force_synthesis_from_limit``), which would tell the owner a false reason.
    force_synthesis_from_context: bool = False
    # FRE-1863: a compaction ran without a summary (the compressor was down) and the prompt is
    # still under the model's hard window. The turn goes on with its tools. The gate does not try
    # again until the prompt reaches that window, so a compressor outage does not cost one failed
    # call per round.
    compaction_degraded: bool = False
    # FRE-1863: the index in ``messages`` of the user's request of this turn. Set once, before the
    # turn's first model call (``_mark_turn_request``) and on a HYBRID turn before the worker
    # reports are appended, and moved when a compaction rewrites the list. The harness adds
    # user-role messages after the request (the HYBRID synthesis instruction, the broken-tool-call
    # note, the forced-synthesis prompt), so "the last user message" is not the request.
    turn_request_index: int | None = None

    # Memory enrichment (Phase 2.2)
    memory_context: list[dict[str, Any]] | None = None  # Retrieved conversations for context
    # ADR-0148 D1/D2 (FRE-1478): what the model may honestly conclude about recalled
    # memory, threaded from the gateway path (`gw.context.memory_status`) and updated
    # once the renderer reports its own drops. Defaults to the weaker claim — a turn
    # that never sets this (a legacy in-executor path, or none at all) composes
    # UNAVAILABLE rather than absence (D3), never a status read off the item count.
    memory_status: MemoryStatusReport = field(default_factory=MemoryStatusReport)
    # ADR-0125 D3 item 5 (FRE-1004): everything recall offered this turn, captured
    # before budget trimming so a dropped item stays nameable; and the turn's evidence
    # record, built once at the admission point and read by TaskCapture.
    recall_candidates: tuple["RecallCandidateRecord", ...] = ()
    turn_evidence: "TurnEvidence | None" = None
    # ADR-0138 D2/D3(a) (FRE-1280): the sources this turn retrieved, each with the stable
    # identifier a citation resolves against. Turn-scoped by construction — one registry
    # per context — so "present in *this* turn's source set" is a property of the object.
    # None on paths that never enter execute_task (sub-agents); every registration helper
    # no-ops rather than raising. FRE-1282 consumes it in step_synthesis: the inline D3
    # checks resolve against it, and D4 blocks, retries or refuses on the result.
    source_registry: "SourceRegistry | None" = None

    # ADR-0138 D4 (FRE-1282). Generation attempts this turn has made under the grounding
    # contract, counting from 1 at the first verification. Its own counter, deliberately
    # separate from tool_iteration_count: a grounding retry is a *generation* attempt, and
    # folding it into the tool-loop bound would let a turn that used its tool budget
    # legitimately lose its one chance to fix an unsourced claim.
    grounding_attempts: int = 0

    # Set when D4 orders the cite-only retry (ADR-0151 D3). step_llm_call reads it to pin
    # tool_choice="none" on the retry request and to drop any tool call in its response.
    # Cleared as it is consumed.
    grounding_retry_pending: bool = False

    # Extra tool iterations added to the ceiling in _resolve_max_iterations on the same
    # footing as ADR-0076's user-granted bonus (FRE-1282). Since ADR-0151 D3 and D5
    # (FRE-1509) nothing adds to it: the retry cannot call a tool and pre-generation
    # forcing is withdrawn, so it stays 0.
    grounding_retrieval_grant: int = 0

    # ADR-0138 D3(d) (FRE-1286). Inline entailment judge calls this turn has spent,
    # accumulated ACROSS D4 attempts. The cap is cumulative for the same reason
    # grounding_attempts is its own counter: a per-pass bound bounds nothing when the pass
    # may run again, so a turn that retries would pay the cap once per generation.
    grounding_entailment_checks: int = 0
    # FRE-1508: the partial-miss class's own cumulative count, so neither class can spend
    # the other's cap across D4 attempts.
    grounding_partial_miss_checks: int = 0

    # ADR-0138's output side of the ADR-0125 evidence contract, attached for the capture.
    grounding_record: "GroundingRecord | None" = None

    # FRE-1325. The reader-facing line for a delivered reply with unsourced assertions, set
    # by step_synthesis and appended to the outgoing reply only by execute_task_safe — after
    # the capture is written — so memory consolidation never ingests it as model output.
    grounding_disclosure: str | None = None

    # ADR-0138 D5 (FRE-1285). The enforcement level this turn runs under, chosen ONCE
    # before the first generation and then held. Not re-decided per tool-loop pass: the
    # level is a statement about how this turn was generated, and a turn that started
    # heavy did have its retrieval forced whatever a later pass would have chosen. Its
    # presence is also the once-per-turn guard.
    grounding_enforcement: "EnforcementSelection | None" = None

    # ADR-0138 D5 (FRE-1284). The catalog deployment key that actually served this turn's
    # generation, stamped by step_llm_call with the key it really used. Recorded rather
    # than re-derived at finalize for two reasons: the role name is not the model (an
    # attachment-routed turn resolves to a different deployment, and crediting one model's
    # compliance to another is how a promotion gets bought with someone else's turns), and
    # re-running the attachment routing can raise, which a metric write must never do.
    answering_model_key: str | None = None

    # ADR-0129 D3 (FRE-1067): set by step_tool_execution just before it returns,
    # reset to 0 at its own entry — the driver loop's step-span closure reads
    # this back as the step span's "tool_count" attribute once the step
    # function returns something other than TOOL_EXECUTION. Not a durable
    # count; a single-use handoff channel for the step currently in flight.
    last_tool_execution_count: int = 0

    # Gateway output (Cognitive Architecture Redesign v2)
    gateway_output: GatewayOutput | None = None  # From request_gateway pipeline

    eval_mode: bool = False  # True when request came from an eval/benchmark harness channel
    # FRE-674: the value of the conversation ('private' or 'group'), read from its session row.
    # The capture carries it to the consolidator. A missing value is private.
    session_visibility: str = "private"
    # FRE-2015: the turn-context block of the outline of this conversation; "" when it has none.
    outline_block: str = ""
    # FRE-2016: the items of the facts check that the person decided in this conversation, read once per
    # turn. Empty with the check off, on a probe turn, for a conversation without a record and on a
    # failed read. The note of the turn is derived from them and from the messages in view.
    fact_decisions: tuple[DecidedItem, ...] = ()
    # FRE-1886: True when the verified identity is the automated test identity. A probe turn
    # writes no capture, no reflection and no location, and holds the probe tool allow-list.
    probe_turn: bool = False

    # FRE-229: owning user UUID — passed from the authenticated request for TaskCapture
    user_id: UUID | None = None
    # FRE-673: whether the request carries a verified identity (CF Access). Threaded into
    # memory-recall visibility scoping so 'group'-visibility memory is revealed (FRE-229).
    authenticated: bool = False
    # FRE-213: user email + display name for the operator stanza (ADR-0052)
    user_email: str | None = None
    user_display_name: str | None = None
    # Rendered operator stanza populated in step_init; injected into system prompt in step_llm_call.
    operator_stanza: str = ""
    # FRE-1150: the name that stanza asserts, carried alongside it so the turn's capture
    # records the asserted identity from the same resolution the prompt used — never a
    # second source that could disagree with what the model was actually told.
    operator_name: str = ""
    # FRE-1150: the stanza's identity claim + authority rule without the profile detail
    # block. Recorded on the capture so the mechanism is auditable without persisting the
    # user's location, pronouns, role or languages into a text-indexed telemetry store.
    operator_assertion: str = ""
    # FRE-1566: the :Person profile facts (location, pronouns, role, languages). Graph
    # content is untrusted (ADR-0140 T2), so step_llm_call prepends this to the memory
    # section, which reaches the model as the memory_recall tool result — never the system
    # prompt the stanza sits in.
    operator_profile: str = ""

    # --- Expansion controller state (Slice 3, ADR-0036) ---
    expansion_strategy: str | None = None
    expansion_constraints: dict[str, Any] | None = None
    sub_agent_results: list["SubAgentResult"] | None = None
    # ADR-0151 D1 (FRE-1507): workers handed to run_sub_agent this turn, returned or
    # raised. Not len(sub_agent_results): a worker that raised is dropped from that list,
    # and a turn whose workers all raised would read as "no sub-agent ran".
    sub_agents_dispatched: int = 0
    expansion_plan: "ExpansionPlan | None" = None
    expansion_phase_results: list["PhaseResult"] = field(default_factory=list)
    # FRE-1397: plan task names never dispatched because the turn's remaining
    # budget was already exhausted when their turn came up in the serialized
    # fan-out — read by the turn-deadline fallback so it never reports "no
    # results gathered" while sub-agent work sits uncounted.
    expansion_skipped_tasks: list[str] = field(default_factory=list)
    # FRE-1501: why ``expansion_skipped_tasks`` were not dispatched, or ``None``
    # when nothing was skipped.
    expansion_skip_reason: "SkipReason | None" = None

    # --- ADR-0156 D2 (FRE-1577) ---
    # Skills whose body read_skill returned in this turn: the read_skill dedup key, and the
    # route trace's skills_loaded. A context serves one request, so this is per turn.
    loaded_skills: set[str] = field(default_factory=set)
    # Tool-call ids of this turn's read_skill results. The mid-turn trims and the hard
    # compression keep these results verbatim (ADR-0156 D2.4).
    skill_call_ids: set[str] = field(default_factory=set)
    # ADR-0156 A5.4 (FRE-1595): the skill-provided tools that this session revealed. step_init
    # loads it from sessions.revealed_tools once per turn; a read_skill in this turn adds to it.
    # The primary lists and runs a skill-provided tool only when it is in this set.
    revealed_tools: set[str] = field(default_factory=set)

    # --- FRE-1529: one volatile fence per turn ---
    # Set True once this request's <turn_context> block is in ctx.messages. Later
    # step_llm_call rounds then neither re-select skill bodies nor inline again, so a
    # mid-turn user-role message (tool-budget warning, forced synthesis, cite-only
    # retry) never receives a second copy. Valid because a context serves one request.
    turn_context_inlined: bool = False
    # FRE-1360: the tool-call id of this turn's recalled-memory exchange, set when the
    # exchange is appended. The evidence record anchors memory admission on it.
    memory_result_call_id: str | None = None

    # --- ADR-0081 §D3 cache-aware compaction (FRE-434) ---
    # Bounded salient highlights produced by the most recent frozen reset; ride
    # the current turn's volatile block (regenerated on reset, never frozen).
    salient_highlights: str = ""

    # --- ADR-0085 §D4 intra-turn tool-result digest pinning (FRE-475) ---
    # Reads held verbatim pending a dependent write, keyed by tool_call_id.
    tool_result_pins: dict[str, ToolResultPin] = field(default_factory=dict)

    # --- ADR-0088 execution-topology observability seam (FRE-513) ---
    # Resolved execution-topology label for this turn (primary / hybrid_fanout /
    # decompose / delegate). Set once by observe_topology on seam enter; read by the
    # route-trace assembler and carried on stream:turn.observed events.
    topology: str | None = None

    # --- ADR-0154 D6 (FRE-1512): what the route-trace row records about the planner ---
    # ``expansion_budget`` is the budget the app computed for this turn. It is carried
    # here because ``gateway_output`` is ``None`` when the gateway pipeline failed, and
    # D6 records the budget on every turn. ``planner_run`` is ``None`` until a planner
    # run finishes (use ``record_planner_outcome``). ``planner_gate_reason`` is copied
    # from the gateway's decomposition (FRE-1515). ``conversation_history_chars`` is stamped once,
    # on the four register types, before any expansion decision. ``synthesis_appended``
    # is set when a synthesis message is added to ``messages``.
    expansion_budget: int | None = None
    planner_run: PlannerRunRecord | None = None
    planner_gate_reason: PlannerGateReason | None = None
    conversation_history_chars: int | None = None
    synthesis_appended: bool = False

    # --- ADR-0157 D8 (FRE-1622): what the route-trace row records about the level ---
    # ``seshat_effort`` is the turn's Seshat effort level, read once when the context is
    # built (the chat path sets the spec before it builds the context); ``None`` outside a
    # chat turn. ``primary_mode`` is the catalog mode the answering deployment's client
    # requested, stamped on every primary pass (the last pass wins, as
    # ``answering_model_key`` does).
    seshat_effort: str | None = field(default_factory=_current_effort_level)
    primary_mode: str | None = None

    # --- FRE-661 / ADR-0101 §2 structured attachment carrier ---
    # Kept separate from user_message so Captain's Log + entity extraction never
    # see attachment metadata (AC-5). Immutable tuple to prevent caller-side
    # mutation of the list passed at the handle_user_request seam.
    attachments: tuple[AttachmentRef, ...] = ()

    # --- FRE-666 / ADR-0101 §6 guardrail disclosure ---
    # User-facing strings describing any downscale/drop a guardrail applied while
    # resolving this turn's raster attachments. Appended to ctx.final_reply by
    # step_synthesis so the disclosure reaches the user (never silent).
    attachment_disclosures: list[str] = field(default_factory=list)

    # --- FRE-691 / ADR-0101 §8b cloud-attachment cost confirmation ---
    # Set True once the user has confirmed (or the turn is under the cost
    # threshold) so a turn that re-enters LLM_CALL (tool iterations, hybrid
    # synthesis) with the images still in context is not re-prompted. The gate
    # is per-turn: one confirmation authorises the turn's cloud-vision usage,
    # while the per-call ADR-0065 reservation still caps every call.
    attachment_cost_confirmed: bool = False

    # --- FRE-684 / ADR-0102 T4 document-driven routing ---
    # Set during turn-assembly iff a PDF attachment actually classified Tier 2
    # (vision) and a capability/routing decision was made for it. ``None``
    # means no document forced a routing decision this turn (either no PDF
    # attachment, or every PDF resolved via Tier 1 text — ADR-0102 §1: Tier 1
    # must work on any model, so it never sets this). When set, both
    # ``_maybe_confirm_attachment_cost`` and ``step_llm_call`` use this key
    # instead of independently recomputing image-only vision routing, so a
    # document-driven escalation doesn't leave the image cost-gate checking a
    # stale (pre-escalation) model key.
    document_effective_model_key: str | None = None

    # --- ADR-0122 §2/§4 (T5/FRE-930) per-build artifact-builder selection ---
    # Turn-scoped resolution of the artifact-builder DecisionCard, raised at turn
    # start in ``step_init`` off the ``artifact_build_intent`` signal (FRE-929) —
    # before the first LLM call, never at the build boundary (which raised it ~117 s
    # late, the AC-7 failure). ``None`` until the turn-start ask runs; a card pick, a
    # silent stored preference, or a safe default on timeout/no-socket all populate
    # it. Authoritative turn-scoped state (AC-10a); the value is mirrored onto an
    # async ``ContextVar`` (``constraint_options.set_artifact_builder_resolution``) to
    # reach ``artifact_draft``, which receives only a ``TraceContext``.
    artifact_builder_resolution: "ConstraintDecision | None" = None

    # --- ADR-0122 §5 (T6/FRE-931) — the planning step is told the budget ---
    # Turn-scoped guidance naming the resolved builder's effective output-token
    # budget and context window, computed alongside ``artifact_builder_resolution``
    # in ``_maybe_resolve_artifact_builder``. ``step_llm_call`` appends it to the
    # VOLATILE tail of the system prompt (never the STATIC/SEMI-STATIC prefix, so it
    # never enters ``static_prefix_hash`` — ADR-0081 §D1) so the primary scopes the
    # ``artifact_draft`` plan to what the builder can actually emit, rather than
    # discovering the ceiling by overrunning it mid-generation (the FRE-478 class).
    # ``None`` when no turn-start ask ran (no ``artifact_build_intent`` signal).
    artifact_builder_planning_note: str | None = None

    # --- ADR-0149 D4 (FRE-1484, amended 2026-09-11) — the deterministic trailer ---
    # Set in ``step_init`` whenever a synthesis call is about to run over a
    # fan-out with any incomplete task (``_fanout_trailer_tasks``) — a broader
    # trigger than the pause's, and independent of it: it fires whether or not
    # a pause fired, and even when nothing paused at all (a worker that
    # stopped at its cap or reserve with a good ``synthesized`` report still
    # gets a trailer, since its task is incomplete even though its landing did
    # not fail). ``step_synthesis`` appends it to ``ctx.final_reply`` and, when
    # an assistant message exists to carry it (the normal case — including a
    # grounding-enforced replacement of ``final_reply``, which the sync
    # accounts for), to that message in ``ctx.messages`` too, so the persisted
    # history equals the wire form (ADR-0081) unlike a disclosure. A turn
    # salvaged by ``_stop_turn_for_deadline``/``_lifetime_cap``/``_cancel``
    # never appends an assistant message at all (trailer or not), so on that
    # exit the wire reply still carries the trailer but persisted history does
    # not — consistent with every other salvaged reply, not a regression this
    # field introduces. A synthesis-call exception (``step_llm_call`` →
    # ``TaskState.FAILED``) never reaches ``step_synthesis``, so the trailer is
    # not applied at all — there is no synthesized answer for it to caveat.
    # Cleared by ``step_synthesis`` once consumed, or left set (and simply
    # unused) on every path that never reaches it. ``None`` when every
    # dispatched task completed, or the decision was ``stop_and_show`` (which
    # appends its own assistant message directly in ``step_init`` and makes no
    # synthesis call for a trailer to attach to).
    fanout_trailer: str | None = None


def record_planner_outcome(ctx: ExecutionContext, run: PlannerRunRecord) -> None:
    """Store a planner run on the context and clear the expansion label it voids.

    A planner that declined or failed returned the turn to the tool loop, so the
    expansion strategy the gateway set is not what the turn did (ADR-0154 D6,
    ADR-0152 D4). A failed run that went on to the fallback planner did expand, so
    its label stands.

    Args:
        ctx: The turn's execution context.
        run: The finished planner run.
    """
    ctx.planner_run = run
    if run.decision in ("declined", "failed") and not run.is_fallback:
        ctx.expansion_strategy = None


class OrchestratorStep(TypedDict):
    """Step metadata for observability.

    This TypedDict records information about each step in the orchestrator's
    execution. Used for trace reconstruction and debugging.

    Fields:
        type: Step type ("llm_call", "tool_call", "plan", "summary", "warning").
        description: Human-readable description of what this step did.
        metadata: Additional structured data (model_role, tool_name, span_ids, etc.).
    """

    type: str
    description: str
    metadata: dict[str, Any]


class OrchestratorResult(TypedDict, total=False):
    """Final result returned to UI from orchestrator.

    This TypedDict contains the orchestrator's response to a user request.

    Fields:
        reply: Final user-facing text response.
        steps: List of OrchestratorStep records for transparency.
        trace_id: Trace ID for telemetry correlation.
        error_category: ``ClassifiedError.category`` when the turn ended on an error. Absent
            for a turn that did not.
        tool_rounds: The calls of the turn whose results a later turn may read (FRE-1990). Absent
            when ``conversation_keep_tool_results`` is off.
        evicted_results: ``(trace_id, call_id)`` of each result of an earlier turn that this turn
            replaced by a stub (FRE-1990). Absent when none.
        sent_turn: What the last request of the turn sent after the history, for the stored turn
            to keep the same bytes (FRE-1990). Absent when ``conversation_keep_tool_results`` is
            off or the user message has no ``<turn_context>`` block.
    """

    reply: str
    steps: list[OrchestratorStep]
    trace_id: str | None
    error_category: str
    tool_rounds: list[list[RetainedCall]]
    evicted_results: list[tuple[str, str]]
    sent_turn: SentTurn
