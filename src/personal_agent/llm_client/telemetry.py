"""Canonical telemetry emit helpers for model clients (ADR-0074 §I2).

:class:`personal_agent.llm_client.litellm_client.LiteLLMClient` routes its
``model_call_started`` / ``model_call_completed`` emissions through this
module for both placements (ADR-0141 D1), so a request handler that switches
between local and cloud paths cannot tell the difference from telemetry alone.

ADR-0129 D3 / FRE-1067: the field-contract frozensets this module used to cite
(``CANONICAL_MODEL_CALL_STARTED_FIELDS`` / ``CANONICAL_MODEL_CALL_COMPLETED_FIELDS``)
are retired — the parity test now asserts span-attribute conformance (real
OTel span id, ``gen_ai.*`` attributes) instead of a frozen field-name set.

FRE-376 Phase 3: the back-compat aliases (``model_id``,
``prompt_tokens``, ``completion_tokens``, ``tokens``, ``cache_write_tokens``)
and the legacy ``litellm_request_*`` event names have been removed. Consumers
must read the canonical names (``model``, ``input_tokens``, ``output_tokens``,
``total_tokens``, ``cache_creation_input_tokens``) and filter on
``event:model_call_completed`` / ``event:model_call_started``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from personal_agent.llm_client.inference_server import mismatched_server
from personal_agent.telemetry.events import (
    INFERENCE_SERVER_MISMATCH,
    MODEL_CALL_COMPLETED,
    MODEL_CALL_STARTED,
)

if TYPE_CHECKING:
    import structlog.stdlib

    from personal_agent.llm_client.prompt_identity import PromptIdentity
    from personal_agent.telemetry.trace import TraceContext


def _identity_fields(*, trace_ctx: TraceContext, span_id: str) -> dict[str, Any]:
    """Return the canonical identity tuple for an emit.

    The ``parent_span_id`` of the emit is the calling context's *current*
    span — by codebase convention :attr:`TraceContext.parent_span_id` is the
    span this context inhabits, so a child operation's parent is its caller's
    ``parent_span_id``. The caller must pass ``trace_ctx`` *as it existed
    before* ``new_span()`` for this to be correct.

    Args:
        trace_ctx: Trace context as passed into the model call (pre-``new_span``).
        span_id: Freshly minted span id for the model call itself.

    Returns:
        A dict with ``trace_id``, ``session_id``, ``span_id``, ``parent_span_id``.
    """
    return {
        "trace_id": trace_ctx.trace_id,
        "session_id": trace_ctx.session_id,
        "span_id": span_id,
        "parent_span_id": trace_ctx.parent_span_id,
    }


def emit_model_call_started(
    *,
    log: structlog.stdlib.BoundLogger,
    role: str,
    model: str,
    endpoint: str,
    provider: str,
    trace_ctx: TraceContext,
    span_id: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Emit the canonical ``model_call_started`` event (ADR-0074 §I2).

    Args:
        log: Bound structlog logger from the calling client module.
        role: ``ModelRole.value`` for the call (``"primary"`` / ``"extractor"`` / …).
        model: Canonical model identifier (e.g. ``"anthropic/claude-sonnet-4-6"``).
        endpoint: URL or provider tag this call dispatches to.
        provider: ADR-0121 catalog provider key (e.g. ``"anthropic"``,
            ``"slm_local"``) — the dimension cost/telemetry records are
            attributed against (ADR-0121 §8, replacing the retired
            ``TraceContext.profile``).
        trace_ctx: Trace context as passed into the call (pre-``new_span``).
        span_id: Newly minted span id for this model call.
        extra: Provider-specific fields to merge into the emit
            (e.g. ``{"budget_role": ..., "reservation_amount": ...}``).
    """
    payload: dict[str, Any] = {
        "model": model,
        "provider": provider,
        "role": role,
        "endpoint": endpoint,
        **_identity_fields(trace_ctx=trace_ctx, span_id=span_id),
    }
    if extra:
        payload.update(extra)
    log.info(MODEL_CALL_STARTED, **payload)


def emit_model_call_completed(
    *,
    log: structlog.stdlib.BoundLogger,
    role: str,
    model: str,
    endpoint: str,
    provider: str,
    trace_ctx: TraceContext,
    span_id: str,
    input_tokens: int | None,
    output_tokens: int | None,
    prompt_identity: PromptIdentity,
    total_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    system_fingerprint: str | None = None,
    response_model: str | None = None,
    inference_server: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Emit the canonical ``model_call_completed`` event (ADR-0074 §I2).

    Args:
        log: Bound structlog logger from the calling client module.
        role: ``ModelRole.value`` for the call.
        model: Canonical model identifier.
        endpoint: URL or provider tag this call dispatched to.
        provider: ADR-0121 catalog provider key (e.g. ``"anthropic"``,
            ``"slm_local"``) — the dimension cost/telemetry records are
            attributed against (ADR-0121 §8, replacing the retired
            ``TraceContext.profile``).
        trace_ctx: Trace context as passed into the call (pre-``new_span``).
        span_id: Span id of the model call (same one used in ``_started``);
            the real OTel model-call span id (ADR-0129 D3 / FRE-1067).
        input_tokens: Prompt token count, when reported by the provider.
        output_tokens: Completion token count, when reported by the provider.
        prompt_identity: Identity of the prompt sent on this call (ADR-0078 D1/D4).
            Flattened into ``prompt_callsite`` / ``prompt_component_ids`` /
            ``prompt_static_prefix_hash`` / ``prompt_dynamic_hash``. Callers that
            lack a named composition derive a fallback so this is never absent.
        total_tokens: Provider-reported total (may differ from input+output
            when cache or reasoning tokens are counted separately).
        cache_read_tokens: Provider-specific cache-read token count.
        system_fingerprint: The engine build the response itself reported
            (llama.cpp puts its build here), or ``None`` when it reported
            none. Never filled from configuration (FRE-1588).
        response_model: The model name the response itself reported, or
            ``None``. Distinct from ``model``, which is the requested name
            that cost rows join on. Never filled from configuration (FRE-1588).
        inference_server: The server that the provider entry names (``llama.cpp`` or
            ``splash``), or ``None``. This is configuration, and it is recorded beside the
            reported ``system_fingerprint``, never in its place (FRE-1972). When the report
            names the other server, one ``inference_server_mismatch`` warning follows.
        extra: Provider-specific fields to merge into the emit
            (e.g. ``{"api_type": ..., "fallback_used": ..., "cost_usd": ...}``).

    Note:
        Carries no ``latency_ms``/``duration_ms`` (ADR-0129 D3 / FRE-1067 AC-9)
        — span duration is intrinsic to the model-call span now, so there is
        no second elapsed-time field to diverge from it. Callers that still
        need wall-clock latency for a durable ledger (e.g. Postgres
        ``api_costs.latency_ms``) compute and record it separately.
    """
    payload: dict[str, Any] = {
        "model": model,
        "provider": provider,
        "role": role,
        "endpoint": endpoint,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cache_read_tokens": cache_read_tokens,
        "system_fingerprint": system_fingerprint,
        "response_model": response_model,
        "inference_server": inference_server,
        "prompt_callsite": prompt_identity.callsite,
        "prompt_component_ids": list(prompt_identity.component_ids),
        "prompt_static_prefix_hash": prompt_identity.static_prefix_hash,
        "prompt_dynamic_hash": prompt_identity.dynamic_hash,
        **_identity_fields(trace_ctx=trace_ctx, span_id=span_id),
    }
    if extra:
        payload.update(extra)
    log.info(MODEL_CALL_COMPLETED, **payload)
    answered_by = mismatched_server(inference_server, system_fingerprint)
    if answered_by is not None:
        log.warning(
            INFERENCE_SERVER_MISMATCH,
            inference_server=inference_server,
            answered_by=answered_by,
            system_fingerprint=system_fingerprint,
            model=model,
            provider=provider,
            role=role,
            **_identity_fields(trace_ctx=trace_ctx, span_id=span_id),
        )
