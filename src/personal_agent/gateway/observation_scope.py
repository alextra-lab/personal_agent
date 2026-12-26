"""Whose rows a caller of the observation routes may read (FRE-2007).

The observation, sub-agent capture and route-trace routes check a token scope. The token of the
app page is in every signed-in browser, so the scope alone let any signed-in user read the
tasks, the context and the output of every turn of every other user. This module adds the rule
that each row must belong to the calling user:

* A **person** calls with the token of the app page (``observations:read``) and the verified
  identity of the login. The identity is resolved as ``session_api.py`` resolves it
  (``resolve_request_email`` with no owner fallback). The caller reads the rows of its own
  user. The deployment owner also reads the rows that have no user (system rows). A caller that
  is not in the users table, or that has no identity, reads nothing.
* A **service** calls with a token that holds ``observations:read_all``: a server-to-server
  caller with no person behind it (an external agent, a local tool). The app page never gives
  this scope to a browser. It reads every row, as before.

The filter has two layers. The query asks for the rows of the caller (``user_id`` in
Elasticsearch, the owner of the session in Postgres), and every row that comes back is checked
again by :func:`row_visible`. The second layer is the one that does not depend on a mapping.

A row belongs to a user by its ``user_id`` when it has one. A row with no ``user_id`` belongs
to the user that owns its ``session_id``. A row with neither is a system row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from fastapi import Depends, HTTPException, Request
from sqlalchemy import text

from personal_agent.gateway.auth import TokenInfo, require_scope
from personal_agent.gateway.errors import service_unavailable
from personal_agent.owner_context import is_owner_email
from personal_agent.service.auth import resolve_request_email

log = structlog.get_logger(__name__)

#: The scope of a caller with no person behind it. The app page's token never holds it.
SYSTEM_SCOPE = "observations:read_all"

#: The ``user_id`` that FRE-343 wrote on captures that had none. The owner's rows.
_LEGACY_ZERO_USER = "00000000-0000-0000-0000-000000000000"

#: The most session ids that one query sends to Elasticsearch.
_MAX_SESSION_IDS = 5_000


@dataclass(frozen=True)
class ObservationScope:
    """The rows that one request may read.

    Attributes:
        system: ``True`` for a service token (``observations:read_all``): every row.
        user_id: The calling user. ``None`` for a service call.
        is_owner: Whether the calling user is the deployment owner. The owner also reads rows with
            no user.
    """

    system: bool
    user_id: UUID | None = None
    is_owner: bool = False

    @property
    def viewer(self) -> tuple[UUID, bool] | None:
        """Return ``(user_id, is_owner)`` for the Postgres filters, ``None`` for a service."""
        if self.system or self.user_id is None:
            return None
        return (self.user_id, self.is_owner)


SYSTEM = ObservationScope(system=True)


async def _lookup_user_id(request: Request, email: str) -> UUID | None:
    """Find the user of an email with a select. It never creates a row.

    Args:
        request: The request, for ``app.state.db_session_factory``.
        email: The verified identity email.

    Returns:
        The user id, or ``None`` when the users table has no such email.

    Raises:
        HTTPException(503): When no database session factory is attached.
    """
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        raise service_unavailable("Database session factory is not available")
    async with factory() as db:
        result = await db.execute(
            text("SELECT user_id FROM users WHERE email = :email"), {"email": email.lower()}
        )
        row = result.first()
    return UUID(str(row[0])) if row is not None else None


async def observation_scope(
    request: Request,
    token: TokenInfo = Depends(require_scope("observations:read")),  # noqa: B008
) -> ObservationScope:
    """Return the rows that the caller may read (FastAPI dependency).

    Args:
        request: The incoming request.
        token: The validated bearer token with ``observations:read``.

    Returns:
        The scope: every row for a service token, the rows of one user otherwise.

    Raises:
        HTTPException: 401 when a person call has no verified identity, 403 when the identity is
            not a known user.
    """
    if SYSTEM_SCOPE in token.scopes:
        return SYSTEM
    email = await resolve_request_email(request, owner_fallback=False)
    user_id = await _lookup_user_id(request, email)
    if user_id is None:
        log.warning("observation_caller_unknown_user", token_name=token.name)
        raise HTTPException(
            status_code=403,
            detail={"error": "forbidden", "message": "Unknown caller", "status": 403},
        )
    return ObservationScope(system=False, user_id=user_id, is_owner=is_owner_email(email))


async def session_owners(request: Request, session_ids: Iterable[str]) -> dict[str, UUID]:
    """Return the owner of each known session among ``session_ids``.

    Args:
        request: The request, for the database session factory.
        session_ids: Session ids as strings. An id that is not a UUID is ignored.

    Returns:
        A map from session id to its owning user. A session that is not in the table is absent.
    """
    ids: list[UUID] = []
    for raw in set(session_ids):
        try:
            ids.append(UUID(str(raw)))
        except ValueError:
            continue
    if not ids:
        return {}
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        raise service_unavailable("Database session factory is not available")
    async with factory() as db:
        result = await db.execute(
            text("SELECT session_id, user_id FROM sessions WHERE session_id = ANY(:ids)"),
            {"ids": ids},
        )
        return {str(row[0]): UUID(str(row[1])) for row in result}


async def session_ids_of(request: Request, scope: ObservationScope, *, others: bool) -> list[str]:
    """Return the sessions of the caller, or the sessions of every other user.

    Args:
        request: The request, for the database session factory.
        scope: A user scope.
        others: ``True`` for the sessions that the caller does not own.

    Returns:
        At most ``_MAX_SESSION_IDS`` session ids, newest first.
    """
    if scope.user_id is None:
        return []
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        raise service_unavailable("Database session factory is not available")
    comparison = "<>" if others else "="
    async with factory() as db:
        result = await db.execute(
            text(
                f"SELECT session_id FROM sessions WHERE user_id {comparison} :uid "  # noqa: S608
                "ORDER BY last_active_at DESC LIMIT :limit"
            ),
            {"uid": scope.user_id, "limit": _MAX_SESSION_IDS},
        )
        return [str(row[0]) for row in result]


async def session_clause(request: Request, scope: ObservationScope) -> dict[str, Any] | None:
    """Return the Elasticsearch filter for rows that name only a ``session_id``.

    A user reads the rows of the user's own sessions. The owner reads every row except those of
    the sessions of other users, so a row of no session stays visible. Nobody reads the rows of
    a session that another user owns.

    Args:
        request: The request, for the session lookup.
        scope: The caller's scope.

    Returns:
        ``None`` for a service (and for an owner with no other user's session).
    """
    if scope.system or scope.user_id is None:
        return None
    if scope.is_owner:
        others = await session_ids_of(request, scope, others=True)
        return {"bool": {"must_not": {"terms": {"session_id": others}}}} if others else None
    return {"terms": {"session_id": await session_ids_of(request, scope, others=False)}}


async def user_clause(request: Request, scope: ObservationScope) -> dict[str, Any] | None:
    """Return the Elasticsearch filter for rows that may carry a ``user_id`` (agent-logs).

    A row with a ``user_id`` belongs to that user. A row with none goes by its session, as in
    :func:`row_visible`, so the query keeps the same rows that the second check keeps and the
    size cut of the session list cannot hide a row of the caller:

    * a user: the user's rows, and the rows with no ``user_id`` in a session of the user;
    * the owner: the owner's rows, the legacy zero user, and the rows with no ``user_id`` that are
      in no session of another user.

    Args:
        request: The request, for the session lookup.
        scope: The caller's scope.

    Returns:
        ``None`` for a service, otherwise the filter.
    """
    if scope.system or scope.user_id is None:
        return None
    own = {"term": {"user_id": str(scope.user_id)}}
    if not scope.is_owner:
        mine = await session_ids_of(request, scope, others=False)
        in_my_session = {
            "bool": {
                "must_not": [{"exists": {"field": "user_id"}}],
                "filter": [{"terms": {"session_id": mine}}],
            }
        }
        return {"bool": {"should": [own, in_my_session], "minimum_should_match": 1}}
    others = await session_ids_of(request, scope, others=True)
    return {
        "bool": {
            "should": [own, {"term": {"user_id": _LEGACY_ZERO_USER}}, _no_user_row(others)],
            "minimum_should_match": 1,
        }
    }


def _no_user_row(others: list[str]) -> dict[str, Any]:
    """Match a row with no ``user_id`` that is in no session of another user."""
    must_not: list[dict[str, Any]] = [{"exists": {"field": "user_id"}}]
    if others:
        must_not.append({"terms": {"session_id": others}})
    return {"bool": {"must_not": must_not}}


def with_filter(query: dict[str, Any], clause: dict[str, Any] | None) -> dict[str, Any]:
    """Return an Elasticsearch ``query`` that also has to match ``clause``.

    Args:
        query: The query part of a search body.
        clause: The filter, or ``None`` for no filter.

    Returns:
        A ``bool`` query: the original query as ``must``, the clause as ``filter``.
    """
    if clause is None:
        return query
    return {"bool": {"must": [query], "filter": [clause]}}


def row_visible(
    row: Mapping[str, Any], scope: ObservationScope, owners: Mapping[str, UUID]
) -> bool:
    """Decide whether the caller may read one row. This check does not depend on a mapping.

    Args:
        row: A row (a document or a serialized ledger row).
        scope: The caller's scope.
        owners: Owners of the sessions that the rows name (see :func:`session_owners`).

    Returns:
        ``True`` for a service. For a user: the row's ``user_id`` equals the user (the owner also
        reads the legacy zero user); a row with no ``user_id`` goes by the owner of its session;
        a row with neither is read by the owner only.
    """
    if scope.system:
        return True
    uid = row.get("user_id")
    if uid:
        return str(uid) == str(scope.user_id) or (scope.is_owner and str(uid) == _LEGACY_ZERO_USER)
    session_id = row.get("session_id")
    owner = owners.get(str(session_id)) if session_id else None
    if owner is not None:
        return owner == scope.user_id
    return scope.is_owner


async def visible_rows(
    request: Request, rows: list[dict[str, Any]], scope: ObservationScope
) -> list[dict[str, Any]]:
    """Keep the rows that the caller may read.

    Args:
        request: The request, for the session owner lookup.
        rows: Rows from Elasticsearch.
        scope: The caller's scope.

    Returns:
        The visible rows, in their order.
    """
    if scope.system or not rows:
        return rows
    owners = await session_owners(
        request,
        (str(r["session_id"]) for r in rows if not r.get("user_id") and r.get("session_id")),
    )
    return [r for r in rows if row_visible(r, scope, owners)]
