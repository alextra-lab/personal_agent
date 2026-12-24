"""The agent's only model endpoint: an OpenAI-compatible, metered route (ADR-0159 D5; FRE-1683).

Per request: check the job token, bound the call's worst case, wait out a cost-gate boundary,
reserve the worst case on the job and month counters, dispatch with a hard time limit, and settle.
Every path after the reserve settles exactly once, including a cancellation.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_UP, Decimal
from typing import Literal, Protocol

import asyncpg  # type: ignore[import-untyped]
import structlog
import structlog.contextvars
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from personal_agent.cost_gate.policy import BudgetConfigError
from personal_agent.cost_gate.role_map import UnknownBudgetRoleError
from personal_agent.cost_gate.types import BudgetDenied
from personal_agent.dev_broker.clock import Clock, seconds_until_safe
from personal_agent.dev_broker.config import BrokerConfig
from personal_agent.dev_broker.dispatch import Dispatcher, JsonObject, ModelRequest
from personal_agent.dev_broker.ledger import (
    Admitted,
    Cancelled,
    CostUnknown,
    Failed,
    GateDenied,
    Outcome,
    ProviderError,
    Refusal,
    Settled,
    TimedOut,
    TokenGrant,
)
from personal_agent.dev_broker.overrides import PriceOverrides
from personal_agent.dev_broker.request_filter import (
    clean_messages,
    clean_tool_choice,
    clean_tools,
)
from personal_agent.dev_broker.thinking import ThinkingStore
from personal_agent.dev_broker.tokens import hash_token
from personal_agent.dev_broker.worst_case import worst_case_rates
from personal_agent.exceptions import InvalidRequest
from personal_agent.llm_client.concurrency import InferenceSlotTimeout
from personal_agent.llm_client.models import (
    Dialect,
    ModelDefinition,
    Placement,
    ProviderDefinition,
)
from personal_agent.llm_client.types import LLMClientError, LLMResponse
from personal_agent.security import EgressBlockedError
from personal_agent.telemetry.trace import TraceContext

log = structlog.get_logger(__name__)

_MICRO_USD = Decimal("0.000001")

#: Bytes that the window check counts for one prompt token of a local model. English text and code
#: run at 3.5 to 4 bytes per token on a Qwen tokenizer; dense JSON and non-Latin text run at about
#: 2.5. The check is an estimate, not a bound (the worst-case bound counts a byte as a token, and
#: would refuse a prompt of 96 KB). The window leaves room for the error and for the largest output:
#: a test pins ``window * 3 / 2.5 + overhead + local_max_output_tokens <= context_length``.
_BYTES_PER_PROMPT_TOKEN = 3

#: The longest wait for the one local slot. A wait that runs out is a 429, which OpenCode retries.
LOCAL_SLOT_WAIT_SECONDS = 30.0

#: HTTP status for each refusal.
_REFUSAL_STATUS: dict[str, int] = {
    "unknown_token": 401,
    "inactive_token": 403,
    "expired_token": 403,
    "wrong_model": 403,
    # The call does not fit a cap, and the token is paused until the owner answers (A1.2). It must
    # be a 4xx that OpenCode 2.2.5 and 2.6.6 do not retry: they end the run on a 403 and retry a 429, a
    # 5xx and a network error (FRE-1826 spike; FRE-1934), and the supervisor needs the end event.
    "budget_step": 403,
    # Calls in flight hold the headroom; retry once they settle. OpenCode retries a 429.
    "cap_busy": 429,
}


#: The ``outcome`` of a call's event: the status that the ledger gives the call's row.
_OUTCOME_NAMES: dict[type[Outcome], str] = {
    Settled: "settled",
    CostUnknown: "cost_unknown",
    TimedOut: "timed_out",
    Cancelled: "cancelled",
    ProviderError: "provider_error",
    Failed: "failed",
    GateDenied: "gate_denied",
}


class Ledger(Protocol):
    """The part of :class:`~personal_agent.dev_broker.ledger.SpendLedger` that the route uses."""

    async def check_token(
        self, *, token_hash: str, model_key: str, now: datetime
    ) -> TokenGrant | Refusal:
        """Check a token without a lock."""
        ...

    async def reserve(
        self,
        *,
        token_hash: str,
        model_key: str,
        amount_usd: Decimal,
        prompt_token_bound: int,
        max_output_tokens: int,
        now: datetime,
    ) -> Admitted | Refusal:
        """Reserve a call's worst case, or refuse it."""
        ...

    async def settle(self, admitted: Admitted, outcome: Outcome, *, now: datetime) -> None:
        """Settle a reserved call."""
        ...


@dataclass(frozen=True)
class RouteResult:
    """What the route answers.

    Attributes:
        status: HTTP status.
        body: The JSON body (a completion, or an OpenAI-shaped error).
        stream: Whether the request asked for SSE. Only a 200 is streamed.
        include_usage: Whether a streamed answer ends with a usage chunk.
    """

    status: int
    body: JsonObject
    stream: bool = False
    include_usage: bool = False


def _error(status: int, code: str, message: str) -> RouteResult:
    return RouteResult(status, {"error": {"message": message, "type": code, "code": code}})


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _text_only(content: object) -> bool:
    """Return whether a message's content is text: absent, a string, or a list of text parts."""
    if content is None or isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    return all(
        isinstance(part, Mapping)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
        for part in content
    )


def _temperature(value: object) -> float | None | Literal[False]:
    """Return a request's temperature, ``None`` when absent, or ``False`` when it is unusable."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return number if math.isfinite(number) else False


def prompt_token_bound(
    messages: Sequence[JsonObject], tools: Sequence[JsonObject] | None, overhead: int
) -> int:
    """Return an upper bound on the prompt tokens of a request.

    A byte-level BPE token covers at least one byte, so the UTF-8 length of the JSON bounds the
    tokens of its text. The JSON keys and quotes of each message exceed its chat-template tokens.

    Args:
        messages: The request's messages.
        tools: The request's tools.
        overhead: Fixed tokens added for the template.

    Returns:
        The bound.
    """
    return prompt_payload_bytes(messages, tools) + overhead


def prompt_payload_bytes(messages: Sequence[JsonObject], tools: Sequence[JsonObject] | None) -> int:
    """Return the UTF-8 length of a request's messages and tools as JSON.

    Args:
        messages: The request's messages.
        tools: The request's tools.

    Returns:
        The byte length.
    """
    payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
    return len(payload.encode("utf-8"))


class ModelRoute:
    """The metered chat-completion route."""

    def __init__(
        self,
        *,
        config: BrokerConfig,
        ledger: Ledger,
        dispatcher: Dispatcher,
        catalog: Mapping[str, ModelDefinition],
        clock: Clock,
        thinking: ThinkingStore | None = None,
        providers: Mapping[str, ProviderDefinition] | None = None,
        overrides: PriceOverrides | None = None,
    ) -> None:
        """Initialise the route.

        Args:
            config: The broker config.
            ledger: The spend ledger.
            dispatcher: The dispatch path.
            catalog: The model catalog (``load_model_config().models``).
            clock: The time source.
            thinking: The store of Sonnet's thinking blocks. A new one when not given.
            providers: The catalog's providers (``load_model_config().providers``). A model with
                no dialect of its own takes its provider's, as in the client.
            overrides: The reader of the owner's price edits (FRE-1988). A call then prices with the
                catalog that it returns. Without it, the call prices with ``catalog``.
        """
        self.config = config
        self._ledger = ledger
        self._dispatcher = dispatcher
        self._catalog = catalog
        self._overrides = overrides
        self._clock = clock
        self._thinking = thinking if thinking is not None else ThinkingStore()
        self._providers = providers or {}
        # One semaphore for each local provider, made on first use (the loop is running then).
        self._local_slots: dict[str, asyncio.Semaphore] = {}
        self._slot_wait_seconds = LOCAL_SLOT_WAIT_SECONDS

    async def complete(self, *, authorization: str | None, body: object) -> RouteResult:
        """Answer one chat-completion request.

        Args:
            authorization: The ``Authorization`` header.
            body: The parsed JSON body.

        Returns:
            The answer.
        """
        if not authorization or not authorization.startswith("Bearer "):
            return _error(401, "unknown_token", "a job token is required")
        token_hash = hash_token(authorization.removeprefix("Bearer ").strip())

        if not isinstance(body, Mapping):
            return _error(400, "invalid_request", "the body must be a JSON object")
        model_key = body.get("model")
        messages = body.get("messages")
        tools = body.get("tools")
        if not isinstance(model_key, str) or model_key not in self.config.models:
            return _error(403, "wrong_model", "this model is not available to the job")
        if (
            not isinstance(messages, list)
            or not messages
            or not all(isinstance(m, Mapping) for m in messages)
        ):
            return _error(400, "invalid_request", "messages must be a non-empty list of objects")
        if not all(_text_only(m.get("content")) for m in messages):
            # The byte bound holds for text only. An image part costs far more tokens than its
            # bytes, and the job's models have no vision (config/models.yaml).
            return _error(400, "invalid_request", "only text content is accepted")
        # The agent controls the body. Rebuild messages, tools and the tool choice from known
        # keys, before the ledger is touched (FRE-1808 review, A and B).
        try:
            clean = clean_messages(messages)
            clean_tool_list = clean_tools(tools)
            tool_choice = clean_tool_choice(body.get("tool_choice"), clean_tool_list)
        except InvalidRequest as exc:
            return _error(400, "invalid_request", str(exc))

        grant = await self._ledger.check_token(
            token_hash=token_hash, model_key=model_key, now=self._clock.now()
        )
        if isinstance(grant, Refusal):
            return self._refused(grant)

        catalog = self._catalog
        if self._overrides is not None:
            catalog = await self._overrides.catalog(catalog)
        entry = catalog.get(model_key)
        if entry is None:
            log.error("dev_broker_model_unpriced", model_key=model_key, trace_id=grant.trace_id.hex)
            return _error(500, "model_unpriced", "the model has no price; refusing the call")
        # A model on a local provider (Qwen4 on the owner's Mac, FRE-1864) costs nothing per call:
        # the placement says so, not an absent price. A cloud model with no price is still refused,
        # because a zero price would hide real spend.
        free = self._is_free(entry)
        if not free and (not entry.input_cost_per_token or not entry.output_cost_per_token):
            log.error("dev_broker_model_unpriced", model_key=model_key, trace_id=grant.trace_id.hex)
            return _error(500, "model_unpriced", "the model has no price; refusing the call")

        # A local call costs nothing, so it has its own bounds (FRE-1864 review).
        # FRE-1983: the catalog's max_tokens (16,384 for Qwen4) binds the chat. A local job call
        # takes the broker's own limit, so the catalog value is not applied to it. A paid call
        # keeps the smallest of the broker limit, the catalog value and the request.
        limits = [self.config.local_max_output_tokens if free else self.config.max_output_tokens]
        if entry.max_tokens and not free:
            limits.append(entry.max_tokens)
        requested = _positive_int(body.get("max_completion_tokens")) or _positive_int(
            body.get("max_tokens")
        )
        if requested is not None:
            limits.append(requested)
        max_tokens = min(limits)
        # Sonnet's thinking blocks go back before the matching assistant turn. They are part of
        # the request, so the byte bound counts them.
        adaptive = (
            entry.resolve_dialect(self._providers.get(entry.provider or ""))
            is Dialect.ANTHROPIC_ADAPTIVE
        )
        prepared: Sequence[JsonObject] = clean
        thinking_off = False
        if adaptive:
            prepared, thinking_off = self._thinking.prepare(token_hash, clean)
        payload_bytes = prompt_payload_bytes(prepared, clean_tool_list)
        bound = payload_bytes + self.config.prompt_overhead_tokens
        window = self.config.local_prompt_window_tokens
        if free and payload_bytes // _BYTES_PER_PROMPT_TOKEN > window:
            # The agent can act on this one: OpenCode compacts on context_length_exceeded. A 5xx
            # would be retried with the same prompt until the job ends.
            return _error(
                400,
                "context_length_exceeded",
                f"this model's maximum context length is {window} tokens; the prompt is "
                f"about {payload_bytes // _BYTES_PER_PROMPT_TOKEN} tokens. Shorten or compact it.",
            )
        # The call's worst case: the highest rates of the price tiers that its prompt bound can
        # reach (FRE-1810), not the highest tier of the model.
        input_rate, output_rate = worst_case_rates(entry, bound)
        worst_case = (Decimal(bound) * input_rate + Decimal(max_tokens) * output_rate).quantize(
            _MICRO_USD, rounding=ROUND_UP
        )
        # Everything that can fail on the request is built here, before the reserve: from the
        # reserve on, every path settles (D5.7 reservations have no time limit).
        temperature = _temperature(body.get("temperature"))
        if temperature is False:
            return _error(400, "invalid_request", "temperature must be a finite number")
        request = ModelRequest(
            model_key=model_key,
            messages=tuple(prepared),
            tools=None if clean_tool_list is None else tuple(clean_tool_list),
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            thinking_off=thinking_off,
            timeout_seconds=self.config.local_call_timeout_seconds if free else None,
        )
        stream = body.get("stream") is True
        stream_options = body.get("stream_options")
        include_usage = (
            isinstance(stream_options, Mapping) and stream_options.get("include_usage") is True
        )

        slot = (
            self._local_slots.setdefault(
                entry.provider or "", asyncio.Semaphore(self.config.local_max_concurrent_calls)
            )
            if free
            else None
        )
        if slot is not None:
            # The gateway's primary model shares the server's slots: the broker keeps one call in
            # flight, and the gateway keeps the rest. Wait before the reserve, so that a waiting
            # call holds no reservation and its deadline has not started.
            try:
                async with asyncio.timeout(self._slot_wait_seconds):
                    await slot.acquire()
            except TimeoutError:
                return _error(429, "model_busy", "the model server is busy with another job call")
        try:
            await self._hold_before_boundary(grant)

            admitted = await self._ledger.reserve(
                token_hash=token_hash,
                model_key=model_key,
                amount_usd=worst_case,
                prompt_token_bound=bound,
                max_output_tokens=max_tokens,
                now=self._clock.now(),
            )
            if isinstance(admitted, Refusal):
                return self._refused(admitted)

            return await self._dispatch_and_settle(
                admitted,
                request,
                stream=stream,
                include_usage=include_usage,
                thinking_key=token_hash if adaptive else None,
                free=free,
            )
        finally:
            if slot is not None:
                slot.release()

    def _is_free(self, entry: ModelDefinition) -> bool:
        """Return whether the model runs on a local provider, so that a call costs nothing.

        A model whose provider the route does not know is not free: the route then asks for a
        price, as for any cloud model.

        Args:
            entry: The catalog entry.

        Returns:
            ``True`` when the provider's placement is local.
        """
        provider = self._providers.get(entry.provider or "")
        return provider is not None and provider.placement is Placement.LOCAL

    async def _hold_before_boundary(self, grant: TokenGrant) -> None:
        """Wait until a call cannot cross a cost-gate window boundary (D5.11)."""
        while (
            wait := seconds_until_safe(self._clock.now(), self.config.boundary_guard_seconds)
        ) > 0:
            log.info(
                "dev_broker_boundary_hold",
                job_id=str(grant.job_id),
                trace_id=grant.trace_id.hex,
                wait_seconds=wait,
            )
            await self._clock.sleep(wait)

    async def _dispatch_and_settle(
        self,
        admitted: Admitted,
        request: ModelRequest,
        *,
        stream: bool,
        include_usage: bool,
        thinking_key: str | None,
        free: bool = False,
    ) -> RouteResult:
        """Dispatch under the time limit and settle exactly once, on every path.

        Args:
            admitted: The reserved call.
            request: The forwarded request.
            stream: Whether the agent asked for SSE.
            include_usage: Whether a streamed answer ends with a usage chunk.
            thinking_key: The key of Sonnet's thinking store, or ``None`` for another model.
            free: The model costs nothing per call (a local provider).

        Returns:
            The answer.
        """
        trace_ctx = TraceContext(
            trace_id=admitted.trace_id.hex, session_id=str(admitted.session_id)
        )
        # Stays Cancelled() only when a BaseException (a cancellation) leaves the dispatch.
        outcome: Outcome = Cancelled()
        reported: LLMResponse | None = None
        started = time.monotonic()
        # The client's own events of this call (model_call_started, model_call_completed) carry
        # the job and the call (FRE-1831).
        bound = structlog.contextvars.bind_contextvars(
            job_id=str(admitted.job_id), call_id=str(admitted.call_id)
        )
        deadline = asyncio.timeout(
            self.config.local_call_timeout_seconds if free else self.config.call_timeout_seconds
        )
        try:
            async with deadline:
                response = await self._dispatcher.dispatch(request, trace_ctx)
        except TimeoutError as exc:
            if deadline.expired():
                outcome = TimedOut()
                result = _error(504, "timed_out", "the model call reached the broker's time limit")
            else:
                # Raised inside the call (a database command timeout), not by the deadline.
                outcome = failure_outcome(exc, free=free)
                self._log_failure(admitted, exc, outcome)
                result = _error(502, "provider_error", "the model call failed")
        except BudgetDenied:
            outcome = GateDenied()
            result = _error(503, "budget_denied", "the global cost cap refused the call")
        except Exception as exc:  # noqa: BLE001 — classified below; never left unsettled
            outcome = failure_outcome(exc, free=free)
            self._log_failure(admitted, exc, outcome)
            result = _error(502, "provider_error", "the model call failed")
        else:
            reported = response
            outcome = outcome_of(response, free=free)
            if thinking_key is not None:
                self._thinking.remember(
                    thinking_key, response, thinking_was_off=request.thinking_off
                )
            result = RouteResult(
                200,
                completion_body(response, admitted, request.model_key, created=int(time.time())),
                stream=stream,
                include_usage=include_usage,
            )
        finally:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # Shielded: a cancellation cannot abandon the settle. A settle that fails is logged
            # and the answer still goes out: the call ran, and the stale sweep settles its row
            # at the worst case.
            try:
                await asyncio.shield(self._ledger.settle(admitted, outcome, now=self._clock.now()))
            except Exception as settle_exc:  # noqa: BLE001
                log.error(
                    "dev_broker_settle_failed",
                    job_id=str(admitted.job_id),
                    call_id=str(admitted.call_id),
                    trace_id=admitted.trace_id.hex,
                    outcome=type(outcome).__name__,
                    error_type=type(settle_exc).__name__,
                )
            finally:
                structlog.contextvars.reset_contextvars(**bound)
                self._emit_call_event(admitted, request.model_key, outcome, reported, elapsed_ms)
        return result

    @staticmethod
    def _emit_call_event(
        admitted: Admitted,
        model_key: str,
        outcome: Outcome,
        response: LLMResponse | None,
        elapsed_ms: int,
    ) -> None:
        """Emit the call's structured event (FRE-1831). It holds numbers and ids, never text.

        The tokens are what the provider reported, also when the cost is unknown. A field that the
        provider did not report is ``None``, never ``0``. ``cost_usd`` is the cost of a settled
        call only: the worst case that a failed call keeps spent lives in the ledger.

        Args:
            admitted: The reserved call.
            model_key: The catalog key of the model.
            outcome: How the call settled.
            response: The provider's answer, or ``None`` when the call raised.
            elapsed_ms: Milliseconds from the dispatch to its end, before the settle.
        """
        usage = (response.get("usage") if response is not None else None) or {}
        input_tokens = usage.get("prompt_tokens")
        output_tokens = usage.get("completion_tokens")
        log.info(
            "dev_job_model_call",
            job_id=str(admitted.job_id),
            call_id=str(admitted.call_id),
            trace_id=admitted.trace_id.hex,
            model=model_key,
            outcome=_OUTCOME_NAMES[type(outcome)],
            input_tokens=input_tokens if isinstance(input_tokens, int) else None,
            cache_read_tokens=cached_tokens_of(response) if response is not None else None,
            output_tokens=output_tokens if isinstance(output_tokens, int) else None,
            cost_usd=float(outcome.cost_usd) if isinstance(outcome, Settled) else None,
            elapsed_ms=elapsed_ms,
        )

    @staticmethod
    def _log_failure(admitted: Admitted, exc: Exception, outcome: Outcome) -> None:
        log.warning(
            "dev_broker_dispatch_failed",
            job_id=str(admitted.job_id),
            call_id=str(admitted.call_id),
            trace_id=admitted.trace_id.hex,
            error_type=type(exc).__name__,
            outcome=type(outcome).__name__,
        )

    def _refused(self, refusal: Refusal) -> RouteResult:
        status = _REFUSAL_STATUS[refusal.reason]
        return _error(status, refusal.reason, f"the broker refused the call: {refusal.reason}")


#: Errors that ``LiteLLMClient.respond`` raises only before the request leaves the process.
_NOT_SENT: tuple[type[BaseException], ...] = (
    BudgetConfigError,
    UnknownBudgetRoleError,
    EgressBlockedError,
    InferenceSlotTimeout,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    OSError,
)


def failure_outcome(exc: Exception, *, free: bool = False) -> Failed | ProviderError | CostUnknown:
    """Return the settle outcome of a call that raised, on the side that keeps the cap (D5.8).

    - Not sent (config, egress guard, slot wait, cost-gate database): nothing was billed.
    - ``LLMClientError`` with no cause: ``respond`` refused before dispatch (no provider, no key).
    - ``LLMClientError`` caused by a 4xx other than 408: the provider rejected the request.
    - Any other ``LLMClientError`` (5xx, timeout, a connection lost while reading the answer):
      the provider may have generated and billed, so the worst case stays spent.
    - Anything else came after the answer (parsing): worst case, and the job stops.
    - A free call (a local provider) has no cost at risk: the last case is ``Failed``, so that no
      error ends the job with ``cost_unknown`` (FRE-1864 review).

    Args:
        exc: What the dispatch raised.
        free: The model costs nothing per call.

    Returns:
        The outcome.
    """
    if isinstance(exc, _NOT_SENT):
        return Failed()
    if isinstance(exc, LLMClientError):
        cause = exc.__cause__
        if cause is None:
            return Failed()
        status = getattr(cause, "status_code", None)
        # 408 is litellm's own Timeout: the request left and may have been billed.
        if isinstance(status, int) and 400 <= status < 500 and status != 408:
            return Failed()
        return ProviderError()
    return Failed() if free else CostUnknown()


def outcome_of(response: LLMResponse, *, free: bool = False) -> Settled | CostUnknown:
    """Return the settle outcome of a completed call (D5.8).

    The cost is known only when the provider reported both token counts and the cost is positive.
    A free call (a local provider, FRE-1864) has a known cost of 0: ``CostUnknown`` would stop the
    job's token with ``cost_unknown``, after the first call. Its token counts are the reported ones,
    or 0 when the server reported none (no cost is at risk, so the job goes on).

    Args:
        response: The normalized response.
        free: The model costs nothing per call.

    Returns:
        ``Settled`` with the reported cost (0 for a free call), else ``CostUnknown``.
    """
    usage = response.get("usage") or {}
    input_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")
    if free:
        return Settled(
            Decimal(0),
            input_tokens if isinstance(input_tokens, int) else 0,
            output_tokens if isinstance(output_tokens, int) else 0,
            cached_tokens_of(response),
        )
    cost = Decimal(str(response.get("cost_usd") or 0))
    if isinstance(input_tokens, int) and isinstance(output_tokens, int) and cost > 0:
        return Settled(cost, input_tokens, output_tokens, cached_tokens_of(response))
    return CostUnknown()


def _count(value: object) -> int | None:
    """Return ``value`` when it is a non-negative integer count, else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def cached_tokens_of(response: LLMResponse) -> int | None:
    """Return the input tokens that the provider reported as read from its cache.

    The count comes from the provider's own usage object (``raw``), in this order: an Anthropic
    style ``cache_read_input_tokens``, then an OpenAI style ``prompt_tokens_details.cached_tokens``.
    ``raw`` keeps what the normalised ``usage`` drops: a reported zero. A provider that sent no
    count gives ``None``, never ``0`` (FRE-1831 AC-1). With no ``raw`` usage, the normalised
    ``cache_read_input_tokens`` is used if it is there.

    Args:
        response: The normalized response.

    Returns:
        The count, or ``None`` when the provider reported none.
    """
    raw = response.get("raw")
    raw_usage = raw.get("usage") if isinstance(raw, Mapping) else None
    if isinstance(raw_usage, Mapping):
        count = _count(raw_usage.get("cache_read_input_tokens"))
        if count is not None:
            return count
        details = raw_usage.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            count = _count(details.get("cached_tokens"))
            if count is not None:
                return count
    return _count((response.get("usage") or {}).get("cache_read_input_tokens"))


def _usage_body(response: LLMResponse) -> dict[str, int]:
    usage = response.get("usage") or {}
    return {
        key: int(usage[key])
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(usage.get(key), int)
    }


def completion_body(
    response: LLMResponse, admitted: Admitted, model_key: str, *, created: int
) -> dict[str, object]:
    """Build an OpenAI ``chat.completion`` object from a normalized response.

    Args:
        response: The normalized response.
        admitted: The reserved call (its id names the completion).
        model_key: The model that the agent named.
        created: Unix time of the answer.

    Returns:
        The completion as JSON-ready data.
    """
    tool_calls = [
        {
            "id": call["id"],
            "type": "function",
            "function": {"name": call["name"], "arguments": call["arguments"]},
        }
        for call in response.get("tool_calls") or []
    ]
    message: dict[str, object] = {
        "role": "assistant",
        "content": (response.get("content") or None) if tool_calls else response.get("content", ""),
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish_reason = response.get("finish_reason") or "stop"
    if tool_calls and finish_reason == "stop":
        # An OpenAI-compatible client runs the tools only on `tool_calls`.
        finish_reason = "tool_calls"
    return {
        "id": f"chatcmpl-{admitted.call_id.hex}",
        "object": "chat.completion",
        "created": created,
        "model": model_key,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": _usage_body(response),
    }


def stream_events(body: JsonObject, *, include_usage: bool) -> list[str]:
    """Turn a finished ``chat.completion`` into the SSE events of a streamed one.

    The broker dispatches without streaming (ADR-0141 D1: one dispatch path), so the answer is
    complete before the first event. The events carry the same content in the chunk format.

    Args:
        body: A body from :func:`completion_body`.
        include_usage: Whether to end with a usage chunk (``stream_options.include_usage``).

    Returns:
        The SSE lines, each ending in a blank line, the last one ``[DONE]``.
    """
    choice = body["choices"][0]  # type: ignore[index]
    message = choice["message"]
    head = {
        "id": body["id"],
        "object": "chat.completion.chunk",
        "created": body["created"],
        "model": body["model"],
    }

    def chunk(delta: dict[str, object], finish_reason: str | None) -> dict[str, object]:
        return {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    chunks: list[dict[str, object]] = [
        chunk({"role": "assistant", "content": message.get("content")}, None)
    ]
    for index, call in enumerate(message.get("tool_calls") or []):
        chunks.append(chunk({"tool_calls": [{"index": index, **call}]}, None))
    chunks.append(chunk({}, choice["finish_reason"]))
    if include_usage:
        chunks.append({**head, "choices": [], "usage": body["usage"]})
    return [f"data: {json.dumps(c)}\n\n" for c in chunks] + ["data: [DONE]\n\n"]


async def _read_limited(request: Request, limit: int) -> bytes | None:
    """Read the body, or return ``None`` once it passes ``limit`` bytes."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        return None
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > limit:
            return None
    return bytes(data)


def build_model_app(route: ModelRoute) -> FastAPI:
    """Build the ASGI app of the model listener. It has one route and no docs pages.

    Args:
        route: The metered route.

    Returns:
        The app.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        raw = await _read_limited(request, route.config.max_request_bytes)
        if raw is None:
            result = _error(413, "request_too_large", "the request body is too large")
        else:
            try:
                body = json.loads(raw)
            except ValueError:
                result = _error(400, "invalid_request", "the body is not JSON")
            else:
                result = await route.complete(
                    authorization=request.headers.get("authorization"), body=body
                )
        if result.status == 200 and result.stream:
            events = stream_events(result.body, include_usage=result.include_usage)

            async def emit() -> AsyncIterator[str]:
                for event in events:
                    yield event

            return StreamingResponse(emit(), media_type="text/event-stream")
        return JSONResponse(dict(result.body), status_code=result.status)

    return app
