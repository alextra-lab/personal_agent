"""FRE-2033 — the early read and the next turn load the same history from real rows.

The read loads the history with an empty question and stores the marks of the results that the
limit removes. The next turn loads it with its question. This test runs both on the test Postgres
and checks that the turn finds the same messages, and that no second mark is written, with the
search over removed results on and off. Two loads at the same time must leave one set of marks.

Marker: ``integration`` — it needs the test stack. Every test refuses a database other than it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from personal_agent.config import settings
from personal_agent.config.model_loader import ActiveDeployment
from personal_agent.orchestrator.session_history import RetainedCall, StoredExchange, store_turn
from personal_agent.service import session_exchanges
from personal_agent.service.repositories.session_repository import SessionRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_LOCAL = ActiveDeployment("local-model", True, 131_072, 16_384)
_TRACES = ("t1", "t2", "t3", "t4")
_QUESTION = "Which page was the longest?"


@pytest_asyncio.fixture
async def maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory on the test Postgres. The table exists in ``init.sql``."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    with patch.object(session_exchanges, "AsyncSessionLocal", factory):
        yield factory
    await engine.dispose()


async def _new_session(maker: async_sessionmaker[AsyncSession]) -> UUID:
    user_id, session_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with maker() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:uid, :email)"),
            {"uid": user_id, "email": f"fre2033-{user_id}@test.invalid"},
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


async def _drop(maker: async_sessionmaker[AsyncSession], sid: UUID) -> None:
    async with maker() as db:
        row = await db.execute(
            text("SELECT user_id FROM sessions WHERE session_id = :sid"), {"sid": sid}
        )
        user = row.scalar_one_or_none()
        await db.execute(text("DELETE FROM sessions WHERE session_id = :sid"), {"sid": sid})
        if user is not None:
            await db.execute(text("DELETE FROM users WHERE user_id = :uid"), {"uid": user})
        await db.commit()


def _exchange(trace: str) -> StoredExchange:
    exchange = store_turn(
        [
            [
                RetainedCall(
                    "fetch_url", {"url": f"https://example.invalid/{trace}"}, "lorem " * 1_500
                )
            ]
        ],
        trace,
    )
    assert exchange is not None
    return exchange


def _rows() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for trace in _TRACES:
        out.append({"role": "user", "content": f"q {trace}", "trace_id": trace})
        out.append({"role": "assistant", "content": f"a {trace}", "trace_id": trace})
    return out


async def _seed(maker: async_sessionmaker[AsyncSession]) -> UUID:
    sid = await _new_session(maker)
    async with maker() as db:
        repo = SessionRepository(db)
        for trace in _TRACES:
            await repo.add_tool_exchange(sid, _exchange(trace))
    return sid


async def _marks(maker: async_sessionmaker[AsyncSession], sid: UUID) -> list[tuple[str, str]]:
    async with maker() as db:
        stored = await SessionRepository(db).list_tool_exchanges(sid)
    return sorted((e.trace_id, c) for e in stored for c in e.evicted)


async def _load(sid: UUID, question: str | None, trace: str) -> Any:
    with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
        loaded = await session_exchanges.load_turn_history(
            sid, _rows(), trace_id=trace, question=question
        )
    assert loaded is not None
    return loaded


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("limit", [3_000, 6_000, 9_000, 200_000])
async def test_the_turn_after_the_read_finds_the_same_messages_and_writes_no_new_mark(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    search: bool,
    limit: int,
) -> None:
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_search_evicted_results", search)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", limit)
    sid = await _seed(maker)
    try:
        read = await _load(sid, "", "read")
        after_read = await _marks(maker, sid)
        if limit <= 6_000:
            assert after_read, "the limit must remove a result, or the test proves nothing"
        turn = await _load(sid, _QUESTION, "turn")
        assert turn.messages == read.messages
        assert turn.newly_evicted == (), "the read stored every mark that the turn needs"
        assert await _marks(maker, sid) == after_read
        assert sorted(read.newly_evicted) == after_read
    finally:
        await _drop(maker, sid)


@pytest.mark.parametrize("search", [False, True])
async def test_a_read_and_a_turn_at_the_same_time_leave_one_set_of_marks(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, search: bool
) -> None:
    """A question that arrives between the load and the mark never sees half of a change."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_search_evicted_results", search)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 6_000)
    sid = await _seed(maker)
    alone = await _seed(maker)
    try:
        expected = await _load(alone, _QUESTION, "alone")
        read, turn = await asyncio.gather(_load(sid, "", "read"), _load(sid, _QUESTION, "turn"))
        assert read.messages == turn.messages == expected.messages
        later = await _load(sid, _QUESTION, "later")
        assert later.messages == expected.messages and later.newly_evicted == ()
        assert await _marks(maker, sid) == await _marks(maker, alone)
    finally:
        await _drop(maker, sid)
        await _drop(maker, alone)
