"""FRE-1993: the short versions on real rows of the test Postgres.

The fixture applies migrations 0058 and 0059 as files, so the test also proves them. The races
between a load and a write run on the real row lock. Every test refuses a database other than the
test stack, because it writes.

Marker: ``integration`` — excluded from ``make test`` because it needs a live DB.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent.config import settings
from personal_agent.config.model_loader import ActiveDeployment
from personal_agent.orchestrator.result_versions import VersionReply
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    RetainedCall,
    StoredExchange,
    store_turn,
)
from personal_agent.service import session_exchanges, tool_result_versions
from personal_agent.service.repositories.session_repository import SessionRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATIONS = Path(__file__).resolve().parents[3] / "docker" / "postgres" / "migrations"
_M0058 = _MIGRATIONS / "0058_session_tool_exchanges.sql"
_M0059 = _MIGRATIONS / "0059_session_tool_exchanges_short_versions.sql"
_LOCAL = ActiveDeployment("local-model", True, 131_072, 16_384)
_VERSION = "price: 64,500 crowns"
Maker = async_sessionmaker[AsyncSession]


async def _build(*files: Path) -> Maker:
    """Rebuild the table from the migration files, and return a session factory for the app."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS session_tool_exchanges"))
        for path in files:
            code = "\n".join(
                line for line in path.read_text().splitlines() if not line.lstrip().startswith("--")
            )
            for statement in code.split(";"):
                body = statement.strip()
                if body and body not in ("BEGIN", "COMMIT"):
                    await conn.execute(text(body))
    await admin.dispose()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def maker() -> AsyncIterator[Maker]:
    """A session factory on the test Postgres, with migrations 0058 and 0059 applied."""
    factory = await _build(_M0058, _M0059)
    with (
        patch.object(session_exchanges, "AsyncSessionLocal", factory),
        patch.object(tool_result_versions, "AsyncSessionLocal", factory),
        patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL),
        patch.object(session_exchanges, "schedule_version_writer", lambda _sid: None),
    ):
        yield factory
    await factory.kw["bind"].dispose()


@pytest_asyncio.fixture
async def maker_0058_only() -> AsyncIterator[Maker]:
    """The table of before this change: no column ``short_versions``."""
    factory = await _build(_M0058)
    with (
        patch.object(session_exchanges, "AsyncSessionLocal", factory),
        patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL),
        patch.object(session_exchanges, "schedule_version_writer", lambda _sid: None),
    ):
        yield factory
    await factory.kw["bind"].dispose()


@pytest.fixture(autouse=True)
def _switches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_short_versions", True)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 4_000)


async def _new_session(maker: Maker) -> UUID:
    from datetime import datetime, timezone

    user_id, session_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with maker() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:uid, :email)"),
            {"uid": user_id, "email": f"fre1993-{user_id}@test.invalid"},
        )
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages)"
                " VALUES (:sid, :uid, :now, :now, '[]')"
            ),
            {"sid": session_id, "uid": user_id, "now": now},
        )
        await db.commit()
    return session_id


async def _drop(maker: Maker, *sessions: UUID) -> None:
    async with maker() as db:
        for sid in sessions:
            row = await db.execute(
                text("SELECT user_id FROM sessions WHERE session_id = :sid"), {"sid": sid}
            )
            user = row.scalar_one_or_none()
            await db.execute(text("DELETE FROM sessions WHERE session_id = :sid"), {"sid": sid})
            if user is not None:
                await db.execute(text("DELETE FROM users WHERE user_id = :uid"), {"uid": user})
        await db.commit()


def _exchange(trace: str, words: int = 5_000) -> StoredExchange:
    exchange = store_turn(
        [
            [
                RetainedCall(
                    "fetch_url", {"url": f"https://example.invalid/{trace}"}, "lorem " * words
                )
            ]
        ],
        trace,
    )
    assert exchange is not None
    return exchange


def _call_id(exchange: StoredExchange) -> str:
    return next(m["tool_call_id"] for m in exchange.body if m["role"] == "tool")


def _rows(*traces: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for trace in traces:
        out.append({"role": "user", "content": f"q {trace}", "trace_id": trace})
        out.append({"role": "assistant", "content": f"a {trace}", "trace_id": trace})
    return out


async def _seed(maker: Maker, sid: UUID, *exchanges: StoredExchange) -> None:
    async with maker() as db:
        repo = SessionRepository(db)
        for exchange in exchanges:
            await repo.add_tool_exchange(sid, exchange)


async def _read(maker: Maker, sid: UUID) -> dict[str, StoredExchange]:
    async with maker() as db:
        stored = await SessionRepository(db).list_tool_exchanges(sid, with_versions=True)
    return {e.trace_id: e for e in stored}


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


async def test_the_migration_adds_one_column_with_an_empty_default_and_runs_twice(
    maker: Maker,
) -> None:
    """The column is JSONB, not null, with ``{}`` as its default. A second run changes nothing."""
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    try:
        async with admin.begin() as conn:
            for statement in (
                "ALTER TABLE session_tool_exchanges "
                "ADD COLUMN IF NOT EXISTS short_versions JSONB NOT NULL DEFAULT '{}'::jsonb",
            ):
                await conn.execute(text(statement))
            row = (
                await conn.execute(
                    text(
                        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                        "WHERE table_name = 'session_tool_exchanges' AND column_name = 'short_versions'"
                    )
                )
            ).one()
        assert row.data_type == "jsonb" and row.is_nullable == "NO"
        assert "'{}'" in row.column_default
    finally:
        await admin.dispose()
    sid = await _new_session(maker)
    try:
        await _seed(maker, sid, _exchange("t1"))
        assert (await _read(maker, sid))["t1"].versions == {}
    finally:
        await _drop(maker, sid)


# ---------------------------------------------------------------------------
# The guard of the write and the rule of the mark
# ---------------------------------------------------------------------------


async def test_a_version_is_stored_once_and_never_changes(maker: Maker) -> None:
    """The guard: no version yet."""
    sid = await _new_session(maker)
    exchange = _exchange("t1")
    call_id = _call_id(exchange)
    try:
        await _seed(maker, sid, exchange)
        async with maker() as db:
            repo = SessionRepository(db)
            assert await repo.add_short_version(sid, "t1", call_id, _VERSION) is True
            assert await repo.add_short_version(sid, "t1", call_id, "another text") is False
        assert (await _read(maker, sid))["t1"].versions == {call_id: _VERSION}
        async with maker() as db:
            plain = await SessionRepository(db).list_tool_exchanges(sid)
        assert plain[0].versions == {}, "a read with no versions asks for none"
    finally:
        await _drop(maker, sid)


async def test_a_version_for_a_marked_result_is_refused(maker: Maker) -> None:
    """The guard: not evicted. A line that was sent stays."""
    sid = await _new_session(maker)
    exchange = _exchange("t1")
    call_id = _call_id(exchange)
    try:
        await _seed(maker, sid, exchange)
        async with maker() as db:
            repo = SessionRepository(db)
            await repo.mark_tool_results_evicted(sid, [("t1", call_id)], keep_versions=())
            assert await repo.add_short_version(sid, "t1", call_id, _VERSION) is False
        stored = (await _read(maker, sid))["t1"]
        assert stored.versions == {} and stored.evicted == {call_id}
    finally:
        await _drop(maker, sid)


async def test_the_mark_removes_a_version_that_arrived_after_the_load(maker: Maker) -> None:
    """The race, first order: load, then the writer, then the mark of the load."""
    sid = await _new_session(maker)
    exchange = _exchange("t1")
    call_id = _call_id(exchange)
    try:
        await _seed(maker, sid, exchange)
        async with maker() as db:
            repo = SessionRepository(db)
            assert await repo.add_short_version(sid, "t1", call_id, _VERSION) is True
            await repo.mark_tool_results_evicted(sid, [("t1", call_id)], keep_versions=())
        stored = (await _read(maker, sid))["t1"]
        assert stored.versions == {} and stored.evicted == {call_id}
    finally:
        await _drop(maker, sid)


async def test_a_mark_that_showed_the_version_keeps_it(maker: Maker) -> None:
    """The load rendered the version, so the mark keeps it, and the bytes stay the same."""
    sid = await _new_session(maker)
    exchange = _exchange("t1")
    call_id = _call_id(exchange)
    try:
        await _seed(maker, sid, exchange)
        async with maker() as db:
            repo = SessionRepository(db)
            await repo.add_short_version(sid, "t1", call_id, _VERSION)
            await repo.mark_tool_results_evicted(
                sid, [("t1", call_id)], keep_versions=[("t1", call_id)]
            )
        stored = (await _read(maker, sid))["t1"]
        assert stored.versions == {call_id: _VERSION} and stored.evicted == {call_id}
    finally:
        await _drop(maker, sid)


async def test_the_race_has_one_outcome_in_both_orders_under_the_row_lock(maker: Maker) -> None:
    """Run the writer and the mark at the same time, many times. A marked line never has a version."""
    sid = await _new_session(maker)
    try:
        exchanges = [_exchange(f"t{n}") for n in range(30)]
        await _seed(maker, sid, *exchanges)

        async def write(exchange: StoredExchange) -> None:
            async with maker() as db:
                await SessionRepository(db).add_short_version(
                    sid, exchange.trace_id, _call_id(exchange), _VERSION
                )

        async def mark(exchange: StoredExchange) -> None:
            async with maker() as db:
                await SessionRepository(db).mark_tool_results_evicted(
                    sid, [(exchange.trace_id, _call_id(exchange))], keep_versions=()
                )

        await asyncio.gather(*(f(e) for e in exchanges for f in (write, mark)))
        stored = await _read(maker, sid)
        assert all(e.evicted for e in stored.values())
        assert all(e.versions == {} for e in stored.values()), "no version beside a mark"
    finally:
        await _drop(maker, sid)


# ---------------------------------------------------------------------------
# The service doors
# ---------------------------------------------------------------------------


async def test_a_version_that_arrives_between_the_load_and_the_mark_never_changes_the_line(
    maker: Maker,
) -> None:
    """The real load, with the writer slipping in after the read. The next load sends the same bytes."""
    sid = await _new_session(maker)
    old, newest = _exchange("t1"), _exchange("t2", 600)
    call_id = _call_id(old)
    rows = _rows("t1", "t2")
    original = SessionRepository.list_tool_exchanges

    async def read_then_write(self: SessionRepository, session_id: UUID, **kw: Any) -> Any:
        result = await original(self, session_id, **kw)
        async with maker() as other:
            assert await SessionRepository(other).add_short_version(sid, "t1", call_id, _VERSION)
        return result

    try:
        await _seed(maker, sid, old, newest)
        with patch.object(SessionRepository, "list_tool_exchanges", read_then_write):
            first = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        assert first is not None and first.newly_evicted
        sent = [m["content"] for m in first.messages if m["role"] == "tool"][0]
        assert sent.startswith(EVICTED_PREFIX) and _VERSION not in sent
        second = await session_exchanges.load_turn_history(sid, rows, trace_id="t4")
        assert second is not None
        assert [m["content"] for m in second.messages if m["role"] == "tool"][0] == sent
        assert (await _read(maker, sid))["t1"].versions == {}
    finally:
        await _drop(maker, sid)


async def test_a_stored_version_takes_the_place_of_the_line_and_keeps_it(maker: Maker) -> None:
    """The load shows the version, the mark keeps it, and the next load sends the same text."""
    sid = await _new_session(maker)
    old, newest = _exchange("t1"), _exchange("t2", 600)
    rows = _rows("t1", "t2")
    try:
        await _seed(maker, sid, old, newest)
        async with maker() as db:
            await SessionRepository(db).add_short_version(sid, "t1", _call_id(old), _VERSION)
        first = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        second = await session_exchanges.load_turn_history(sid, rows, trace_id="t4")
        assert first is not None and second is not None
        shown = [m["content"] for m in first.messages if m["role"] == "tool"][0]
        assert shown.startswith(EVICTED_PREFIX) and shown.endswith(_VERSION)
        assert first.newly_versioned and second.newly_evicted == ()
        assert second.messages == first.messages
        assert (await _read(maker, sid))["t1"].versions == {_call_id(old): _VERSION}
    finally:
        await _drop(maker, sid)


async def test_the_writer_runs_end_to_end_against_the_table(
    maker: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task reads the table, asks the model once for each result, and stores through the guard."""
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 16_000)
    sid = await _new_session(maker)
    first, second = _exchange("t1"), _exchange("t2")
    rows = _rows("t1", "t2")
    async with maker() as db:
        await db.execute(
            text("UPDATE sessions SET messages = CAST(:rows AS jsonb) WHERE session_id = :sid"),
            {"rows": json.dumps(rows), "sid": sid},
        )
        await db.commit()
    call = AsyncMock(return_value=VersionReply(_VERSION, "stop", 10))
    try:
        await _seed(maker, sid, first, second)
        with patch.object(tool_result_versions, "_model_call", return_value=call):
            await tool_result_versions._run(sid, "local-model")
        stored = await _read(maker, sid)
        assert call.await_count == 2
        assert stored["t1"].versions == {_call_id(first): _VERSION}
        assert stored["t2"].versions == {_call_id(second): _VERSION}
        with patch.object(tool_result_versions, "_model_call", return_value=call):
            await tool_result_versions._run(sid, "local-model")
        assert call.await_count == 2, "a result with a version is not asked for again"
    finally:
        await _drop(maker, sid)


# ---------------------------------------------------------------------------
# The switch off needs no migration
# ---------------------------------------------------------------------------


async def test_with_the_switch_off_a_database_without_the_column_still_serves_the_turn(
    maker_0058_only: Maker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No statement names ``short_versions`` with the switch off: load, mark and save all work."""
    monkeypatch.setattr(settings, "conversation_short_versions", False)
    maker = maker_0058_only
    sid = await _new_session(maker)
    rows = _rows("t1", "t2")
    try:
        await _seed(maker, sid, _exchange("t1"), _exchange("t2", 600))
        loaded = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        assert loaded is not None and loaded.newly_evicted, "the load read, evicted and marked"
        await session_exchanges.save_turn_exchange(
            sid,
            {
                "tool_rounds": [[RetainedCall("fetch_url", {"url": "u"}, "lorem " * 50)]],
                "evicted_results": [("t2", _call_id(_exchange("t2", 600)))],
            },
            trace_id="t3",
        )
        async with maker() as db:
            stored = await SessionRepository(db).list_tool_exchanges(sid)
        assert {e.trace_id for e in stored} == {"t1", "t2", "t3"}
    finally:
        await _drop(maker, sid)
