"""Internal event types for the transport layer.

These are backend-defined, protocol-agnostic events. The AG-UI adapter
converts them to wire format. Other transport implementations can use
different wire formats for the same events.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal


class Phase(str, Enum):
    """Closed set of inference phases the transport announces (ADR-0123 §1-§2).

    Tool phases are **not** here — they continue to derive from
    :class:`ToolStartEvent` / :class:`ToolEndEvent` and must not be duplicated.
    These name the inference and human-wait boundaries that were previously
    invisible to the client (telemetry-only).

    Members:
        PLANNING: The first primary-inference round of a turn — the model
            deciding what to do (``step_planning_started``, ADR §2). Also the
            expansion planner call, which runs before any sub-agent (FRE-1634).
        SYNTHESIS: A post-tool primary-inference round — the model writing the
            response from gathered results (ADR §2 "final synthesis inference").
            Also the primary call after a sub-agent fan-out, with detail
            ``helpers`` when the worker reports were appended (FRE-1634).
        ARTIFACT_BUILD: The artifact-draft sub-agent HTML build (the multi-minute
            silence of the measured turn two).
        EXPANSION: The parent phase spanning a concurrent sub-agent fan-out.
        SUB_AGENT: One child activity within an ``EXPANSION`` parent.
        WAITING_FOR_CHOICE: A human pause (builder card, tool approval, cost
            gate). Blocked on the user, not working — excluded from the AC-2 gap
            clock (ADR §1).
    """

    PLANNING = "planning"
    SYNTHESIS = "synthesis"
    ARTIFACT_BUILD = "artifact_build"
    EXPANSION = "expansion"
    SUB_AGENT = "sub_agent"
    WAITING_FOR_CHOICE = "waiting_for_choice"


#: The governed constraints a ``ConstraintPauseEvent`` may carry (ADR-0076 +
#: ADR-0122 §3). Widened by FRE-881 from the original closed pair to (a) admit
#: ``artifact_builder`` — the first computed-options decision type — and (b) close
#: the pre-existing ``attachment_cost`` drift: that constraint was already passed
#: at the executor's attachment-cost gate yet was absent from the literal, riding a
#: ``# type: ignore[arg-type]`` at the pause helper. Both are now first-class.
#: FRE-1461 added ``sub_agent_tool_approval``; FRE-1574 (ADR-0156 D8.3) removed it: a
#: worker's ask now shows the tool approval card per call.
#: ADR-0149 D4 / FRE-1484 adds ``sub_agent_fanout_incomplete``: raised when a
#: sub-agent fan-out returns with a failed landing, before the primary
#: synthesizes an answer over it.
#: ADR-0142 D2/D3 / FRE-1393 adds ``spend_threshold``: raised once per turn when
#: tool iterations cross a configured count below the turn's effective ceiling —
#: the drift control for turns whose spend would otherwise run unchecked to the
#: ceiling with no chance for the user to intervene.
ConstraintName = Literal[
    "tool_iteration_limit",
    "context_compression",
    "attachment_cost",
    "artifact_builder",
    "sub_agent_fanout_incomplete",
    "spend_threshold",
]


@dataclass(frozen=True)
class TextDeltaEvent:
    """Streaming text chunk from LLM.

    Attributes:
        text: Partial text token or chunk delivered to the UI.
        session_id: Target session identifier.
    """

    text: str
    session_id: str


@dataclass(frozen=True)
class TextSnapshotEvent:
    """The full current answer text, which replaces what the client shows (FRE-675).

    A correction. A reply streams as :class:`TextDeltaEvent` pieces, and some steps
    change the text after the model wrote it (a tool call after a preface, citation
    markers stripped, a fallback reply). The client replaces its answer with ``text``.
    Persisted like a text delta, so a reconnect replay ends in the right text.

    Attributes:
        text: The whole answer text as it must now read. May be empty.
        session_id: Target session identifier.
    """

    text: str
    session_id: str


@dataclass(frozen=True)
class TextNoteEvent:
    """A text the model wrote before a tool call, kept as part of the conversation (FRE-1953).

    The server says it: this text is a note, it stays, and it is stored with the turn. It is
    persisted like a text delta, so a reconnect replay rebuilds the same notes in the same
    place. The streamed text of the same generation is taken back by the ``TEXT_SNAPSHOT``
    that follows, as before. An older client that does not know this event shows what it
    showed before.

    Attributes:
        text: The note, already cleaned. Never empty.
        tools_before: How many tool calls the turn had started before this note. It places the
            note among the tool steps of the turn.
        session_id: Target session identifier.
    """

    text: str
    tools_before: int
    session_id: str


@dataclass(frozen=True)
class ThinkingDeltaEvent:
    """A chunk of the model's reasoning, for the live thinking line (FRE-675).

    Live-only. The transport sends it to the connected client and never persists it,
    never records it in the turn's call history, and never replays it. It is not part
    of the answer.

    Attributes:
        text: Coalesced reasoning text, in order.
        session_id: Target session identifier.
    """

    text: str
    session_id: str


@dataclass(frozen=True)
class ToolStartEvent:
    """Tool execution started.

    Attributes:
        tool_name: Name of the tool being invoked.
        args: Arguments passed to the tool.
        session_id: Target session identifier.
        tool_call_id: The LLM's id for this call. It pairs the start with its end when
            several calls of one tool run at once (FRE-1551). ``None`` when unknown.
    """

    tool_name: str
    args: Mapping[str, Any]
    session_id: str
    tool_call_id: str | None = None


@dataclass(frozen=True)
class ToolEndEvent:
    """Tool execution completed.

    Attributes:
        tool_name: Name of the tool that finished.
        result_summary: Human-readable summary of the tool result.
        session_id: Target session identifier.
        tool_call_id: The id of the call that ended (see :class:`ToolStartEvent`).
        error_code: The contract's failure code of a failed call (FRE-1930), else ``None``.
        error_message: The contract's failure message, already bounded at 2,000 characters
            (ADR-0156 D6.2), else ``None``. Never the call's arguments.
    """

    tool_name: str
    result_summary: str
    session_id: str
    tool_call_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class PhaseStartEvent:
    """An inference / human-wait phase began (ADR-0123 §2).

    Emitted alongside — never duplicating — the tool events, on the best-effort
    ``_push_event`` path. The ``started_at`` server timestamp is what the client
    computes advancing elapsed from, so a reconnect mid-phase does not reset the
    counter (ADR §3/§6).

    Attributes:
        phase: Which phase began (see :class:`Phase`).
        phase_id: Unique id for this phase instance. Pairs with the matching
            :class:`PhaseEndEvent` and distinguishes concurrent children that
            share a ``phase`` value.
        session_id: Target session identifier (routes the event).
        started_at: ISO-8601 UTC server timestamp of the phase start.
        detail: Optional human-readable qualifier (e.g. a sub-agent task name).
        parent_id: When set, the ``phase_id`` of the parent phase this is a child
            of — the concurrent-children model (ADR §1, AC-8).
    """

    phase: Phase
    phase_id: str
    session_id: str
    started_at: str  # ISO-8601 UTC
    detail: str | None = None
    parent_id: str | None = None


@dataclass(frozen=True)
class PhaseEndEvent:
    """An inference / human-wait phase ended (ADR-0123 §2).

    Attributes:
        phase: Which phase ended (see :class:`Phase`).
        phase_id: Id of the phase instance that ended (pairs with its start).
        session_id: Target session identifier (routes the event).
        parent_id: The parent's ``phase_id`` when this ended a child, so the
            client can resolve the child against its parent without a lookup.
        ok: ``False`` when the phase ended because the wrapped work raised
            (FRE-936 / AC-9(b)). ``phase_span``'s pairing guarantee means a
            ``PhaseEndEvent`` fires on *every* exit, success or exception —
            without this flag a failed phase is wire-identical to a
            successful one, and the client would render a green check for
            work that just failed.
        ended_at: ISO-8601 UTC server timestamp of the phase end (ADR-0142,
            FRE-1391). Paired with :class:`PhaseStartEvent`'s ``started_at`` so a
            ``WAITING_FOR_CHOICE`` phase has a measurable duration — without it,
            end minus start cannot be computed for a human pause at all.
    """

    phase: Phase
    phase_id: str
    session_id: str
    parent_id: str | None = None
    ok: bool = True
    ended_at: str | None = None  # ISO-8601 UTC


@dataclass(frozen=True)
class StateUpdateEvent:
    """Agent state change (e.g., context budget updates).

    Attributes:
        key: State key being updated.
        value: New value for the state key.
        session_id: Target session identifier.
    """

    key: str
    value: Any
    session_id: str


@dataclass(frozen=True)
class InterruptEvent:
    """HITL approval request.

    Attributes:
        context: Description of the decision context presented to the human.
        options: Available response choices (e.g. ``["approve", "reject"]``).
        session_id: Target session identifier.
    """

    context: str
    options: Sequence[str]
    session_id: str


@dataclass(frozen=True)
class ApprovalModelOption:
    """One model that an approval card offers (ADR-0159 Amendment 1, Q2).

    Attributes:
        id: The catalog key. The client sends it back in the decision.
        label: The name that the card shows.
        input_usd_per_mtok: The catalog price per million input tokens, in USD, as text.
        output_usd_per_mtok: The catalog price per million output tokens, in USD, as text.
    """

    id: str
    label: str
    input_usd_per_mtok: str
    output_usd_per_mtok: str


@dataclass(frozen=True)
class ApprovalModelChoice:
    """The models that an approval card offers, and the one that is selected at first.

    Attributes:
        options: The models, in display order.
        default: The ``id`` that the card selects, and that a decision with no choice means.
    """

    options: tuple[ApprovalModelOption, ...]
    default: str

    @property
    def ids(self) -> frozenset[str]:
        """The catalog keys that a decision may name."""
        return frozenset(option.id for option in self.options)


@dataclass(frozen=True)
class ToolApprovalRequestEvent:
    """Tool approval request pushed to the PWA before executing a gated tool.

    The PWA renders this as an approval card.  The agent pauses and awaits
    a ``POST /agui/approval/{request_id}`` response before proceeding.

    Attributes:
        request_id: Unique identifier for this approval round-trip (UUID string).
        trace_id: Trace context identifier for telemetry correlation.
        session_id: Target session identifier (used to route the event).
        tool: Name of the tool awaiting approval.
        args: Arguments that will be passed to the tool if approved.
        risk_level: Qualitative risk label for the PWA to display.
        reason: Human-readable explanation of why approval is required.
        expires_at: ISO-8601 UTC timestamp after which the request times out.
        worker: The worker type that asks, or ``None`` for the primary (ADR-0156 D8.3).
        session_option: Whether the card offers "allow for this session". Only a call
            that matched no rule offers it (ADR-0156 D8.3).
        model_choice: The models that the card lets the owner choose from, or ``None`` for a
            card with no choice (ADR-0159 Amendment 1, Q2).
    """

    request_id: str
    trace_id: str
    session_id: str
    tool: str
    args: Mapping[str, Any]
    risk_level: Literal["low", "medium", "high"]
    reason: str
    expires_at: str  # ISO-8601 UTC
    worker: str | None = None
    session_option: bool = False
    model_choice: ApprovalModelChoice | None = None


@dataclass(frozen=True)
class ToolApprovalResolvedEvent:
    """An approval card was answered by the owner (FRE-1998 part C).

    Every screen of the session drops the card. A screen that did not answer it can say where the
    answer came from. A card that timed out, or that a Stop ended, sends no event: the card has
    its own expiry.

    Attributes:
        request_id: The request id of the card.
        session_id: Target session identifier (used to route the event).
        decision: What the owner chose.
        answered_from: ``phone`` for a button of the owner push, ``app`` for the app. The server
            sets it. The client cannot name it.
    """

    request_id: str
    session_id: str
    decision: Literal["approve", "approve_session", "deny"]
    answered_from: Literal["app", "phone"]


@dataclass(frozen=True)
class ConstraintPauseEvent:
    """Harness constraint about to fire — pause and request a user decision.

    Pushed when a governed constraint (tool iteration limit, context
    compression, attachment cost, or the artifact-builder selection) is reached
    and no standing preference resolves it. The PWA renders a ``DecisionCard``;
    the agent awaits a ``CONSTRAINT_DECISION`` response (or the ``expires_at``
    timeout) before proceeding (ADR-0076 / ADR-0122 §3).

    Attributes:
        request_id: Unique identifier for this pause round-trip (UUID string).
        session_id: Target session identifier (used to route the event).
        trace_id: Trace context identifier for telemetry correlation.
        constraint: Which constraint is firing (see :data:`ConstraintName`). For a
            computed-options constraint the ``options`` are derived from the
            ADR-0121 catalog rather than the static registry.
        context: Human-readable description of the situation.
        options: Valid ``action_id`` values the user may choose from.
        default_option: ``action_id`` applied on timeout or disconnect.
        expires_at: ISO-8601 UTC timestamp after which the default fires.
    """

    request_id: str
    session_id: str
    trace_id: str
    constraint: ConstraintName
    context: str
    options: Sequence[str]
    default_option: str
    expires_at: str  # ISO-8601 UTC


@dataclass(frozen=True)
class ConstraintResolvedEvent:
    """A constraint pause has been resolved — decision applied (ADR-0076).

    Only emitted when a ``CONSTRAINT_PAUSE`` was sent (``request_id`` is always
    set). The preference-applied path does not emit this event — it logs
    ``constraint_preference_applied`` via structlog instead, since there was no
    pause to resolve.

    Attributes:
        request_id: Identifier of the resolved pause round-trip.
        session_id: Target session identifier (used to route the event).
        constraint: Which constraint was resolved.
        action_id: Stable action identifier that was applied.
        resolution: How the decision was reached.
    """

    request_id: str
    session_id: str
    constraint: str
    action_id: str
    resolution: Literal["user_choice", "timeout_default", "connection_lost", "user_cancel"]


@dataclass(frozen=True)
class CancelledEvent:
    """Turn cancelled by the user via the Stop button (ADR-0076).

    Attributes:
        session_id: Target session identifier (used to route the event).
        trace_id: Trace context identifier for telemetry correlation.
        reason: Cancellation reason (e.g. ``"user_cancel"``).
    """

    session_id: str
    trace_id: str
    reason: str


@dataclass(frozen=True)
class ClassifiedErrorEvent:
    """A turn failed with a classified, actionable error (FRE-398).

    Pushed when a turn ends in failure so the PWA can render a distinct
    error surface with guidance and optional action buttons.  One-way
    (no client round-trip); the PWA renders the reason and next_step text,
    and the ``actions`` list drives future button labels in PR2.

    Attributes:
        session_id: Target session identifier (used to route the event).
        trace_id: Trace context identifier for telemetry correlation.
        category: Machine-readable failure class (mirrors
            :class:`~personal_agent.error_classification.ClassifiedError`).
        reason: Human-readable explanation of what happened.
        next_step: Concrete guidance for what the user can do next.
        actions: Stable action ids for PWA buttons (e.g. ``retry``).
        partial: ``True`` when a partial reply was salvaged from gathered work.
    """

    session_id: str
    trace_id: str
    category: Literal[
        "model_server",
        "timeout",
        "connection",
        "rate_limit",
        "budget_denied",
        "tool_failure",
        "attachment_unsupported",
        "context_window",
        "output_cap",
        "broken_tool_call",
        "provider_account",
        "generic",
    ]
    reason: str
    next_step: str
    actions: Sequence[str]
    partial: bool


# Discriminated union of all internal transport events.
InternalEvent = (
    TextDeltaEvent
    | TextSnapshotEvent
    | TextNoteEvent
    | ThinkingDeltaEvent
    | ToolStartEvent
    | ToolEndEvent
    | PhaseStartEvent
    | PhaseEndEvent
    | StateUpdateEvent
    | InterruptEvent
    | ToolApprovalRequestEvent
    | ToolApprovalResolvedEvent
    | ConstraintPauseEvent
    | ConstraintResolvedEvent
    | CancelledEvent
    | ClassifiedErrorEvent
)
