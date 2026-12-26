"""FRE-2007: the observation routes on a real Elasticsearch and a real Postgres (test stack).

A mock cannot show what a filter means to the engine: the mapping of ``user_id`` (a term on a text
field matches nothing), the binding of a UUID array, or the SQL of the route-trace ledger. This test
seeds the rows of two users and one row with no user, and calls the real routes. Only the login
identity is replaced: it is the one input that the test stack has no login for.

Requires the isolated test substrate (``make test-infra-up``: Postgres :5433, Elasticsearch :9201).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI, HTTPException
from sqlalchemy import text

from personal_agent.config import settings
from personal_agent.gateway import auth as gateway_auth
from personal_agent.gateway import observation_scope as scope_module
from personal_agent.gateway.app import create_gateway_router
from personal_agent.gateway.auth import TokenInfo
from personal_agent.observability.route_trace.ledger import RouteTraceLedger
from personal_agent.observability.route_trace.types import RouteTraceRow
from personal_agent.service.database import AsyncSessionLocal, engine

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2] / "docker" / "elasticsearch"
_RUN = uuid4().hex[:8]
PWA = f"pwa-{_RUN}"
SERVICE = f"service-{_RUN}"
OWNER_EMAIL = f"owner-{_RUN}@example.invalid"
OTHER_EMAIL = f"second-{_RUN}@example.invalid"


class _World:
    """The seeded rows of one run."""

    def __init__(self) -> None:
        self.owner = uuid4()
        self.other = uuid4()
        self.owner_session = uuid4()
        self.other_session = uuid4()
        self.logs_index = f"agent-logs-fre2007-{_RUN}"
        self.captures_index = f"agent-captains-captures-subagents-fre2007-{_RUN}"
        self.trace_owner = uuid4()
        self.trace_other = uuid4()
        self.trace_system = uuid4()


def _mappings(template_file: str) -> dict[str, Any]:
    template = json.loads((_ROOT / template_file).read_text())
    return dict(template["template"]["mappings"])


@pytest_asyncio.fixture(autouse=True)
async def _own_event_loop_for_the_engine() -> AsyncIterator[None]:
    """Drop the pooled connections of the shared engine around each test (one loop per test)."""
    await engine.dispose()
    yield
    await engine.dispose()


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[_World, FastAPI]]:
    w = _World()
    monkeypatch.setattr(settings, "gateway_auth_enabled", True)
    monkeypatch.setattr(settings, "agent_owner_email", OWNER_EMAIL)
    gateway_auth._token_registry = {
        PWA: TokenInfo("pwa-client", frozenset({"observations:read"}), 10_000),
        SERVICE: TokenInfo(
            "service", frozenset({"observations:read", "observations:read_all"}), 10_000
        ),
    }

    async def _email(request: Any, *, owner_fallback: bool = True) -> str:
        email = request.headers.get("x-test-email")
        if not email:
            raise HTTPException(status_code=401, detail="Authentication required")
        return str(email)

    monkeypatch.setattr(scope_module, "resolve_request_email", _email)

    async with engine.begin() as conn:
        for uid, email in ((w.owner, OWNER_EMAIL), (w.other, OTHER_EMAIL)):
            await conn.execute(
                text("INSERT INTO users (user_id, email) VALUES (:u, :e)"), {"u": uid, "e": email}
            )
        for sid, uid in ((w.owner_session, w.owner), (w.other_session, w.other)):
            await conn.execute(
                text("INSERT INTO sessions (session_id, user_id) VALUES (:s, :u)"),
                {"s": sid, "u": uid},
            )

    es = AsyncElasticsearch(settings.elasticsearch_url)
    await es.indices.create(index=w.logs_index, mappings=_mappings("index-template.json"))
    await es.indices.create(
        index=w.captures_index, mappings=_mappings("captains-subagents-index-template.json")
    )
    now = datetime.now(timezone.utc).isoformat()
    logs = [
        {"trace_id": "t-owner", "user_id": str(w.owner), "event": "owner_q", "@timestamp": now},
        {"trace_id": "t-other", "user_id": str(w.other), "event": "other_q", "@timestamp": now},
        {"trace_id": "t-system", "event": "system_row", "@timestamp": now},
        # Rows with a session and no user: the owner of the session decides (FRE-2007).
        {
            "trace_id": "t-so",
            "session_id": str(w.owner_session),
            "event": "owner_session_row",
            "@timestamp": now,
        },
        {
            "trace_id": "t-sx",
            "session_id": str(w.other_session),
            "event": "other_session_row",
            "@timestamp": now,
        },
    ]
    captures = [
        {
            "trace_id": "c-owner",
            "session_id": str(w.owner_session),
            "task_id": "a",
            "@timestamp": now,
        },
        {
            "trace_id": "c-other",
            "session_id": str(w.other_session),
            "task_id": "a",
            "@timestamp": now,
        },
        {"trace_id": "c-system", "task_id": "a", "@timestamp": now},
    ]
    for doc in logs:
        await es.index(index=w.logs_index, document=doc)
    for doc in captures:
        await es.index(index=w.captures_index, document=doc)
    await es.indices.refresh(index=f"{w.logs_index},{w.captures_index}")

    ledger = RouteTraceLedger()
    await ledger.connect()
    assert ledger.pool is not None
    for trace, session in ((w.trace_owner, w.owner_session), (w.trace_other, w.other_session)):
        await ledger.write(
            RouteTraceRow(
                trace_id=trace,
                session_id=session,
                created_at=datetime.now(timezone.utc),
                orchestration_event="primary_handled",
                gateway_label="x",
                task_type="conversation",
                decomposition_strategy="single",
            )
        )
    # The writer refuses a row with no session. An old row, or a row of a task that ran with none,
    # can still be in the table: the owner reads it, nobody else does.
    await ledger.pool.execute(
        "INSERT INTO route_traces (trace_id, orchestration_event) VALUES ($1, 'primary_handled')",
        w.trace_system,
    )

    import personal_agent.gateway.observation_api as observation_api
    import personal_agent.gateway.route_trace_api as route_trace_api
    import personal_agent.gateway.sub_agent_capture_api as capture_api

    monkeypatch.setattr(observation_api, "_DEFAULT_INDEX", w.logs_index)
    monkeypatch.setattr(capture_api, "_INDEX", w.captures_index)
    monkeypatch.setattr(route_trace_api, "get_route_trace_ledger", lambda: ledger)

    app = FastAPI()
    app.include_router(create_gateway_router())
    app.state.es_client = es
    app.state.db_session_factory = AsyncSessionLocal
    try:
        yield w, app
    finally:
        await es.indices.delete(index=f"{w.logs_index},{w.captures_index}", ignore_unavailable=True)
        await es.close()
        async with ledger.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM route_traces WHERE trace_id = ANY($1::uuid[])",
                [w.trace_owner, w.trace_other, w.trace_system],
            )
        await ledger.disconnect()
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM sessions WHERE session_id IN (:a, :b)"),
                {"a": w.owner_session, "b": w.other_session},
            )
            await conn.execute(
                text("DELETE FROM users WHERE user_id IN (:a, :b)"), {"a": w.owner, "b": w.other}
            )
        await engine.dispose()
        gateway_auth._reset_token_registry()


def _get(app: FastAPI, path: str, token: str, email: str | None = None) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    if email:
        headers["x-test-email"] = email
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client.get(f"/api/v1{path}", headers=headers), client


async def _call(app: FastAPI, path: str, token: str, email: str | None = None) -> httpx.Response:
    pending, client = _get(app, path, token, email)
    async with client:
        return await pending  # type: ignore[no-any-return]


@pytest.mark.asyncio
async def test_logs_on_a_real_index(world: tuple[_World, FastAPI]) -> None:
    w, app = world
    second = await _call(app, "/observations/recent", PWA, OTHER_EMAIL)
    owner = await _call(app, "/observations/recent", PWA, OWNER_EMAIL)
    service = await _call(app, "/observations/recent", SERVICE)
    assert {r["event"] for r in second.json()} == {"other_q", "other_session_row"}
    assert {r["event"] for r in owner.json()} == {"owner_q", "system_row", "owner_session_row"}
    assert {r["event"] for r in service.json()} == {
        "owner_q",
        "other_q",
        "system_row",
        "owner_session_row",
        "other_session_row",
    }
    foreign = await _call(app, "/observations/t-owner", PWA, OTHER_EMAIL)
    assert foreign.status_code == 404


@pytest.mark.asyncio
async def test_captures_on_a_real_index_and_a_real_session_table(
    world: tuple[_World, FastAPI],
) -> None:
    w, app = world
    second = await _call(app, "/observations/sub-agents/recent", PWA, OTHER_EMAIL)
    owner = await _call(app, "/observations/sub-agents/recent", PWA, OWNER_EMAIL)
    service = await _call(app, "/observations/sub-agents/recent", SERVICE)
    assert {r["trace_id"] for r in second.json()} == {"c-other"}
    assert {r["trace_id"] for r in owner.json()} == {"c-owner", "c-system"}
    assert {r["trace_id"] for r in service.json()} == {"c-owner", "c-other", "c-system"}
    foreign = await _call(
        app, f"/observations/sub-agents/session/{w.owner_session}", PWA, OTHER_EMAIL
    )
    assert foreign.json() == []


@pytest.mark.asyncio
async def test_route_traces_on_a_real_ledger(world: tuple[_World, FastAPI]) -> None:
    w, app = world
    second = await _call(app, "/observations/route-traces/recent?limit=200", PWA, OTHER_EMAIL)
    owner = await _call(app, "/observations/route-traces/recent?limit=200", PWA, OWNER_EMAIL)
    service = await _call(app, "/observations/route-traces/recent?limit=200", SERVICE)
    mine = {str(w.trace_owner), str(w.trace_other), str(w.trace_system)}
    assert {r["trace_id"] for r in second.json()} & mine == {str(w.trace_other)}
    assert str(w.trace_other) not in {r["trace_id"] for r in owner.json()}
    assert {str(w.trace_owner), str(w.trace_system)} <= {r["trace_id"] for r in owner.json()}
    assert mine <= {r["trace_id"] for r in service.json()}
    foreign = await _call(app, f"/observations/route-traces/{w.trace_owner}", PWA, OTHER_EMAIL)
    assert foreign.status_code == 404
    own = await _call(app, f"/observations/route-traces/{w.trace_other}", PWA, OTHER_EMAIL)
    assert own.status_code == 200
    by_session = await _call(
        app, f"/observations/route-traces/session/{w.owner_session}", PWA, OTHER_EMAIL
    )
    assert by_session.json() == []


@pytest.mark.asyncio
async def test_a_caller_with_no_row_in_the_users_table_gets_nothing(
    world: tuple[_World, FastAPI],
) -> None:
    _, app = world
    stranger = await _call(app, "/observations/recent", PWA, f"nobody-{_RUN}@example.invalid")
    assert stranger.status_code == 403
    async with engine.connect() as conn:
        row = await conn.execute(
            text("SELECT count(*) FROM users WHERE email = :e"),
            {"e": f"nobody-{_RUN}@example.invalid"},
        )
        assert row.scalar_one() == 0, "the lookup must not create the caller"
