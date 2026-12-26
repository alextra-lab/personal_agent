"""Observation (trace event) REST endpoints for the Seshat API Gateway.

Exposes Elasticsearch trace data over HTTP under ``/observations/*``.
All endpoints require the ``observations:read`` scope, and each row must belong to the calling
user (FRE-2007, ``gateway/observation_scope.py``): a person reads the rows of its own user, and
the owner also the rows with no user. A server-to-server token with ``observations:read_all``
reads every row.

The router delegates to an Elasticsearch ``AsyncElasticsearch`` client
obtained from ``request.app.state.es_client``.  When the client is not
available (ES not connected) the endpoints return 503.
"""

from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from personal_agent.gateway.auth import TokenInfo, require_scope
from personal_agent.gateway.errors import not_found, service_unavailable
from personal_agent.gateway.observation_scope import (
    ObservationScope,
    observation_scope,
    user_clause,
    visible_rows,
    with_filter,
)
from personal_agent.gateway.rate_limiting import get_rate_limiter
from personal_agent.telemetry.trace import SystemTraceContext

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/observations", tags=["observations"])

# Default Elasticsearch index pattern for request traces
_DEFAULT_INDEX = "agent-logs-*"


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class ObservationQueryRequest(BaseModel):
    """Body for POST /observations/query.

    Attributes:
        filters: Field-level equality filters (e.g. ``{"level": "error"}``).
        time_range: Elasticsearch range shorthand (e.g. ``"now-1h"`` or
            ``"now-7d"``).  Defaults to last 24 hours.
        limit: Maximum number of results (default 20).
    """

    model_config = ConfigDict(frozen=True)

    filters: dict[str, Any] = {}
    time_range: str = "now-24h"
    limit: int = 20


# ---------------------------------------------------------------------------
# Dependency: resolve ES client
# ---------------------------------------------------------------------------


def _get_es(request: Request) -> Any:
    """Resolve the Elasticsearch client from app state.

    Args:
        request: Incoming FastAPI request.

    Returns:
        ``AsyncElasticsearch`` client.

    Raises:
        HTTPException(503): When no client is attached.
    """
    es = getattr(request.app.state, "es_client", None)
    if es is None:
        raise service_unavailable("Elasticsearch client is not available")
    return es


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/recent")
async def get_recent_observations(
    request: Request,
    limit: int = 20,
    token: TokenInfo = Depends(require_scope("observations:read")),  # noqa: B008
    scope: ObservationScope = Depends(observation_scope),  # noqa: B008
) -> list[dict[str, Any]]:
    """Return the most recent trace events from Elasticsearch.

    Args:
        request: FastAPI request (injected).
        limit: Maximum number of trace events to return (default 20).
        token: Validated bearer token with ``observations:read`` scope.
        scope: The rows that the caller may read (FRE-2007).

    Returns:
        List of trace event dicts ordered by timestamp descending.
    """
    get_rate_limiter().check(token)
    es = _get_es(request)
    ctx = SystemTraceContext.new("observation_api")

    log.info(
        "gateway_observations_recent",
        limit=limit,
        token_name=token.name,
        trace_id=ctx.trace_id,
    )

    query: dict[str, Any] = {
        "size": min(limit, 200),
        "sort": [{"@timestamp": {"order": "desc"}}],
        "query": with_filter({"match_all": {}}, await user_clause(request, scope)),
    }

    try:
        resp = await es.search(index=_DEFAULT_INDEX, body=query)
        hits = resp.get("hits", {}).get("hits", [])
        rows = await visible_rows(request, [_flatten_hit(h) for h in hits], scope)
        return rows
    except Exception as exc:
        log.error("gateway_observations_recent_failed", error=str(exc), trace_id=ctx.trace_id)
        raise service_unavailable("Elasticsearch query failed") from exc


@router.get("/{trace_id}")
async def get_observation(
    request: Request,
    trace_id: str,
    token: TokenInfo = Depends(require_scope("observations:read")),  # noqa: B008
    scope: ObservationScope = Depends(observation_scope),  # noqa: B008
) -> dict[str, Any]:
    """Retrieve all trace events for a specific trace ID.

    Args:
        request: FastAPI request (injected).
        trace_id: The trace identifier to look up.
        token: Validated bearer token with ``observations:read`` scope.
        scope: The rows that the caller may read (FRE-2007).

    Returns:
        Dict with ``trace_id`` and ``events`` list.

    Raises:
        HTTPException(404): When no events are found for the trace ID.
    """
    get_rate_limiter().check(token)
    es = _get_es(request)

    log.info("gateway_observations_get", trace_id=trace_id, token_name=token.name)

    query: dict[str, Any] = {
        "query": with_filter({"term": {"trace_id": trace_id}}, await user_clause(request, scope)),
        "sort": [{"@timestamp": {"order": "asc"}}],
        "size": 500,
    }

    try:
        resp = await es.search(index=_DEFAULT_INDEX, body=query)
        hits = resp.get("hits", {}).get("hits", [])
    except Exception as exc:
        log.error("gateway_observations_get_failed", trace_id=trace_id, error=str(exc))
        raise service_unavailable("Elasticsearch query failed") from exc

    events = await visible_rows(request, [_flatten_hit(h) for h in hits], scope)
    if not events:
        # The same answer for a trace that is absent and a trace of another user.
        raise not_found("trace")

    return {"trace_id": trace_id, "events": events}


@router.post("/query")
async def query_observations(
    request: Request,
    body: ObservationQueryRequest,
    token: TokenInfo = Depends(require_scope("observations:read")),  # noqa: B008
    scope: ObservationScope = Depends(observation_scope),  # noqa: B008
) -> list[dict[str, Any]]:
    """Execute a structured query against Elasticsearch trace indices.

    Args:
        request: FastAPI request (injected).
        body: Query parameters (filters, time range, limit).
        token: Validated bearer token with ``observations:read`` scope.
        scope: The rows that the caller may read (FRE-2007).

    Returns:
        List of matching trace event dicts.
    """
    get_rate_limiter().check(token)
    es = _get_es(request)
    ctx = SystemTraceContext.new("observation_api")

    log.info(
        "gateway_observations_query",
        filters=body.filters,
        time_range=body.time_range,
        limit=body.limit,
        token_name=token.name,
        trace_id=ctx.trace_id,
    )

    must_clauses: list[dict[str, Any]] = [{"range": {"@timestamp": {"gte": body.time_range}}}]
    for field_name, value in body.filters.items():
        must_clauses.append({"term": {field_name: value}})

    query: dict[str, Any] = {
        "size": min(body.limit, 500),
        "sort": [{"@timestamp": {"order": "desc"}}],
        "query": with_filter({"bool": {"must": must_clauses}}, await user_clause(request, scope)),
    }

    try:
        resp = await es.search(index=_DEFAULT_INDEX, body=query)
        hits = resp.get("hits", {}).get("hits", [])
        return await visible_rows(request, [_flatten_hit(h) for h in hits], scope)
    except Exception as exc:
        log.error("gateway_observations_query_failed", error=str(exc), trace_id=ctx.trace_id)
        raise service_unavailable("Elasticsearch query failed") from exc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _flatten_hit(hit: dict[str, Any]) -> dict[str, Any]:
    """Flatten an Elasticsearch hit into a flat dict.

    Args:
        hit: Raw Elasticsearch document hit with ``_source``, ``_id``, etc.

    Returns:
        Flat dict with ``_id`` merged into the source document.
    """
    doc: dict[str, Any] = dict(hit.get("_source", {}))
    doc["_id"] = hit.get("_id")
    return doc
