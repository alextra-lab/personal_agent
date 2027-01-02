"""Type definitions for the LLM client module.

This module defines the core types used by the LLM clients:
- ModelRole: Two-tier model taxonomy (PRIMARY + SUB_AGENT) — ADR-0033
- LLMResponse: Response structure from LLM calls
- ToolCall: Tool call structure for function calling
- Error classes: Hierarchy of LLM client errors
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from typing_extensions import NotRequired, TypedDict


class ModelRole(str, Enum):
    """Model roles identifying what a given LLM call is for (FRE-1037).

    Tier 1 (Primary): The orchestrator brain — reasoning, tool calling, decomposition.
    Tier 2 (Sub-Agent): Focused single-task completion — no thinking, fast inference.
    Compressor: Lightweight summarization of evicted context turns (ADR-0038).

    See ADR-0033 for the two-tier taxonomy rationale.

    The remaining members mirror ``config/model_roles.yaml``'s ``bindings:`` block
    (ADR-0099/ADR-0121's single generative source of truth for role→model
    assignment) — ``tests/test_llm_client/test_types.py::test_model_role_matches_bindings_matrix``
    asserts every matrix role is representable here, so the two can't drift apart
    again the way they had (FRE-1037). ``SKILL_ROUTING`` and ``STUDY`` are the two
    documented exceptions that resolve outside the matrix. ``STUDY`` is a script-local
    convention. ``SKILL_ROUTING`` has no caller since ADR-0156 D2 (FRE-1577) deleted the
    skill router; it stays because its budget role and stored cost rows still name it.
    """

    PRIMARY = "primary"  # Tier 1: orchestrator brain
    SUB_AGENT = "sub_agent"  # Tier 2: focused task completion
    COMPRESSOR = "compressor"  # Context compression / summarization
    ARTIFACT_BUILDER = "artifact_builder"  # HTML artifact generation (ADR-0118 T1)
    ENTITY_EXTRACTION = "entity_extraction"
    CAPTAINS_LOG = "captains_log"
    SESSION_SUMMARY = "session_summary"
    INSIGHTS = "insights"
    EMBEDDING = "embedding"
    RERANKER = "reranker"
    RERANKER_FALLBACK = "reranker_fallback"
    VISION = "vision"
    SPAN_EXTRACTION = "span_extraction"  # ADR-0138 D1 span classifier (FRE-1281)
    ENTAILMENT = "entailment"  # ADR-0138 D3(d) entailment judge (FRE-1286)
    SKILL_ROUTING = "skill_routing"  # no caller since FRE-1577; cost rows and budget keep it
    STUDY = "study"  # matrix-independent — scripts/study/categorizer.py
    DEV_AGENT = "dev_agent"  # matrix-independent — the dev-agent broker (ADR-0159 D5, FRE-1683)

    @classmethod
    def from_str(cls, value: str) -> "ModelRole | None":
        """Convert string to ModelRole enum (case-insensitive).

        Args:
            value: String representation (case-insensitive).

        Returns:
            ModelRole enum or None if invalid.
        """
        value_lower = value.lower()
        for role in cls:
            if role.value == value_lower:
                return role
        return None

    @classmethod
    def required(cls, value: str) -> "ModelRole":
        """Convert string to ModelRole, raising rather than silently defaulting.

        Use this at call-time role *assignment* boundaries (a caller determining
        which role a live call belongs to). ``from_str`` stays available for
        reconstructing a role from persisted history, where a stale/corrupt value
        is a data-resilience concern, not a live misassignment (FRE-1037 step 3).

        Args:
            value: String representation (case-insensitive).

        Returns:
            The matching ModelRole.

        Raises:
            ValueError: If ``value`` does not match any ModelRole member.
        """
        role = cls.from_str(value)
        if role is None:
            raise ValueError(f"{value!r} is not a valid ModelRole")
        return role


class ToolCall(TypedDict):
    """Tool call structure for function calling.

    Attributes:
        id: Unique identifier for the tool call.
        name: Name of the tool to call.
        arguments: JSON string containing tool arguments.
    """

    id: str
    name: str
    arguments: str  # JSON string


class LLMResponse(TypedDict):
    """Response structure from LLM calls.

    This is a Responses-style interface that normalizes differences between
    different backend APIs (chat_completions vs responses).

    Attributes:
        role: Response role (typically "assistant").
        content: Final natural language content from the model.
        tool_calls: List of tool calls if the model requested tool execution.
        reasoning_trace: Optional reasoning trace from the model (if available).
        usage: Token usage information (prompt_tokens, completion_tokens, etc.).
        response_id: Response ID from /v1/responses API (for stateful conversation).
        raw: Raw response from the backend for debugging.
        cost_usd: Per-call cost in USD. Populated on paid (cloud) calls so the
            executor can accumulate ``turn_cost_usd`` for the live status bar;
            omitted on self-hosted (free) local calls (read as 0.0 by callers).
        finish_reason: Why generation stopped, in OpenAI's vocabulary (``stop``,
            ``length``, ``tool_calls``, …). Populated on both the cloud and local
            (llama-server/vLLM/LM Studio) adapters (FRE-1413); **absent** only when a
            caller builds an ``LLMResponse`` by hand without setting it, because
            ``"stop"`` and "we did not look" must stay distinguishable — a caller
            that cannot tell a truncated reply from a complete one reads a sizing
            fault as a format fault (FRE-996).
        refusal: The provider's refusal message, when a constrained
            (``response_format``) call declines to answer in the requested shape
            (ADR-0150 D1) — populated from the message's own ``refusal`` field
            where the provider surfaces one. ``None``/absent on every ordinary
            response, which is the overwhelming majority.
    """

    role: str  # "assistant"
    content: str
    tool_calls: list[ToolCall]
    reasoning_trace: str | None
    usage: dict[str, Any]
    response_id: str | None
    raw: dict[str, Any]
    cost_usd: NotRequired[float]
    finish_reason: NotRequired[str | None]
    refusal: NotRequired[str | None]


class LLMStreamEvent(TypedDict):
    """Streaming event structure.

    Attributes:
        type: Event type (token, tool_call, trace, done, error).
        data: Event data (varies by type).
    """

    type: str  # "token" | "tool_call" | "trace" | "done" | "error"
    data: Any


@dataclass
class GenerationProgress:
    """Mutable sink for partial-streaming state during a ``respond()`` call (FRE-1379).

    A caller that wraps ``respond()`` in its own outer timeout loses the return
    value when that timeout cancels the call — everything local to the client's
    frame, including any streamed content received so far, goes with it. Passing
    a ``GenerationProgress`` into ``respond(progress_sink=...)`` lets the caller
    recover what was generated up to the point of cancellation: the streaming
    client writes into it as a side effect of consuming the stream, not via the
    (lost) return value, so it survives the cancellation.

    One instance per call — not shared across concurrent ``respond()`` calls.
    Only the streaming client writes; the caller only reads, and only after the
    call returns or its cancellation has unwound.
    """

    content: str = ""
    generation_started_monotonic: float | None = None


#: What a streamed delta carries: the answer text (``content``) or the model's
#: reasoning (``reasoning``). The two never mix in one delta (FRE-675). ``restart`` carries
#: no text: the client discarded the attempt that it streamed so far and starts the same
#: request again (the FRE-1602 transport retry), so the caller drops what it took from
#: that attempt.
StreamDeltaKind = Literal["content", "reasoning", "restart"]

#: A caller's sink for the deltas of a streaming local call (FRE-675). The client calls
#: it once per streamed delta, in order, from the streaming loop. It must be synchronous,
#: quick and non-blocking. The client turns the sink off for the rest of the call after
#: its first exception, so a broken sink never fails the call. A cloud call has no
#: stream, so it never calls the sink.
DeltaSink = Callable[[StreamDeltaKind, str], None]


# Error hierarchy


class LLMClientError(Exception):
    """Base exception for all LLM client errors."""

    pass


class LLMTimeout(LLMClientError):
    """Raised when an LLM request times out."""

    pass


class LLMConnectionError(LLMClientError):
    """Raised when connection to LLM server fails."""

    pass


class LLMRateLimit(LLMClientError):
    """Raised when LLM server returns rate limit error."""

    pass


class LLMServerError(LLMClientError):
    """Raised when LLM server returns an error (5xx)."""

    pass


class LLMModelNotServed(LLMServerError):
    """Raised when the model server answers HTTP 404 ``model_not_found`` for the requested id (FRE-2020).

    The local server picks a model by id. A model that it does not hold, because it was never
    loaded or was unloaded, gets this answer. It is not a fault of the request, so a retry of the
    same call cannot succeed until the server loads the model or the owner picks another one.

    It is a kind of ``LLMServerError``, so that a failed helper stops its queued siblings
    (``origin_error``, FRE-1501): each of them would ask for the same missing model.

    Args:
        model_id: The id that the server did not find.
    """

    def __init__(self, model_id: str) -> None:
        """Name the id that the server did not find."""
        super().__init__(f"The model server does not serve {model_id!r}")
        self.model_id = model_id


class LLMProviderAccountError(LLMClientError):
    """Raised when a provider refuses the call for its key or its credit (FRE-2047).

    HTTP 401, 402 and 403 all arrive here. The provider's answer does not say which of a wrong
    key, an inactive key and an empty credit it means (measured for a wrong key only), so the
    message names all of them. A retry of the same call cannot succeed.

    Args:
        provider_label: The provider's name for the owner, for example ``Nextbit``.
        status: The HTTP status that the provider answered.
    """

    def __init__(self, provider_label: str, status: int) -> None:
        """Name the provider and the status. The message holds no key and no account data."""
        super().__init__(f"{provider_label} refused the request (HTTP {status})")
        self.provider_label = provider_label
        self.status = status


class LLMInvalidResponse(LLMClientError):
    """Raised when LLM server returns invalid or unexpected response format."""

    pass


class LLMOutputCapReached(LLMClientError):
    """Raised for a call that used its whole output cap and gave no usable result (FRE-1697).

    Not a provider failure: the call succeeded and stopped with ``finish_reason: length``. The
    executor raises it as the turn's error so the failed-turn path reports it, with the limit named.

    Attributes:
        cap: The output-token cap of the deployment, or ``None`` when it is not known.
        tokens: Completion tokens the provider reported for the call.
    """

    def __init__(self, message: str, *, cap: int | None, tokens: int) -> None:
        """Store the cap and the tokens the call generated.

        Args:
            message: Developer-facing description of the stop.
            cap: The output-token cap of the deployment, or ``None`` when it is not known.
            tokens: Completion tokens the provider reported for the call.
        """
        super().__init__(message)
        self.cap = cap
        self.tokens = tokens


class LLMBrokenToolCall(LLMClientError):
    """Raised for a turn whose model wrote only a tool call that could not be read (FRE-1801).

    Not a provider failure: each call succeeded and returned ``<tool_call>`` markup as the whole
    content, with no tool call. The first one is sent back to the model with a note. The executor
    raises this as the turn's error for the second, or for the first when no note can follow it,
    so the failed-turn path reports it.
    """


class DialectParameterRejected(LLMClientError):
    """Raised before dispatch when a call site passes a parameter the dialect rejects.

    ADR-0145 D2 chose this over the obvious rule. Dropping the value with a log
    would convert an invalid request into a quietly-succeeding one — the same
    masked outcome ``drop_params`` was deliberately left off to prevent
    (``litellm_client.py``). The declared dialect knows the value is invalid
    *before* the call, so the client fails earlier and more precisely than the
    provider does, and names the field, the dialect and the model.
    """

    pass


# Depth bound for `is_context_window_error`'s __cause__/__context__ walk — matches
# `litellm_client.py`'s own `_exception_chain` limit.
_CONTEXT_WINDOW_ERROR_CHAIN_WALK_LIMIT = 8


def is_context_window_error(exc: BaseException) -> bool:
    """Whether ``exc``, or its wrap chain, is a context-window-exceeded rejection (FRE-1522).

    Recognizes LiteLLM's own ``ContextWindowExceededError`` and the provider's plain
    HTTP 400 ``context_length_exceeded`` shape, at any depth of
    ``__cause__``/``__context__`` wrapping: this module's own error taxonomy
    (``LLMClientError`` et al.) and ``litellm_client.py``'s dispatch branches both wrap
    the origin exception with ``raise ... from exc``, so the original LiteLLM exception
    survives one level down either way. Lives here, not in a caller outside
    ``llm_client/``, so that every provider-SDK import stays confined to this module
    (``tests/observability/topology/test_ci_teeth.py::test_model_sdk_confined_to_llm_client``).

    Args:
        exc: The exception raised by a call through this client.

    Returns:
        True when this is a context-window rejection, at any wrap depth.
    """
    # litellm is not imported at module scope: it costs about 200 MB and 3 s, and a process
    # that only reads the settings must not pay for it (FRE-1982). An instance of its
    # exception can exist only after ``litellm.exceptions`` was imported, so when the module
    # is absent no instance exists and the check below has nothing to find.
    context_window_error = getattr(
        sys.modules.get("litellm.exceptions"), "ContextWindowExceededError", None
    )
    current: BaseException | None = exc
    seen = 0
    while current is not None and seen < _CONTEXT_WINDOW_ERROR_CHAIN_WALK_LIMIT:
        if context_window_error is not None and isinstance(current, context_window_error):
            return True
        if getattr(current, "status_code", None) == 400 and "context_length_exceeded" in str(
            current
        ):
            return True
        seen += 1
        current = current.__cause__ or current.__context__
    return False
