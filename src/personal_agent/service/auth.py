"""Inbound user identity resolution via Cloudflare Access (ADR-0064, ADR-0153 D11).

With gateway_auth_enabled=True, the email comes from the verified claim of the
Cf-Access-Jwt-Assertion JWT and maps to a stable user_id UUID in the Postgres
users table. The plaintext Cf-Access-Authenticated-User-Email header is read
only in dev mode (gateway_auth_enabled=False), which also falls back to the
deployment owner identity when no header is present.
"""

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncGenerator
from uuid import UUID

import structlog
from fastapi import HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.config.settings import get_settings
from personal_agent.service.cf_access_jwt import CFAccessVerifierError, get_main_app_verifier
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.service.models import UserModel
from personal_agent.telemetry.trace import SystemTraceContext

log = structlog.get_logger(__name__)
settings = get_settings()

_CF_EMAIL_HEADER = "cf-access-authenticated-user-email"
_CF_JWT_HEADER = "cf-access-jwt-assertion"
_jwt_identity_logged = False

#: The routes a probe identity may call (FRE-1886), as ``(method, path)``. Everything else,
#: every route that could read memory included, is refused with 403. The allow-list sits in the
#: resolver, because three routers do not use ``get_request_user``. It matches the URL path, not
#: the route template: FastAPI reports a template without the router prefix, so the template
#: ``/sessions`` of the gateway router (``/api/v1/sessions``) would equal the main app's.
PROBE_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/chat"),
        ("POST", "/chat/stream"),
        ("POST", "/sessions"),
        ("GET", "/sessions"),
        # The answer of a turn comes over the WebSocket. The route scopes the ticket to a
        # session of the caller (404 otherwise), and the ticket binds to that session (FRE-1887).
        ("POST", "/api/ws-ticket"),
    }
)
#: The probe's own session: ``GET`` and ``PATCH`` of one session id. The repository scopes the
#: row to the caller, so a probe reaches no other user's session.
_PROBE_SESSION_PATH = re.compile(r"^/sessions/[^/]+$")
_PROBE_SESSION_METHODS = frozenset({"GET", "PATCH"})


def is_probe_email(email: str) -> bool:
    """Return whether ``email`` is the configured probe identity (FRE-1886).

    Args:
        email: A resolved, verified email.

    Returns:
        ``True`` when ``probe_user_email`` is set and equals ``email``, ignoring case.
        ``False`` when no probe identity is configured.
    """
    probe = settings.probe_user_email.strip().lower()
    return bool(probe) and email.strip().lower() == probe


@dataclass(frozen=True)
class RequestUser:
    """Resolved identity for the current HTTP request.

    Attributes:
        user_id: Stable UUID from the users table. Use this as the FK
            for ownership checks — emails may change.
        email: Verified CF Access email for logging/display only.
        display_name: Human-readable name from the users table (nullable).
            Falls back to None when the users row has no display_name set.
        is_probe: Property. ``True`` when the email is the configured probe identity.
    """

    user_id: UUID
    email: str
    display_name: str | None = None

    @property
    def is_probe(self) -> bool:
        """Whether this is the automated test identity (FRE-1886).

        Derived from the resolved email, never stored, so no constructor argument, request
        field or header can set it, and a ``RequestUser`` built from a WebSocket ticket cannot
        lose it.
        """
        return is_probe_email(self.email)


@asynccontextmanager
async def _get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Internal async context manager for a short-lived DB session."""
    async with AsyncSessionLocal() as session:
        yield session


async def get_or_create_user_by_email(db: AsyncSession, email: str) -> UUID:
    """Return the user_id for email, creating a new user row if needed.

    This is an upsert: first attempt a SELECT; on miss INSERT with RETURNING.
    Idempotent — concurrent calls with the same email converge on the same UUID
    because email has a UNIQUE constraint.

    Args:
        db: Active async SQLAlchemy session.
        email: Verified CF Access email (lowercase).

    Returns:
        Stable UUID for this email.
    """
    result = await db.execute(select(UserModel.user_id).where(UserModel.email == email.lower()))
    existing = result.scalar_one_or_none()
    if existing is not None:
        return existing

    insert_result = await db.execute(
        text(
            "INSERT INTO users (user_id, email, created_at) "
            "VALUES (gen_random_uuid(), :email, :now) "
            "ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email "
            "RETURNING user_id"
        ),
        {"email": email.lower(), "now": datetime.now(timezone.utc)},
    )
    user_id: UUID = insert_result.scalar_one()
    await db.commit()
    return user_id


async def upsert_display_name_for_email(db: AsyncSession, email: str, display_name: str) -> UUID:
    """Ensure user row exists and set display_name if still unset or default.

    Coalesce rule: only writes display_name when the existing value is NULL or
    equals the email local-part (meaning it was never enriched by entity extraction).
    Idempotent — safe to call on every startup.

    Args:
        db: Active async SQLAlchemy session.
        email: CF Access email (will be lowercased).
        display_name: Human-readable name to seed.

    Returns:
        Stable UUID for this email.
    """
    email = email.lower()
    local_part = email.split("@")[0]

    result = await db.execute(
        select(UserModel.user_id, UserModel.display_name).where(UserModel.email == email)
    )
    row = result.one_or_none()

    if row is not None:
        user_id: UUID = row.user_id
        existing_name: str | None = row.display_name
        if existing_name is None or existing_name == local_part:
            await db.execute(
                text("UPDATE users SET display_name = :dn WHERE user_id = :uid"),
                {"dn": display_name, "uid": str(user_id)},
            )
            await db.commit()
        return user_id

    # Row does not exist — insert with display_name already set.
    insert_result = await db.execute(
        text(
            "INSERT INTO users (user_id, email, display_name, created_at) "
            "VALUES (gen_random_uuid(), :email, :dn, :now) "
            "ON CONFLICT (email) DO UPDATE "
            "  SET display_name = EXCLUDED.display_name "
            "  WHERE users.display_name IS NULL "
            "     OR users.display_name = :local_part "
            "RETURNING user_id"
        ),
        {
            "email": email,
            "dn": display_name,
            "now": datetime.now(timezone.utc),
            "local_part": local_part,
        },
    )
    inserted_user_id: UUID = insert_result.scalar_one()
    await db.commit()
    return inserted_user_id


async def _get_user_with_display_name(db: AsyncSession, email: str) -> tuple[UUID, str | None]:
    """Resolve (user_id, display_name) for email, creating the row if needed.

    Args:
        db: Active async SQLAlchemy session.
        email: Verified CF Access email (lowercase).

    Returns:
        Tuple of (stable user_id UUID, display_name or None).
    """
    result = await db.execute(
        select(UserModel.user_id, UserModel.display_name).where(UserModel.email == email.lower())
    )
    row = result.one_or_none()
    if row is not None:
        return row.user_id, row.display_name

    insert_result = await db.execute(
        text(
            "INSERT INTO users (user_id, email, created_at) "
            "VALUES (gen_random_uuid(), :email, :now) "
            "ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email "
            "RETURNING user_id"
        ),
        {"email": email.lower(), "now": datetime.now(timezone.utc)},
    )
    user_id: UUID = insert_result.scalar_one()
    await db.commit()
    return user_id, None


async def _verified_jwt_email(request: Request, trace_id: str) -> str:
    """Return the identity email of the request's Cloudflare Access JWT.

    The identity is the verified ``email`` claim. The one exception is the service-token
    claim set of the probe (FRE-1887): the verifier accepts it only when it has the probe
    opt-in, and this function then returns ``probe_user_email``.

    Args:
        request: The incoming FastAPI request.
        trace_id: Trace id for the log lines.

    Returns:
        The verified, lowercased ``email`` claim, or ``probe_user_email`` for the probe.

    Raises:
        HTTPException: 503 when the main-app verifier is not configured, 401 when the
            JWT is absent or fails verification, or is the probe while no
            ``probe_user_email`` is set. The 401 is opaque by design.
    """
    verifier = get_main_app_verifier()
    if verifier is None:
        log.error(
            "request_auth_misconfigured",
            reason="cf_access_team_domain or cf_access_main_aud unset",
            trace_id=trace_id,
        )
        raise HTTPException(status_code=503, detail="Authentication unavailable")

    token = request.headers.get(_CF_JWT_HEADER)
    if not token:
        log.warning("unauthenticated_request", path=request.url.path, trace_id=trace_id)
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        claims = await verifier.verify(token)
    except CFAccessVerifierError as exc:
        log.warning(
            "request_jwt_invalid",
            path=request.url.path,
            error_class=type(exc).__name__,
            trace_id=trace_id,
        )
        raise HTTPException(status_code=401, detail="Authentication required") from exc
    if claims.probe:
        probe_email = settings.probe_user_email.strip().lower()
        if not probe_email:
            log.warning(
                "request_jwt_probe_without_identity", path=request.url.path, trace_id=trace_id
            )
            raise HTTPException(status_code=401, detail="Authentication required")
        return probe_email
    return claims.email


async def resolve_request_email(request: Request, *, owner_fallback: bool = True) -> str:
    """Resolve the caller's email for a request.

    With ``gateway_auth_enabled=True`` the email comes only from the verified
    ``Cf-Access-Jwt-Assertion`` claim (ADR-0153 D11). The plaintext
    ``Cf-Access-Authenticated-User-Email`` header is not read in that mode.

    With ``gateway_auth_enabled=False`` (dev, CLI, eval) the header is accepted as
    before. If it is absent and ``owner_fallback`` is true, the deployment owner is
    used (ADR-0064 D4).

    A probe identity (FRE-1886) passes only on the routes of ``PROBE_ALLOWED_ROUTES``. The check
    sits here, because ``get_request_user`` and the three routers that resolve the email
    themselves all call this function.

    Args:
        request: The incoming FastAPI request.
        owner_fallback: Whether dev mode may fall back to ``agent_owner_email``.

    Returns:
        The caller's email.

    Raises:
        HTTPException: 401 when no identity can be resolved, 503 when production
            verification is not configured, 403 when a probe identity calls a route
            outside its allow-list.
    """
    trace_id = SystemTraceContext.new("request_auth").trace_id
    if settings.gateway_auth_enabled:
        email = await _verified_jwt_email(request, trace_id)
    else:
        header_email: str | None = request.headers.get(_CF_EMAIL_HEADER)
        if not header_email and owner_fallback:
            header_email = settings.agent_owner_email
        if not header_email:
            log.warning(
                "unauthenticated_request",
                path=request.url.path,
                gateway_auth_enabled=False,
                trace_id=trace_id,
            )
            raise HTTPException(status_code=401, detail="Authentication required")
        email = header_email
    if is_probe_email(email):
        _require_probe_route(request, trace_id)
    return email


def _require_probe_route(request: Request, trace_id: str) -> None:
    """Refuse a probe identity on a route outside ``PROBE_ALLOWED_ROUTES``.

    Args:
        request: The incoming request.
        trace_id: Trace id for the log line.

    Raises:
        HTTPException: 403 when the method and URL path are not on the list.
    """
    path = request.url.path
    allowed = (request.method, path) in PROBE_ALLOWED_ROUTES or (
        request.method in _PROBE_SESSION_METHODS and _PROBE_SESSION_PATH.match(path) is not None
    )
    if not allowed:
        log.warning("probe_route_refused", method=request.method, path=path, trace_id=trace_id)
        raise HTTPException(status_code=403, detail="Not available to this identity")


async def get_request_user(request: Request) -> RequestUser:
    """FastAPI dependency — resolve the authenticated user for a request.

    Identity comes from :func:`resolve_request_email`: the verified Cloudflare
    Access JWT in production, the header or the owner in dev mode.

    Args:
        request: The incoming FastAPI request.

    Returns:
        RequestUser with stable user_id, verified email, and optional display_name.

    Raises:
        HTTPException: 401 when no identity can be resolved, 503 when production
            verification is not configured.
    """
    global _jwt_identity_logged
    ctx = SystemTraceContext.new("request_auth")
    email = await resolve_request_email(request)

    async with _get_db_session() as db:
        user_id, display_name = await _get_user_with_display_name(db, email)

    if settings.gateway_auth_enabled and not _jwt_identity_logged:
        # One production-visible proof that JWT identity works. The per-request line
        # below is debug level and is not emitted in production.
        _jwt_identity_logged = True
        log.info(
            "request_user_jwt_identity_first_verified",
            user_id=str(user_id),
            trace_id=ctx.trace_id,
        )
    log.debug(
        "request_user_resolved",
        email=email,
        user_id=str(user_id),
        trace_id=ctx.trace_id,
    )
    return RequestUser(user_id=user_id, email=email, display_name=display_name)
