"""FRE-2007: each row of an observation route belongs to the calling user.

Two users and the owner call the three doors (agent-logs, sub-agent captures, route traces) with the
token of the app page. A fake Elasticsearch runs the real query body (term, terms, exists, bool),
so the test shows what the filter means. Each door has a seeded failure: the same call with the
filter removed must leak, otherwise the test would not see a missing filter.
"""

# ruff: noqa: D101, D102, D103, D107

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from personal_agent.config import settings
from personal_agent.gateway import auth as gateway_auth
from personal_agent.gateway import observation_scope as scope_module
from personal_agent.gateway.app import create_gateway_router
from personal_agent.gateway.auth import TokenInfo

OWNER_EMAIL = "owner@example.test"
OTHER_EMAIL = "second@example.test"
OWNER = uuid4()
OTHER = uuid4()
OWNER_SESSION = str(uuid4())
OTHER_SESSION = str(uuid4())
USERS = {OWNER_EMAIL: OWNER, OTHER_EMAIL: OTHER}
SESSION_OWNERS = {OWNER_SESSION: OWNER, OTHER_SESSION: OTHER}

PWA = "pwa-secret"
SERVICE = "service-secret"
_LEGACY = "00000000-0000-0000-0000-000000000000"


# -- a fake Elasticsearch that runs the real query body ---------------------------------------


def _matches(doc: dict[str, Any], query: dict[str, Any]) -> bool:
    ((kind, arg),) = query.items()
    if kind == "match_all":
        return True
    if kind == "term":
        ((field, value),) = arg.items()
        return str(doc.get(field)) == str(value) if field in doc else False
    if kind == "terms":
        ((field, values),) = arg.items()
        return field in doc and str(doc[field]) in {str(v) for v in values}
    if kind == "exists":
        return arg["field"] in doc
    if kind == "range":
        return True
    if kind == "bool":
        ok = all(_matches(doc, q) for q in _as_list(arg.get("must")))
        ok = ok and all(_matches(doc, q) for q in _as_list(arg.get("filter")))
        ok = ok and not any(_matches(doc, q) for q in _as_list(arg.get("must_not")))
        should = _as_list(arg.get("should"))
        if should:
            ok = ok and any(_matches(doc, q) for q in should)
        return ok
    raise AssertionError(f"the fake does not know {kind}")


def _as_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


class FakeEs:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.queries: list[dict[str, Any]] = []

    async def search(self, index: str, body: dict[str, Any]) -> dict[str, Any]:
        self.queries.append(body)
        hits = [
            {"_id": f"d{i}", "_source": d}
            for i, d in enumerate(self.docs)
            if _matches(d, body.get("query", {"match_all": {}}))
        ]
        return {"hits": {"hits": hits[: body.get("size", 10)]}}


# -- the app, with a login and a token ----------------------------------------------------------


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    monkeypatch.setattr(settings, "agent_owner_email", OWNER_EMAIL)
    gateway_auth._token_registry = {
        PWA: TokenInfo("pwa-client", frozenset({"observations:read"}), 1000),
        SERVICE: TokenInfo(
            "external-agent", frozenset({"observations:read", "observations:read_all"}), 1000
        ),
    }

    async def _email(request: Any, *, owner_fallback: bool = True) -> str:
        email = request.headers.get("x-test-email")
        if not email:
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="Authentication required")
        return str(email)

    async def _lookup(request: Any, email: str) -> UUID | None:
        return USERS.get(email)

    async def _owners(request: Any, session_ids: Any) -> dict[str, UUID]:
        return {s: SESSION_OWNERS[s] for s in set(session_ids) if s in SESSION_OWNERS}

    async def _sessions_of(request: Any, scope: Any, *, others: bool) -> list[str]:
        return [s for s, u in SESSION_OWNERS.items() if (u != scope.user_id) == others]

    monkeypatch.setattr(scope_module, "resolve_request_email", _email)
    monkeypatch.setattr(scope_module, "_lookup_user_id", _lookup)
    monkeypatch.setattr(scope_module, "session_owners", _owners)
    monkeypatch.setattr(scope_module, "session_ids_of", _sessions_of)
    yield
    gateway_auth._reset_token_registry()


def _client(es: FakeEs | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(create_gateway_router())
    app.state.es_client = es
    return TestClient(app, raise_server_exceptions=True)


def _headers(token: str, email: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {token}"}
    if email:
        h["x-test-email"] = email
    return h


# -- door 1: /observations (agent-logs) ---------------------------------------------------------


def _logs() -> list[dict[str, Any]]:
    return [
        {"trace_id": "t-own", "user_id": str(OWNER), "message": "owner question"},
        {"trace_id": "t-own", "user_id": _LEGACY, "message": "legacy owner row"},
        {"trace_id": "t-own", "message": "system row with no user"},
        {
            "trace_id": "t-own",
            "user_id": str(OTHER),
            "message": "second user row on the same trace",
        },
        {"trace_id": "t-other", "user_id": str(OTHER), "message": "second user question"},
        # FRE-2007 repair 3: rows that name a session and no user.
        {"trace_id": "t-s1", "session_id": OWNER_SESSION, "message": "owner session, no user"},
        {"trace_id": "t-s2", "session_id": OTHER_SESSION, "message": "second session, no user"},
    ]


def _messages(rows: list[dict[str, Any]]) -> set[str]:
    return {r["message"] for r in rows}


def test_logs_a_second_user_reads_only_their_own_rows() -> None:
    with _client(FakeEs(_logs())) as client:
        resp = client.get("/api/v1/observations/recent", headers=_headers(PWA, OTHER_EMAIL))
    assert resp.status_code == 200
    assert _messages(resp.json()) == {
        "second user question",
        "second user row on the same trace",
        "second session, no user",
    }


def test_logs_the_owner_reads_theirs_and_the_system_rows_but_not_the_second_user() -> None:
    with _client(FakeEs(_logs())) as client:
        resp = client.get("/api/v1/observations/recent", headers=_headers(PWA, OWNER_EMAIL))
    assert _messages(resp.json()) == {
        "owner question",
        "legacy owner row",
        "system row with no user",
        "owner session, no user",
    }


def test_logs_the_size_cut_does_not_swallow_a_row_of_a_second_user_with_a_session_and_no_user() -> (
    None
):
    """Layer 1 keeps the rows of the caller's sessions, so thirty rows of others cannot crowd it."""
    docs = [
        *[
            {"trace_id": f"a{i}", "session_id": OWNER_SESSION, "message": f"x{i}"}
            for i in range(30)
        ],
        {"trace_id": "b", "session_id": OTHER_SESSION, "message": "mine"},
    ]
    with _client(FakeEs(docs)) as client:
        resp = client.get(
            "/api/v1/observations/recent?limit=20", headers=_headers(PWA, OTHER_EMAIL)
        )
    assert _messages(resp.json()) == {"mine"}


def test_logs_the_size_cut_does_not_swallow_a_system_row_of_the_owner() -> None:
    """The owner's query leaves out the sessions of others, so their rows cannot crowd it."""
    docs = [
        *[
            {"trace_id": f"a{i}", "session_id": OTHER_SESSION, "message": f"x{i}"}
            for i in range(30)
        ],
        {"trace_id": "b", "message": "system"},
        {"trace_id": "c", "session_id": OWNER_SESSION, "message": "owner own"},
    ]
    with _client(FakeEs(docs)) as client:
        resp = client.get(
            "/api/v1/observations/recent?limit=20", headers=_headers(PWA, OWNER_EMAIL)
        )
    assert _messages(resp.json()) == {"system", "owner own"}


def test_logs_a_trace_of_the_owner_gives_the_second_user_only_a_404() -> None:
    with _client(FakeEs(_logs())) as client:
        own = client.get("/api/v1/observations/t-own", headers=_headers(PWA, OTHER_EMAIL))
        absent = client.get("/api/v1/observations/t-none", headers=_headers(PWA, OTHER_EMAIL))
    # The only row of that trace that the second user may read is their own one.
    assert _messages(own.json()["events"]) == {"second user row on the same trace"}
    assert absent.status_code == 404


def test_logs_the_query_route_cannot_filter_its_way_to_another_user() -> None:
    body = {"filters": {"user_id": str(OWNER)}, "time_range": "now-1h", "limit": 50}
    with _client(FakeEs(_logs())) as client:
        resp = client.post(
            "/api/v1/observations/query", json=body, headers=_headers(PWA, OTHER_EMAIL)
        )
    assert resp.status_code == 200 and resp.json() == []


def test_logs_seeded_failure_without_the_filter_the_second_user_would_read_everything() -> None:
    """If the filter is gone, this test file must notice: the leak is visible with a service scope."""
    with _client(FakeEs(_logs())) as client:
        resp = client.get("/api/v1/observations/recent", headers=_headers(SERVICE))
    assert len(resp.json()) == len(_logs())


# -- door 2: /observations/sub-agents (captures with a session id, no user id) --------------------


def _captures() -> list[dict[str, Any]]:
    return [
        {"trace_id": "c1", "session_id": OWNER_SESSION, "task_id": "a", "spec_task": "owner task"},
        {"trace_id": "c2", "session_id": OTHER_SESSION, "task_id": "a", "spec_task": "other task"},
        {"trace_id": "c3", "task_id": "a", "spec_task": "task of no session"},
    ]


def _tasks(rows: list[dict[str, Any]]) -> set[str]:
    return {r["spec_task"] for r in rows}


def test_captures_a_second_user_reads_only_the_captures_of_their_sessions() -> None:
    with _client(FakeEs(_captures())) as client:
        recent = client.get(
            "/api/v1/observations/sub-agents/recent", headers=_headers(PWA, OTHER_EMAIL)
        )
        owners = client.get(
            f"/api/v1/observations/sub-agents/session/{OWNER_SESSION}",
            headers=_headers(PWA, OTHER_EMAIL),
        )
        trace = client.get("/api/v1/observations/sub-agents/c1", headers=_headers(PWA, OTHER_EMAIL))
    assert _tasks(recent.json()) == {"other task"}
    assert owners.json() == []
    assert trace.json()["count"] == 0


def test_captures_the_owner_reads_their_own_and_the_system_ones() -> None:
    with _client(FakeEs(_captures())) as client:
        recent = client.get(
            "/api/v1/observations/sub-agents/recent", headers=_headers(PWA, OWNER_EMAIL)
        )
    assert _tasks(recent.json()) == {"owner task", "task of no session"}


def test_captures_seeded_failure_a_service_token_reads_all_of_them() -> None:
    with _client(FakeEs(_captures())) as client:
        recent = client.get("/api/v1/observations/sub-agents/recent", headers=_headers(SERVICE))
    assert len(recent.json()) == 3


# -- door 3: /observations/route-traces (Postgres, ownership by session) -------------------------


class _Ledger:
    """A ledger that applies the viewer as the SQL does, on rows with a session id."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.pool = object()

    def _keep(self, viewer: tuple[UUID, bool] | None) -> list[Any]:
        if viewer is None:
            return list(self.rows)
        uid, is_owner = viewer
        out = []
        for r in self.rows:
            sid = str(r.session_id) if r.session_id else None
            owner = SESSION_OWNERS.get(sid) if sid else None
            if owner is None:
                if is_owner:
                    out.append(r)
            elif owner == uid:
                out.append(r)
        return out

    async def list_recent(self, *, viewer: Any = None, **_: Any) -> list[Any]:
        return self._keep(viewer)

    async def list_by_session_id(
        self, sid: UUID, limit: int = 50, *, viewer: Any = None
    ) -> list[Any]:
        return [r for r in self._keep(viewer) if r.session_id == sid]

    async def get_by_trace_id(self, tid: UUID, *, viewer: Any = None) -> list[Any]:
        return [r for r in self._keep(viewer) if r.trace_id == tid]


def _trace_rows() -> list[Any]:
    from datetime import datetime, timezone

    from personal_agent.observability.route_trace.types import RouteTraceRow

    def row(session: str | None) -> RouteTraceRow:
        return RouteTraceRow(
            trace_id=uuid4(),
            session_id=UUID(session) if session else None,
            created_at=datetime.now(timezone.utc),
            orchestration_event="primary_handled",
            gateway_label="x",
            task_type="conversation",
            decomposition_strategy="single",
        )

    return [row(OWNER_SESSION), row(OTHER_SESSION), row(None)]


@contextmanager
def _ledger_patched(ledger: _Ledger) -> Iterator[None]:
    with patch(
        "personal_agent.gateway.route_trace_api.get_route_trace_ledger", return_value=ledger
    ):
        yield


def test_route_traces_a_second_user_reads_only_the_rows_of_their_sessions() -> None:
    rows = _trace_rows()
    with _ledger_patched(_Ledger(rows)), _client() as client:
        recent = client.get(
            "/api/v1/observations/route-traces/recent", headers=_headers(PWA, OTHER_EMAIL)
        )
        owners_trace = client.get(
            f"/api/v1/observations/route-traces/{rows[0].trace_id}",
            headers=_headers(PWA, OTHER_EMAIL),
        )
        owners_session = client.get(
            f"/api/v1/observations/route-traces/session/{OWNER_SESSION}",
            headers=_headers(PWA, OTHER_EMAIL),
        )
    assert [r["trace_id"] for r in recent.json()] == [str(rows[1].trace_id)]
    assert owners_trace.status_code == 404
    assert owners_session.json() == []


def test_route_traces_the_owner_reads_theirs_and_the_rows_of_no_session() -> None:
    rows = _trace_rows()
    with _ledger_patched(_Ledger(rows)), _client() as client:
        recent = client.get(
            "/api/v1/observations/route-traces/recent", headers=_headers(PWA, OWNER_EMAIL)
        )
    assert {r["trace_id"] for r in recent.json()} == {str(rows[0].trace_id), str(rows[2].trace_id)}


def test_route_traces_seeded_failure_a_service_token_reads_all_rows() -> None:
    rows = _trace_rows()
    with _ledger_patched(_Ledger(rows)), _client() as client:
        recent = client.get("/api/v1/observations/route-traces/recent", headers=_headers(SERVICE))
    assert len(recent.json()) == 3


def test_route_traces_the_second_layer_drops_a_row_that_the_query_let_through() -> None:
    """A ledger that ignores the viewer (a broken SQL) still leaks nothing."""
    rows = _trace_rows()
    leaky = _Ledger(rows)
    leaky.list_recent = AsyncMock(return_value=rows)  # type: ignore[method-assign]
    with _ledger_patched(leaky), _client() as client:
        recent = client.get(
            "/api/v1/observations/route-traces/recent", headers=_headers(PWA, OTHER_EMAIL)
        )
    assert [r["trace_id"] for r in recent.json()] == [str(rows[1].trace_id)]


# -- who may call at all ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/observations/recent",
        "/api/v1/observations/sub-agents/recent",
        "/api/v1/observations/route-traces/recent",
    ],
)
def test_an_unknown_caller_gets_nothing(path: str) -> None:
    with _ledger_patched(_Ledger(_trace_rows())), _client(FakeEs(_logs())) as client:
        no_identity = client.get(path, headers=_headers(PWA))
        stranger = client.get(path, headers=_headers(PWA, "stranger@example.test"))
        no_token = client.get(path, headers={"x-test-email": OWNER_EMAIL})
        bad_token = client.get(path, headers=_headers("wrong", OWNER_EMAIL))
    assert no_identity.status_code == 401
    assert stranger.status_code == 403
    assert no_token.status_code == 401
    assert bad_token.status_code == 401


def test_the_token_of_the_app_page_never_holds_the_service_scope() -> None:
    """The scope is for a caller with no person. A browser must never get it."""
    from pathlib import Path

    import yaml

    config = yaml.safe_load(Path("config/gateway_access.yaml").read_text())
    scopes = {t["name"]: set(t["scopes"]) for t in config["tokens"]}
    assert "observations:read" in scopes["pwa-client"]
    assert "observations:read_all" not in scopes["pwa-client"]
    assert "observations:read_all" in scopes["external-agent"]


def test_a_service_token_needs_no_identity() -> None:
    with _client(FakeEs(_logs())) as client:
        resp = client.get("/api/v1/observations/recent", headers=_headers(SERVICE))
    assert resp.status_code == 200 and len(resp.json()) == len(_logs())
