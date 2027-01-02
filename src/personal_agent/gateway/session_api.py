"""Session REST endpoints for the Seshat API Gateway.

Exposes PostgreSQL session data over HTTP under ``/sessions/*``.  All
endpoints require the ``sessions:read`` scope **and** a verified Cloudflare
Access identity (ADR-0153 D11). Session rows are scoped to
the resolved user_id so a holder of the bearer token cannot read another
user's data — closes the cross-user data leak fixed in this hotfix.
"""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.config.seshat_effort import (
    EFFORT_LEVELS,
    EffortLevel,
    get_seshat_effort,
    hydrate_effort,
)
from personal_agent.gateway.auth import TokenInfo, require_scope
from personal_agent.gateway.errors import not_found, service_unavailable
from personal_agent.gateway.rate_limiting import get_rate_limiter
from personal_agent.llm_client.message_content import get_text_content
from personal_agent.llm_client.models import ModelConfig, ModelDefinition, ProviderDefinition
from personal_agent.memory.session_digest import SessionDigestView
from personal_agent.service.auth import _get_user_with_display_name, resolve_request_email
from personal_agent.service.models import SessionEffortUpdate, SessionSelectionUpdate
from personal_agent.telemetry.trace import SystemTraceContext, TraceContext

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/sessions", tags=["sessions"])

#: Bound on how long the optional Neo4j digest-hydration enrichment (ADR-0124
#: Phase 1) may take before the previously Neo4j-independent list/get endpoints
#: degrade to no label/digest rather than hang on an unreachable graph.
_DIGEST_HYDRATION_TIMEOUT_SECONDS = 3.0

#: Longest search text that ``GET /sessions?q=`` accepts (FRE-1746). Longer text is a 422.
_SEARCH_QUERY_MAX_LENGTH = 200

#: Sessionless config read (ADR-0121 T5, FRE-920) — no ``/sessions`` prefix,
#: mounted directly under ``/api/v1`` alongside ``router`` so a brand-new
#: conversation (no DB row yet) still has a model-picker read path.
config_router = APIRouter(tags=["config"])

#: Who the caller is (FRE-2025). Mounted directly under ``/api/v1``, like ``config_router``.
identity_router = APIRouter(tags=["identity"])


# ---------------------------------------------------------------------------
# Dependency: resolve DB session factory from app state
# ---------------------------------------------------------------------------


async def _get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Provide an async database session from the app-state factory.

    Args:
        request: Incoming FastAPI request.

    Yields:
        Async SQLAlchemy session.

    Raises:
        HTTPException(503): When no session factory is attached.
    """
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        raise service_unavailable("Database session factory is not available")

    async with factory() as session:
        yield session


async def _require_request_user_id(request: Request, db: AsyncSession) -> UUID:
    """Resolve the authenticated user's UUID from the verified CF Access identity.

    The gateway router's bearer token authorizes *access* to the endpoint
    family; this helper additionally pins each request to one user so the
    bearer-token holder cannot enumerate other users' sessions. Mirrors
    :func:`personal_agent.service.auth.get_request_user` but returns just
    the ``user_id`` (no full ``RequestUser``) so the gateway router stays
    free of FastAPI-only types.

    Args:
        request: Incoming FastAPI request.
        db: Active async SQLAlchemy session for the users-table lookup.

    Returns:
        Stable ``user_id`` UUID for the requester.

    Raises:
        HTTPException(401): When no verified identity is present. The gateway
            never falls back to a default owner — token-only callers are
            rejected outright.
        HTTPException(503): When production JWT verification is not configured.
    """
    email = await resolve_request_email(request, owner_fallback=False)
    user_id, _ = await _get_user_with_display_name(db, email)
    return UUID(str(user_id))


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@identity_router.get("/me")
async def get_me(
    request: Request,
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> dict[str, str]:
    """Return the stable id of the signed-in user (FRE-2025).

    The app ties its offline copy of conversations to this id, so that the copy of one user is never
    shown to another. The id is the ``user_id`` of the ``users`` table. The email and the display
    name never leave this route.

    Args:
        request: FastAPI request (injected).
        token: Validated bearer token with ``sessions:read`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        ``{"user_id": "<uuid>"}``.

    Raises:
        HTTPException(401): When no verified identity is present.
    """
    get_rate_limiter().check(token)
    user_id = await _require_request_user_id(request, db)
    return {"user_id": str(user_id)}


@router.get("")
async def list_sessions(
    request: Request,
    limit: int = 20,
    q: str | None = Query(default=None, max_length=_SEARCH_QUERY_MAX_LENGTH),  # noqa: B008
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> list[dict[str, Any]]:
    """List recent sessions ordered by last activity, or search the caller's sessions.

    Args:
        request: FastAPI request (injected).
        limit: Maximum number of sessions to return (default 20).
        q: Search text (FRE-1746). When it has non-blank text, the list holds the caller's
            sessions whose user or assistant messages contain it, of any age, newest first.
            When it is missing or blank, the list holds the recent sessions.
        token: Validated bearer token with ``sessions:read`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        List of session summary dicts.
    """
    get_rate_limiter().check(token)
    from personal_agent.service.repositories.session_repository import SessionRepository

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api")
    term = (q or "").strip()
    # The search text is the owner's words, so the log holds its length and never the text.
    log.info(
        "gateway_sessions_list",
        limit=limit,
        search_length=len(term),
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )

    repo = SessionRepository(db)
    if term:
        sessions = await repo.search(term, limit, user_id=user_id)
    else:
        sessions = await repo.list_recent(limit, user_id=user_id)
    digest_views = await _fetch_session_digest_views(
        request, [str(s.session_id) for s in sessions], ctx=ctx, user_id=user_id
    )
    return [_session_to_dict(s, digest_views.get(str(s.session_id))) for s in sessions]


@router.get("/{session_id}")
async def get_session(
    request: Request,
    session_id: str,
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> dict[str, Any]:
    """Retrieve a single session by ID.

    Args:
        request: FastAPI request (injected).
        session_id: UUID string of the session.
        token: Validated bearer token with ``sessions:read`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        Session dict.

    Raises:
        HTTPException(422): When ``session_id`` is not a valid UUID.
        HTTPException(404): When the session does not exist.
    """
    get_rate_limiter().check(token)
    from personal_agent.service.repositories.session_repository import SessionRepository

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api", session_id=session_id)
    log.info(
        "gateway_sessions_get",
        session_id=session_id,
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )

    try:
        uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": "session_id must be a valid UUID",
                "status": 422,
            },
        ) from exc

    repo = SessionRepository(db)
    # 404 (not 403) on ownership mismatch — do not confirm existence of
    # other users' sessions.
    session = await repo.get(uuid, user_id=user_id)
    if session is None:
        raise not_found("session")

    digest_views = await _fetch_session_digest_views(request, [str(uuid)], ctx=ctx, user_id=user_id)
    result = _session_to_dict(session, digest_views.get(str(uuid)))
    # FRE-426: server-authoritative context + cost so the PWA status bar is
    # populated on mount / session switch — before the first turn_status of the
    # next turn (kills the "blank meters until I run a turn" gap).
    from sqlalchemy import text as _sql_text  # noqa: PLC0415

    from personal_agent.orchestrator.context_window import (  # noqa: PLC0415
        estimate_messages_tokens,
    )
    from personal_agent.orchestrator.turn_notes import history_with_turn_notes  # noqa: PLC0415

    # FRE-1953: the notes are part of what the model reads, so the estimate counts them.
    result["context_tokens"] = estimate_messages_tokens(
        history_with_turn_notes(list(session.messages or []))
    )

    # ADR-0121 §4: server-authoritative primary model selection + provenance, so
    # a client hydrates the picker on mount (localStorage is a cache, never the
    # authority — invariants 1/5/10). The stored key is run through the §6
    # guardrail so a stale/removed key fail-closes to the default here too.
    from personal_agent.config import load_model_config as _load_model_config  # noqa: PLC0415

    _config = _load_model_config()
    _stored = await _fetch_selections(db, uuid, roles=["primary"], ctx=ctx)
    _resolved_primary, _selection_provenance = _resolve_role_binding(
        "primary", _config, _stored.get("primary")
    )
    result["primary_selection"] = _resolved_primary
    result["selection_provenance"] = _selection_provenance
    # ADR-0157 D2: the stored Seshat effort level, with its provenance.
    result["seshat_effort"], result["effort_provenance"] = _session_effort(session)

    # FRE-943: resolve context_max against this session's actual selection
    # (just resolved above), not the in-turn-only ContextVar that
    # ``executor._resolve_context_max()`` reads — empty on this plain HTTP
    # path, which is why it silently fell back to the role default (e.g.
    # local Qwen's 131K window) for a session actually running cloud Sonnet's
    # 200K.
    result["context_max"] = _resolve_session_context_max(_resolved_primary, _config, ctx=ctx)

    cost_scalar = (
        await db.execute(
            _sql_text("SELECT COALESCE(SUM(cost_usd), 0) FROM api_costs WHERE session_id = :sid"),
            {"sid": uuid},
        )
    ).scalar()
    result["cost_usd"] = float(cost_scalar or 0.0)
    return result


@router.get("/{session_id}/messages")
async def get_session_messages(
    request: Request,
    session_id: str,
    limit: int = 50,
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> list[dict[str, Any]]:
    """Retrieve messages for a session.

    Args:
        request: FastAPI request (injected).
        session_id: UUID string of the session.
        limit: Maximum number of messages to return (default 50).
        token: Validated bearer token with ``sessions:read`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        List of message dicts in chronological order.

    Raises:
        HTTPException(422): When ``session_id`` is not a valid UUID.
        HTTPException(404): When the session does not exist.
    """
    get_rate_limiter().check(token)
    from personal_agent.service.repositories.session_repository import SessionRepository

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api", session_id=session_id)
    log.info(
        "gateway_sessions_get_messages",
        session_id=session_id,
        limit=limit,
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )

    try:
        uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": "session_id must be a valid UUID",
                "status": 422,
            },
        ) from exc

    repo = SessionRepository(db)
    session = await repo.get(uuid, user_id=user_id)
    if session is None:
        raise not_found("session")

    messages: list[dict[str, Any]] = list(session.messages or [])
    if limit > 0:
        messages = messages[-limit:]

    # FRE-426: attach each assistant turn's stored rating so the PWA can render
    # the rating control with the user's previously-submitted score (and the
    # rated-vs-default visual state) across reloads.
    es_client = getattr(request.app.state, "es_client", None)
    await _attach_turn_ratings(messages, es_client, ctx_trace_id=ctx.trace_id)
    await _attach_mid_turn_read(messages, db, user_id, uuid, ctx_trace_id=ctx.trace_id)
    return messages


async def _attach_mid_turn_read(
    messages: list[dict[str, Any]],
    db: AsyncSession,
    user_id: UUID,
    session_id: UUID,
    *,
    ctx_trace_id: str,
) -> None:
    """Say for each message that the owner sent during a turn whether a model call read it.

    FRE-1997, stage 2. The row of the conversation is stored when the turn takes the message,
    before the model call that holds it has returned. The queue row knows the state: ``read_at``
    is set when the call returned. A turn that ended first (Stop, an error, a time-out) leaves it
    unset. The client shows "Seshat read this" only for ``read`` true. A row that the queue no
    longer holds (it is pruned after seven days) counts as read. Best effort: on a failure the
    messages stay unannotated and the client shows them as read.

    Args:
        messages: Message dicts to annotate in place.
        db: The database session.
        user_id: The owner. The queue rows are matched by it too.
        session_id: The session.
        ctx_trace_id: Request trace ID for log correlation.
    """
    from sqlalchemy import text as _sql_text  # noqa: PLC0415

    mid = [m for m in messages if m.get("role") == "user" and m.get("mid_turn") is True]
    wanted: list[UUID] = []
    for m in mid:
        raw = (m.get("metadata") or {}).get("queued_message_ids")
        for value in raw if isinstance(raw, list) else []:
            try:
                wanted.append(UUID(str(value)))
            except ValueError:
                continue
    if not wanted:
        return
    try:
        rows = (
            await db.execute(
                _sql_text(
                    "SELECT id::text AS id, meta->>'read_at' AS read_at "
                    "FROM session_queued_messages "
                    "WHERE session_id = :sid AND user_id = :uid AND id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"sid": session_id, "uid": user_id, "ids": wanted},
            )
        ).all()
    except Exception:
        log.warning("session_messages_read_join_failed", trace_id=ctx_trace_id)
        return
    read = {str(r.id): r.read_at is not None for r in rows}
    for m in mid:
        raw = (m.get("metadata") or {}).get("queued_message_ids")
        ids = [str(i) for i in raw] if isinstance(raw, list) else []
        m["read"] = all(read.get(i, True) for i in ids)


async def _attach_turn_ratings(
    messages: list[dict[str, Any]],
    es_client: Any | None,
    *,
    ctx_trace_id: str,
) -> None:
    """Annotate assistant messages with their stored rating (FRE-426).

    Joins ``user-turn-ratings-*`` by ``trace_id`` in a single query and sets
    ``rating`` on each matching message. Best-effort: on ES miss/unavailable
    the messages are returned unannotated (the control falls back to its
    unrated default).

    Args:
        messages: Message dicts to annotate in place.
        es_client: AsyncElasticsearch client from app state, or None.
        ctx_trace_id: Request trace ID for log correlation.
    """
    if es_client is None:
        return
    trace_ids = [
        str(m["trace_id"]) for m in messages if m.get("role") == "assistant" and m.get("trace_id")
    ]
    if not trace_ids:
        return
    try:
        resp = await es_client.search(
            index="user-turn-ratings-*",
            query={"terms": {"trace_id": trace_ids}},
            size=len(trace_ids),
            _source=["trace_id", "rating"],
        )
    except Exception:
        log.warning("session_messages_rating_join_failed", trace_id=ctx_trace_id)
        return
    by_trace: dict[str, int] = {}
    for hit in resp.get("hits", {}).get("hits", []):
        src = hit.get("_source", {})
        tid = src.get("trace_id")
        rating = src.get("rating")
        if isinstance(tid, str) and isinstance(rating, int):
            by_trace[tid] = rating
    for m in messages:
        # Only the assistant turn is rateable; the user message in the same turn
        # shares the trace_id, so guard on role to avoid tagging it.
        if m.get("role") != "assistant":
            continue
        tid = m.get("trace_id")
        if isinstance(tid, str) and tid in by_trace:
            m["rating"] = by_trace[tid]


# ---------------------------------------------------------------------------
# Model selection resolution — shared by GET /{id} and GET /{id}/config
# (ADR-0121 §3/§4, FRE-918)
# ---------------------------------------------------------------------------


def _resolve_role_binding(
    role: str,
    config: ModelConfig,
    stored: str | None,
    *,
    primary_stored: str | None = None,
) -> tuple[str, str]:
    """Resolve a session's effective deployment for ``role``, plus provenance.

    Generalizes the primary-only hydration ``get_session`` used before FRE-918
    to any role. ADR-0121 T5 (FRE-920) retired the ExecutionProfile bridge this
    used to fall back to — ``service/app.py``'s legacy ``POST /chat`` endpoint
    now always writes a selection-store row (on an explicit ``model`` or on
    first turn for a brand-new session), so a missing row degrades straight to
    the binding default rather than needing a profile-shaped stand-in.

    Order: stored selection (open roles in ``TURN_SELECTED_ROLES`` only, guardrailed)
    -> binding default. A stored row for another role is ignored, as a turn ignores it.

    Provenance is deliberately binary (``"server-hydrated"`` / ``"default"``),
    matching this endpoint family's existing, tested contract.

    Takes an already-fetched ``stored`` value rather than querying the
    selection store itself — callers batch the DB read once per session
    (:meth:`SessionModelSelectionRepository.get_all`) instead of once per role,
    so this is a pure function, trivially safe to call for a pinned role too
    (it is simply ignored: ``binding.open`` gates whether ``stored`` is
    honoured, matching AC-4a even when a row exists for a pinned role).

    A role bound to ``inherit`` (ADR-0145 D1, today ``sub_agent``) resolves to the
    session's primary. ``resolve_inherited_deployment`` reads the in-turn selection
    ContextVar, which is empty in a config request, so this function resolves the
    primary from ``primary_stored`` itself (FRE-1702 AC-6). A turn is not affected: it
    sets the ContextVar.

    Args:
        role: The role to resolve.
        config: The loaded catalog.
        stored: This role's already-fetched selection-store value, or
            ``None`` when no row exists (or the batched read failed).
        primary_stored: The session's stored ``primary`` selection, or ``None``. Read
            only for a role bound to ``inherit``.

    Returns:
        ``(resolved_deployment_key, provenance)``.
    """
    from personal_agent.config.model_loader import (  # noqa: PLC0415
        TURN_SELECTED_ROLES,
        resolve_selected_deployment,
    )
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT  # noqa: PLC0415

    binding = config.roles.get(role)
    inherits = binding is not None and binding.deployment == INHERIT_DEPLOYMENT
    # FRE-1701: a stored row counts only for a role whose selection a turn reads.
    if binding is not None and binding.open and role in TURN_SELECTED_ROLES and stored is not None:
        resolved = resolve_selected_deployment(role, stored, config)
        if resolved == stored:
            return resolved, "server-hydrated"
        if not inherits:
            return resolved, "default"

    if inherits:
        primary = resolve_selected_deployment("primary", primary_stored, config)
        provenance = (
            "server-hydrated"
            if primary_stored is not None and primary == primary_stored
            else "default"
        )
        return primary, provenance

    return resolve_selected_deployment(role, None, config), "default"


def _resolve_session_context_max(model_key: str, config: ModelConfig, *, ctx: TraceContext) -> int:
    """Resolve the context window for a session's actual selected model (FRE-943).

    Unlike the in-turn ``executor._resolve_context_max`` — a best-effort
    telemetry helper that degrades to ``settings.context_window_max_tokens``
    on any failure — this surfaces a resolution failure instead of serving a
    plausible-looking wrong number. ``model_key`` is expected to already be
    guardrailed (:func:`_resolve_role_binding` never returns an off-catalog
    key), so a ``None`` definition here means the role's own binding default
    names no catalog deployment — a real catalog misconfiguration, not a
    transient condition to mask.

    Args:
        model_key: The session's resolved primary deployment key.
        config: The loaded model catalog.
        ctx: Trace context for the failure log.

    Returns:
        The resolved model's context length.

    Raises:
        HTTPException: 500 when ``model_key`` names no catalog deployment.
    """
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415

    _, model_def = resolve_role_target("primary", model_key=model_key, config=config)
    if model_def is None:
        log.error(
            "context_max_resolve_failed",
            model_key=model_key,
            trace_id=ctx.trace_id,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "context_max_unresolved",
                "message": f"primary selection {model_key!r} has no catalog context_length",
                "status": 500,
            },
        )
    return model_def.context_length


async def _fetch_selections(
    db: AsyncSession, session_uuid: UUID, *, roles: list[str] | None, ctx: TraceContext
) -> dict[str, str]:
    """Fetch a session's stored selections, degrading to empty on a store failure.

    Args:
        db: Async SQLAlchemy session.
        session_uuid: The session's UUID.
        roles: When a single role is needed, ``[role]`` fetches just that row
            (matches the pre-FRE-918 single-query cost for ``get_session``).
            ``None`` batches every role in one query
            (:meth:`SessionModelSelectionRepository.get_all`), avoiding an
            N-role fan-out of round trips.
        ctx: The request's trace context, threaded into the failure log so a
            selection-store degradation is correlatable (ADR-0074).

    Returns:
        ``{role: deployment_key}`` for whatever rows exist; ``{}`` on a store
        read failure (e.g. migration lag before table 0020 exists) so callers
        degrade to binding defaults rather than 500ing.
    """
    from personal_agent.service.repositories.session_model_selection_repository import (  # noqa: PLC0415, E501
        SessionModelSelectionRepository,
    )

    repo = SessionModelSelectionRepository(db)
    try:
        if roles is not None:
            (role,) = roles
            value = await repo.get(session_uuid, role)
            return {} if value is None else {role: value}
        return await repo.get_all(session_uuid)
    except Exception as exc:  # noqa: BLE001 — availability guard (migration lag)
        log.warning(
            "selection_store_hydration_failed",
            session_id=str(session_uuid),
            requested_roles=roles,  # `roles` is a number in the log index (FRE-1991)
            error=str(exc),
            trace_id=ctx.trace_id,
        )
        return {}


async def _fetch_session_digest_views(
    request: Request, session_ids: list[str], *, ctx: TraceContext, user_id: UUID
) -> dict[str, SessionDigestView]:
    """Fetch label+digest views for a page of sessions, degrading to {} on any failure.

    Mirrors :func:`_fetch_selections`'s degrade-gracefully contract. The read is
    additionally time-bounded: this endpoint was previously Neo4j-independent, so
    an unreachable (not merely erroring) graph must not hang it.

    Args:
        request: Incoming FastAPI request (for app-state ``knowledge_graph``).
        session_ids: Postgres session ids on the current page.
        ctx: Trace context for correlation.
        user_id: The caller (FRE-674): the graph read checks the owner of each session again.

    Returns:
        ``{session_id: SessionDigestView}``; empty when the graph is disabled,
        unavailable, too slow, or the read fails — callers degrade to no
        label/digest rather than 500ing.
    """
    kg = getattr(request.app.state, "knowledge_graph", None)
    if kg is None or not session_ids:
        return {}
    try:
        views: dict[str, SessionDigestView] = await asyncio.wait_for(
            kg.get_session_digest_views(
                session_ids, trace_id=ctx.trace_id, user_id=user_id, authenticated=True
            ),
            timeout=_DIGEST_HYDRATION_TIMEOUT_SECONDS,
        )
        return views
    except Exception as exc:  # noqa: BLE001 — availability guard; also catches TimeoutError
        log.warning(
            "session_digest_view_hydration_failed",
            session_ids=session_ids,
            error=str(exc),
            trace_id=ctx.trace_id,
        )
        return {}


def _deployment_view(
    key: str, model: ModelDefinition, config: ModelConfig, *, role: str | None = None
) -> dict[str, Any]:
    """Build the picker-facing view of a single catalog deployment.

    Args:
        key: The deployment's catalog key.
        model: The deployment's ``ModelDefinition``.
        config: The loaded catalog (for ``placement_of``).
        role: The role whose candidate list holds this entry. With it, the view says
            whether the role is answered by the hosted fallback of this local entry now
            (FRE-2048). Without it, the view never says so.

    Returns:
        A JSON-serializable dict of the deployment's picker-relevant fields.
    """
    from personal_agent.config.model_loader import active_fallback_target  # noqa: PLC0415

    fallback_key = active_fallback_target(role, key, config) if role is not None else None
    return {
        "key": key,
        "id": model.id,
        "provider": model.provider,
        "placement": config.placement_of(key).value,
        "kind": model.kind.value,
        "status": model.status,
        "summary": model.summary,
        "context_length": model.context_length,
        "max_tokens": model.max_tokens,
        "supports_vision": model.supports_vision,
        "supports_pdf_document": model.supports_pdf_document,
        "input_cost_per_token": model.input_cost_per_token,
        "output_cost_per_token": model.output_cost_per_token,
        # ADR-0157 D5: the selector shows a level's mode only when the deployment declares it.
        "modes": list(model.modes),
        # FRE-2048: set while the role is answered by the hosted fallback of this local entry.
        # The server decides, with the same function that switches the call.
        "in_fallback": fallback_key is not None,
        "fallback_provider": config.models[fallback_key].provider if fallback_key else None,
    }


def _effort_levels() -> dict[EffortLevel, str | None]:
    """Return the catalog mode that each Seshat effort level requests (ADR-0157 D1, D5).

    The effort selector pairs this with each candidate's ``modes``: a level shows its mode when
    the selected deployment declares it, and "model default" when it does not.

    Returns:
        A mapping from each level to the mode name it requests, or ``None`` when the level
        requests the deployment's ``default_mode``.
    """
    levels = get_seshat_effort().levels
    return {name: levels[name].primary_mode for name in EFFORT_LEVELS}


def _provider_view(key: str, provider: ProviderDefinition, available: bool) -> dict[str, Any]:
    """Build the observe-view row for a single provider.

    Args:
        key: The provider's catalog key.
        provider: The ``ProviderDefinition``.
        available: This provider's live/config availability (ADR-0121 §3).

    Returns:
        A JSON-serializable dict of the provider's observe-view fields.
    """
    return {
        "key": key,
        "placement": provider.placement.value,
        "available": available,
        "summary": provider.summary,
        "max_concurrency": provider.max_concurrency,
    }


@router.get("/{session_id}/config")
async def get_session_config(
    request: Request,
    session_id: str,
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> dict[str, Any]:
    """Return the model-picker + observe-view read payload (ADR-0121 §3 / FRE-918).

    For every declared role: whether it is ``open`` or pinned, the effective
    resolved binding for **this session** (selection-applied — AC-9 slice:
    "what the next turn will actually use"), and for open roles the currently
    available, kind-compatible candidate list (AC-5). Also returns the
    provider table with placement and live-checked availability.

    404s until the session's first DB row exists (created on first message).
    A brand-new conversation has no row yet — use the sessionless
    ``GET /api/v1/config`` (:func:`get_config`) for that case; it returns the
    same ``roles``/``providers`` shape and resolves the same per-role
    ``resolved``/``provenance`` against no stored selection (FRE-938), so the
    two endpoints agree on what a role's default is by construction.

    Args:
        request: FastAPI request (injected).
        session_id: UUID string of the session.
        token: Validated bearer token with ``sessions:read`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        ``{"session_id": ..., "roles": {role: {"open", "resolved",
        "provenance", "candidates"?}}, "providers": [...], "seshat_effort",
        "effort_provenance", "effort_levels": {level: mode | None}}``.

    Raises:
        HTTPException(422): When ``session_id`` is not a valid UUID.
        HTTPException(404): When the session does not exist or is owned by
            another user.
    """
    get_rate_limiter().check(token)
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.config import settings as _settings  # noqa: PLC0415
    from personal_agent.config.model_loader import role_candidates  # noqa: PLC0415
    from personal_agent.llm_client.offered_models import is_cloud_model_listed  # noqa: PLC0415
    from personal_agent.llm_client.provider_health import (  # noqa: PLC0415
        check_all_providers,
        check_local_served_ids,
    )
    from personal_agent.service.repositories.session_repository import SessionRepository

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api", session_id=session_id)

    try:
        uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": "session_id must be a valid UUID",
                "status": 422,
            },
        ) from exc

    session = await SessionRepository(db).get(uuid, user_id=user_id)
    if session is None:
        raise not_found("session")

    config = load_model_config()
    availability, served_model_ids = await asyncio.gather(
        check_all_providers(config, _settings, trace_id=ctx.trace_id),
        check_local_served_ids(config, trace_id=ctx.trace_id),
    )
    stored_selections = await _fetch_selections(db, uuid, roles=None, ctx=ctx)

    roles: dict[str, Any] = {}
    for role, binding in config.roles.items():
        resolved, provenance = _resolve_role_binding(
            role,
            config,
            stored_selections.get(role),
            primary_stored=stored_selections.get("primary"),
        )
        entry: dict[str, Any] = {
            "open": binding.open,
            "resolved": resolved,
            "provenance": provenance,
        }
        if binding.open:
            entry["candidates"] = [
                _deployment_view(key, config.models[key], config, role=role)
                for key in role_candidates(
                    role,
                    config,
                    availability,
                    served_model_ids=served_model_ids,
                    is_listed=lambda k: is_cloud_model_listed(k, config),
                )
            ]
        roles[role] = entry

    providers = [
        _provider_view(key, provider, availability.get(key, False))
        for key, provider in config.providers.items()
    ]

    log.info(
        "gateway_sessions_get_config",
        session_id=session_id,
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )
    seshat_effort, effort_provenance = _session_effort(session)
    return {
        "session_id": session_id,
        "roles": roles,
        "providers": providers,
        "seshat_effort": seshat_effort,
        "effort_provenance": effort_provenance,
        "effort_levels": _effort_levels(),
    }


@config_router.get("/config")
async def get_config(
    token: TokenInfo = Depends(require_scope("sessions:read")),  # noqa: B008
) -> dict[str, Any]:
    """Return the sessionless model-picker + observe-view read payload (ADR-0121 T5, FRE-920).

    A brand-new conversation has no session row yet — both
    ``GET /{session_id}/config`` and ``PATCH /{session_id}/selection`` 404
    before the first message creates one (codex plan-review finding). This
    endpoint serves the same ``roles``/``providers`` shape: for every
    declared role, whether it is ``open`` or pinned, its resolved deployment
    (there being no stored selection to apply, this is always the role's
    catalog default — FRE-938) and, for open roles, the currently available
    candidate list (AC-5); the provider table with placement and
    live-checked availability.

    Args:
        token: Validated bearer token with ``sessions:read`` scope.

    Returns:
        ``{"roles": {role: {"open", "resolved", "provenance", "candidates"?}},
        "providers": [...], "effort_levels": {level: mode | None}}`` — the same shape as
        ``GET /{session_id}/config`` minus the stored effort level;
        ``provenance`` is always ``"default"`` here since there is no session
        to hydrate a stored selection from.
    """
    get_rate_limiter().check(token)
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.config import settings as _settings  # noqa: PLC0415
    from personal_agent.config.model_loader import role_candidates  # noqa: PLC0415
    from personal_agent.llm_client.offered_models import is_cloud_model_listed  # noqa: PLC0415
    from personal_agent.llm_client.provider_health import (  # noqa: PLC0415
        check_all_providers,
        check_local_served_ids,
    )

    ctx = SystemTraceContext.new("session_api")
    config = load_model_config()
    availability, served_model_ids = await asyncio.gather(
        check_all_providers(config, _settings, trace_id=ctx.trace_id),
        check_local_served_ids(config, trace_id=ctx.trace_id),
    )

    roles: dict[str, Any] = {}
    for role, binding in config.roles.items():
        resolved, provenance = _resolve_role_binding(role, config, None)
        entry: dict[str, Any] = {
            "open": binding.open,
            "resolved": resolved,
            "provenance": provenance,
        }
        if binding.open:
            entry["candidates"] = [
                _deployment_view(key, config.models[key], config, role=role)
                for key in role_candidates(
                    role,
                    config,
                    availability,
                    served_model_ids=served_model_ids,
                    is_listed=lambda k: is_cloud_model_listed(k, config),
                )
            ]
        roles[role] = entry

    providers = [
        _provider_view(key, provider, availability.get(key, False))
        for key, provider in config.providers.items()
    ]

    log.info("gateway_config_get", token_name=token.name, trace_id=ctx.trace_id)
    return {"roles": roles, "providers": providers, "effort_levels": _effort_levels()}


@router.patch("/{session_id}/selection")
async def update_session_selection(
    request: Request,
    session_id: str,
    body: SessionSelectionUpdate,
    token: TokenInfo = Depends(require_scope("sessions:write")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> dict[str, Any]:
    """Set a session's server-owned model selection (ADR-0121 §4 / FRE-917).

    The canonical write path for the model picker that replaces the Path pill —
    the selection-store analog of :func:`update_session_profile`. The write is
    guarded two ways (ADR-0121 §6): the ``(role, deployment_key)`` is validated
    server-side **before any storage** (an ``open`` role naming a valid,
    kind-compatible catalog key — a pinned role or non-catalog/wrong-kind key is
    rejected 422), and the write is scoped to the authenticated user so a token
    holder cannot mutate another user's session (404 on mismatch). The change is
    persisted and emitted to the single active client as a ``session_selection``
    STATE_DELTA (ADR-0075).

    Args:
        request: FastAPI request (injected).
        session_id: UUID string of the session.
        body: The role and deployment key to select.
        token: Validated bearer token with ``sessions:write`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        The session dict (unchanged shape; the stored selection is the effect).

    Raises:
        HTTPException(422): When ``session_id`` is not a valid UUID, the role is not
            in ``TURN_SELECTED_ROLES`` (no turn reads its selection, FRE-1701), or the
            ``(role, deployment_key)`` is not a permitted selection.
        HTTPException(404): When the session does not exist or is owned by
            another user.
    """
    get_rate_limiter().check(token)
    from personal_agent.config import load_model_config
    from personal_agent.config.model_loader import TURN_SELECTED_ROLES, is_selectable_binding
    from personal_agent.service.repositories.session_model_selection_repository import (
        SessionModelSelectionRepository,
    )
    from personal_agent.service.repositories.session_repository import SessionRepository
    from personal_agent.transport.agui.transport import emit_session_selection

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api", session_id=session_id)

    try:
        uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": "session_id must be a valid UUID",
                "status": 422,
            },
        ) from exc

    # FRE-1701: refuse a role whose stored selection no turn reads, so the store never
    # holds a choice that shows on /observe and changes nothing.
    if body.role not in TURN_SELECTED_ROLES:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": f"no turn reads a session selection for role '{body.role}'",
                "status": 422,
            },
        )

    # §6 server-side validation BEFORE any storage: reject a pinned role or a
    # non-catalog / wrong-kind key (never trust the client).
    if not is_selectable_binding(body.role, body.deployment_key, load_model_config()):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": (
                    f"'{body.deployment_key}' is not a selectable model for role '{body.role}'"
                ),
                "status": 422,
            },
        )

    # Ownership: a user-scoped read returns None for a wrong owner → 404, leaving
    # the stored value untouched (the write below never runs).
    session = await SessionRepository(db).get(uuid, user_id=user_id)
    if session is None:
        raise not_found("session")

    await SessionModelSelectionRepository(db).upsert(
        session_id=uuid, role=body.role, deployment_key=body.deployment_key
    )
    await emit_session_selection(
        session_id=session_id, role=body.role, deployment_key=body.deployment_key
    )
    log.info(
        "gateway_sessions_set_selection",
        session_id=session_id,
        role=body.role,
        deployment_key=body.deployment_key,
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )
    return _session_to_dict(session)


@router.patch("/{session_id}/effort")
async def update_session_effort(
    request: Request,
    session_id: str,
    body: SessionEffortUpdate,
    token: TokenInfo = Depends(require_scope("sessions:write")),  # noqa: B008
    db: AsyncSession = Depends(_get_db),  # noqa: B008
) -> dict[str, Any]:
    """Set a session's Seshat effort level (ADR-0157 D2).

    The level change is a write, under ADR-0121 §4's invariants: the body is one of the three
    levels (422 otherwise, before any read), the write is scoped to the authenticated user
    (404 on a mismatch, nothing written), and the change is emitted to the single active
    client as a ``session_effort`` STATE_DELTA. A turn already running keeps the level it
    launched with; the change applies from the next turn (invariant 7).

    Args:
        request: FastAPI request (injected).
        session_id: UUID string of the session.
        body: The new level.
        token: Validated bearer token with ``sessions:write`` scope.
        db: Async SQLAlchemy session (injected).

    Returns:
        The session dict with ``seshat_effort`` and ``effort_provenance``.

    Raises:
        HTTPException(422): When ``session_id`` is not a valid UUID or the level is unknown.
        HTTPException(404): When the session does not exist or is owned by another user.
    """
    get_rate_limiter().check(token)
    from personal_agent.service.repositories.session_repository import SessionRepository
    from personal_agent.transport.agui.transport import emit_session_effort

    user_id = await _require_request_user_id(request, db)
    ctx = SystemTraceContext.new("session_api", session_id=session_id)

    try:
        uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_parameter",
                "message": "session_id must be a valid UUID",
                "status": 422,
            },
        ) from exc

    session = await SessionRepository(db).set_effort(
        uuid, user_id=user_id, seshat_effort=body.seshat_effort
    )
    if session is None:
        raise not_found("session")

    await emit_session_effort(session_id=session_id, seshat_effort=body.seshat_effort)
    # FRE-1815: the new level has its own prompt start. Read it before the next question.
    try:
        from personal_agent.orchestrator.prefix_warmup import schedule_prefix_warmup

        schedule_prefix_warmup(
            session_id=session_id,
            user_id=user_id,
            effort_level=body.seshat_effort,
            trigger="effort_change",
        )
    except Exception as exc:  # a warm-up fault must never fail the level change
        log.warning(
            "prefix_warmup_trigger_failed",
            session_id=session_id,
            trigger="effort_change",
            error_type=type(exc).__name__,
            trace_id=ctx.trace_id,
        )
    log.info(
        "gateway_sessions_set_effort",
        session_id=session_id,
        seshat_effort=body.seshat_effort,
        token_name=token.name,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )
    result = _session_to_dict(session)
    result["seshat_effort"], result["effort_provenance"] = _session_effort(session)
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_title(messages: list[dict[str, Any]]) -> str | None:
    """Derive a session title from the first user message.

    Args:
        messages: List of message dicts from the session.

    Returns:
        First 60 characters of the first user message, with a trailing
        ellipsis when truncated, or ``None`` when no user message exists.
    """
    for msg in messages:
        if msg.get("role") == "user" and msg.get("content"):
            text = get_text_content(msg["content"]).strip()
            if text:
                return text[:60] + ("…" if len(text) > 60 else "")
    return None


def _session_effort(session: Any) -> tuple[EffortLevel, str]:
    """Return a session's stored Seshat effort level and its provenance (ADR-0157 D2).

    Args:
        session: SQLAlchemy ``SessionModel`` instance.

    Returns:
        See :func:`~personal_agent.config.seshat_effort.hydrate_effort`.
    """
    return hydrate_effort(getattr(session, "seshat_effort", None))


def _session_activity(session_id: str) -> str:
    """Name what a session does now, from what the server already holds (FRE-1998 part C).

    Args:
        session_id: The session id.

    Returns:
        ``waits`` when a card waits for the owner, ``works`` when a turn runs, else ``idle``. A
        waiting card wins: a turn that waits for the owner needs the owner.
    """
    from personal_agent.transport.agui.turn_state import turn_start_seq  # noqa: PLC0415
    from personal_agent.transport.agui.ws_endpoint import session_has_pending_card  # noqa: PLC0415

    if session_has_pending_card(session_id):
        return "waits"
    return "works" if turn_start_seq(session_id) is not None else "idle"


def _last_answer_at(messages: list[dict[str, Any]]) -> str | None:
    """Return the time of the last assistant message, or ``None`` (FRE-1998 part C).

    Args:
        messages: The stored messages of the session.

    Returns:
        The stored timestamp text of the newest assistant message, or ``None`` when there is no
        answer or the answer has no timestamp.
    """
    for message in reversed(messages):
        if message.get("role") == "assistant":
            stamp = message.get("timestamp")
            return stamp if isinstance(stamp, str) else None
    return None


def _session_to_dict(session: Any, digest_view: SessionDigestView | None = None) -> dict[str, Any]:
    """Serialise a ``SessionModel`` to a plain dict.

    Args:
        session: SQLAlchemy ``SessionModel`` instance.
        digest_view: The session's Neo4j-sourced label/digest projection
            (ADR-0124 Phase 1), when already fetched by the caller. ``None``
            (the default) yields ``session_label``/``session_digest`` both
            ``None`` — the shape every pre-Phase-1 caller of this helper keeps.

    Returns:
        Dict with serialised session fields including a derived ``title`` and
        the Phase-1 ``session_label``/``session_digest`` fields.
    """
    msgs = list(session.messages or [])
    session_id = str(session.session_id)
    return {
        "session_id": session_id,
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "last_active_at": session.last_active_at.isoformat() if session.last_active_at else None,
        "mode": session.mode,
        "channel": session.channel,
        "message_count": len(msgs),
        # A message that the owner sent during a turn (FRE-1997, key ``mid_turn``) is not a turn.
        "turn_count": sum(1 for m in msgs if m.get("role") == "user" and not m.get("mid_turn")),
        "title": _extract_title(msgs),
        "session_label": digest_view.label if digest_view else None,
        "session_digest": digest_view.digest_text if digest_view else None,
        "activity": _session_activity(session_id),
        "last_answer_at": _last_answer_at(msgs),
        # FRE-674: the value of the conversation, fixed at the first message.
        "visibility": getattr(session, "visibility", None) or "private",
    }
