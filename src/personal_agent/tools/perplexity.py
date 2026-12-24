"""Native Perplexity AI tool — Phase 2 of CLI-First Tool Migration (ADR-0028).

Replaces three MCP tools (mcp_perplexity_ask, mcp_perplexity_reason,
mcp_perplexity_research) with a single in-process Python tool using the
Perplexity REST API (OpenAI-compatible chat completions endpoint).
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any, Literal

import httpx

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import record_vendor_cost, vendor_usage_cost_usd
from personal_agent.security import EgressBlockedError, create_guarded_http_client
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

PerplexityQueryCode = Literal[
    "invalid_argument",
    "invalid_mode",
    "not_configured",
    "egress_blocked",
    "upstream_unavailable",
    "upstream_timeout",
    "upstream_failed",
    "upstream_rejected",
    "bad_reply",
]
"""``perplexity_query`` failure codes (ADR-0156 D6.1)."""


class PerplexityQueryError(ToolError[PerplexityQueryCode]):
    """A ``perplexity_query`` failure."""


_RETRY_NEXT = "Call perplexity_query once more; if it fails again, use web_search instead."

# Perplexity model IDs per mode (see https://docs.perplexity.ai/guides/model-cards)
_MODE_TO_MODEL: dict[str, str] = {
    "ask": "sonar",
    "reason": "sonar-reasoning-pro",
    "research": "sonar-deep-research",
}

#: ``api_costs.purpose`` of a Perplexity call (FRE-899, ADR-0120 T0).
_COST_PURPOSE = "perplexity"


def _count(value: object) -> int | None:
    """Return ``value`` when it is a sane token count, else ``None``.

    ``bool`` is an ``int`` subclass and is excluded: a boolean count is never sane. A malformed
    reply (a string, a negative number) must degrade to "no cost row", never raise into a call
    that already succeeded.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _reported_cost_usd(usage: Mapping[str, Any]) -> float | None:
    """Return the cost that Perplexity states in ``usage.cost.total_cost``, when it is usable.

    Perplexity states the list price of the call, with the request fee included.
    """
    cost = usage.get("cost")
    if not isinstance(cost, Mapping):
        return None
    total = cost.get("total_cost")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    if not math.isfinite(total) or total < 0:
        return None
    return float(total)


def _computed_cost_usd(model: str, usage: Mapping[str, Any]) -> float | None:
    """Price the token usage of one call with the rates of the pinned litellm registry.

    The registry rates are USD per token for input, output, citation and reasoning tokens, and
    USD per request (per search query for ``sonar-deep-research``). ``num_search_queries``
    counts the requests; a reply without it counts one, the floor of what Perplexity bills.

    Args:
        model: The Perplexity model id, such as ``"sonar"``.
        usage: The ``usage`` object of the reply.

    Returns:
        The cost in USD, or ``None`` when the token counts are unusable or the registry does
        not know the model.
    """
    prompt_tokens = _count(usage.get("prompt_tokens"))
    completion_tokens = _count(usage.get("completion_tokens"))
    if prompt_tokens is None or completion_tokens is None:
        return None
    priced: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {
            "web_search_requests": _count(usage.get("num_search_queries")) or 1
        },
    }
    for key in ("citation_tokens", "reasoning_tokens"):
        count = _count(usage.get(key))
        if count:
            priced[key] = count
    try:
        return vendor_usage_cost_usd("perplexity", model, priced)
    except Exception as exc:
        log.warning("perplexity_cost_pricing_failed", model=model, error=str(exc))
        return None


async def _record_cost(
    model: str, data: Mapping[str, Any], ctx: TraceContext, latency_ms: int
) -> None:
    """Write one ``api_costs`` row for a successful call, from the ``usage`` of the reply.

    The cost is the one that Perplexity states, or else the token usage priced at the registry
    rates. A reply without usable usage writes no row. This never raises: a cost failure must not
    fail a call that has already been paid for (FRE-899, ADR-0120 T0).

    Args:
        model: The Perplexity model id the call used.
        data: The decoded reply.
        ctx: Trace context that carries the trace and session ids.
        latency_ms: Wall-clock time of the HTTP call in milliseconds.
    """
    try:
        usage = data.get("usage")
        if not isinstance(usage, Mapping):
            log.debug("perplexity_cost_usage_missing", trace_id=ctx.trace_id, model=model)
            return
        cost_usd = _reported_cost_usd(usage)
        source = "reported"
        if cost_usd is None:
            cost_usd = _computed_cost_usd(model, usage)
            source = "computed"
        if cost_usd is None:
            log.debug("perplexity_cost_usage_unusable", trace_id=ctx.trace_id, model=model)
            return
        log.info(
            "perplexity_cost_recorded",
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            model=model,
            cost_usd=cost_usd,
            cost_source=source,
        )
        await record_vendor_cost(
            provider="perplexity",
            model=f"perplexity/{model}",
            # A reported cost is money spent, so a row is written even if a count is unusable.
            tokens=_count(usage.get("prompt_tokens")) or 0,
            output_tokens=_count(usage.get("completion_tokens")) or 0,
            cost_usd=cost_usd,
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            purpose=_COST_PURPOSE,
            latency_ms=latency_ms,
        )
    except Exception as exc:
        log.warning("perplexity_cost_recording_failed", trace_id=ctx.trace_id, error=str(exc))


perplexity_query_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="perplexity_query",
    # FRE-1929: the text of the final prompt review. The answer is background, not a citable
    # source, and it cannot replace a failed web_search. tests/.../test_fre1929_primary_prompt.py
    # compares it with a copy of the reviewed text.
    description=(
        "Use Perplexity to explore a broad question before searching for sources. Its "
        "synthesized answer is background. Each claim needs confirmation from a citable page. "
        "It cannot replace a failed web_search. Do not use it for routine factual lookups (use "
        "web_search: faster and private) or for library API docs (use get_library_docs). "
        "Modes: 'ask' (default, fast), 'reason' (retrieval plus multi-step analysis), "
        "'research' (deep multi-source survey, much slower and costlier — only for broad "
        "comparisons). The query is sent to an external service, and the answer can be wrong; "
        "check the citations. "
        'Examples: perplexity_query(query="What changed in Python 3.13\'s GIL handling?"), '
        'perplexity_query(query="Compare pgvector and Qdrant for 1M vectors", mode="reason").'
    ),
    category="network",
    parameters=[
        ToolParameter(
            name="query",
            type="string",
            description="Question or research prompt to send to Perplexity.",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="mode",
            type="string",
            description=(
                "Query mode: 'ask' (default, fast), 'reason' (analytical), "
                "or 'research' (deep, slow)."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    risk_level="medium",
    allowed_modes=["NORMAL", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=120,
    error_codes=error_codes(PerplexityQueryError),
    truncation_next_action="Ask a narrower question, or use mode='ask' instead of 'research'.",
)


async def perplexity_query_executor(
    query: str = "",
    mode: str | None = None,
    *,
    ctx: TraceContext,
) -> dict[str, Any]:
    """Execute a Perplexity AI query via the REST API.

    Args:
        query: Question or research prompt.
        mode: One of 'ask' (default), 'reason', 'research'.
        ctx: Trace context for structured logging.

    Returns:
        Dict with ``answer``, ``citations``, ``model``, and ``mode`` keys.

    Raises:
        PerplexityQueryError: When the query is empty, the mode is invalid, the API key is
            missing, the egress guard refuses the host, or the API call fails.
    """
    query = (query or "").strip()
    if not query:
        raise PerplexityQueryError(
            "invalid_argument",
            "'query' parameter is required and cannot be empty.",
            retryable=False,
            next_action="Call perplexity_query with a non-empty query.",
        )

    mode = (mode or "ask").strip().lower()
    if mode not in _MODE_TO_MODEL:
        raise PerplexityQueryError(
            "invalid_mode",
            f"Invalid mode '{mode}'. Must be one of: {', '.join(sorted(_MODE_TO_MODEL))}.",
            retryable=False,
            next_action="Call perplexity_query again with mode 'ask', 'reason' or 'research'.",
        )

    api_key = settings.perplexity_api_key
    if not api_key:
        raise PerplexityQueryError(
            "not_configured",
            "Perplexity API key not configured. Set AGENT_PERPLEXITY_API_KEY in your .env file.",
            retryable=False,
            next_action="Perplexity is unavailable on this deployment. Use web_search instead.",
        )

    model = _MODE_TO_MODEL[mode]
    trace_id = ctx.trace_id
    session_id = ctx.session_id

    log.info(
        "perplexity_query_started",
        trace_id=trace_id,
        mode=mode,
        model=model,
        query_preview=query[:120],
    )

    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": query}],
    }

    call_start = time.monotonic()
    try:
        async with create_guarded_http_client(
            timeout=settings.perplexity_timeout_seconds,
        ) as client:
            resp = await client.post(
                f"{settings.perplexity_base_url}/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            )
            if resp.is_error:
                try:
                    body = resp.json()
                    reason = body.get("error", {}).get("message") or str(body)
                except Exception:
                    reason = resp.text[:500]
                msg = f"Perplexity API returned HTTP {resp.status_code}: {reason}"
                log.error(
                    "perplexity_query_http_error",
                    trace_id=trace_id,
                    session_id=session_id,
                    status=resp.status_code,
                )
                transient = resp.status_code == 429 or resp.status_code >= 500
                raise PerplexityQueryError(
                    "upstream_rejected",
                    msg,
                    retryable=transient,
                    next_action=(
                        _RETRY_NEXT
                        if transient
                        else "Do not repeat this call. Use web_search, or tell the user."
                    ),
                )

            data = resp.json()

    except EgressBlockedError as exc:
        log.error(
            "perplexity_query_egress_blocked",
            trace_id=trace_id,
            session_id=session_id,
            reason=exc.reason,
        )
        raise PerplexityQueryError(
            "egress_blocked",
            f"Perplexity API call refused by egress policy: {exc.reason}",
            retryable=False,
            next_action="Perplexity cannot be reached from here. Use web_search instead.",
        ) from exc
    except httpx.ConnectError as exc:
        msg = f"Cannot connect to Perplexity API at {settings.perplexity_base_url}."
        log.error(
            "perplexity_query_connect_failed", trace_id=trace_id, session_id=session_id, error=msg
        )
        raise PerplexityQueryError(
            "upstream_unavailable", msg, retryable=True, next_action=_RETRY_NEXT
        ) from exc
    except httpx.TimeoutException as exc:
        msg = f"Perplexity API request timed out after {settings.perplexity_timeout_seconds}s."
        log.error("perplexity_query_timeout", trace_id=trace_id, session_id=session_id)
        raise PerplexityQueryError(
            "upstream_timeout", msg, retryable=True, next_action=_RETRY_NEXT
        ) from exc
    except httpx.HTTPError as exc:
        log.error(
            "perplexity_query_failed",
            trace_id=trace_id,
            session_id=session_id,
            mode=mode,
            error=str(exc),
            exc_info=True,
        )
        raise PerplexityQueryError(
            "upstream_failed",
            f"Perplexity API request failed: {exc}",
            retryable=True,
            next_action=_RETRY_NEXT,
        ) from exc
    except ValueError as exc:
        log.error(
            "perplexity_query_bad_reply",
            trace_id=trace_id,
            session_id=session_id,
            mode=mode,
            error=str(exc),
        )
        raise PerplexityQueryError(
            "bad_reply",
            "Perplexity API returned a reply that is not JSON.",
            retryable=True,
            next_action=_RETRY_NEXT,
        ) from exc

    if not isinstance(data, dict):
        raise PerplexityQueryError(
            "bad_reply",
            "Perplexity API returned a reply that is not a JSON object.",
            retryable=True,
            next_action=_RETRY_NEXT,
        )

    await _record_cost(model, data, ctx, int((time.monotonic() - call_start) * 1000))

    choices = data.get("choices") or []
    answer = choices[0].get("message", {}).get("content", "") if choices else ""
    citations: list[str] = data.get("citations") or []

    log.info(
        "perplexity_query_completed",
        trace_id=trace_id,
        mode=mode,
        model=model,
        citation_count=len(citations),
    )

    return {
        "answer": answer,
        "citations": citations,
        "model": model,
        "mode": mode,
    }
