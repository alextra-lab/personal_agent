"""FRE-1990 (PR 1) — the tool exchanges on real rows of the test Postgres.

The table comes from migration 0058. The fixture applies the migration file itself (it is
idempotent), so the test also proves the file. Every test refuses a database other than the test
stack, because it writes.

Marker: ``integration`` — excluded from ``make test`` because it needs a live DB.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
from personal_agent.orchestrator.session_history import (
    RetainedCall,
    StoredExchange,
    store_turn,
)
from personal_agent.service import session_exchanges
from personal_agent.service.repositories.session_repository import SessionRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "docker"
    / "postgres"
    / "migrations"
    / "0058_session_tool_exchanges.sql"
)
_LOCAL = ActiveDeployment("local-model", True, 131_072, 16_384)
_PAID = ActiveDeployment("paid-model", False, 200_000, 8_192)


@pytest_asyncio.fixture
async def maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory on the test Postgres, with the migration applied."""
    assert ":5433/" in settings.database_url, "this test writes, so it runs on the test stack"
    assert ":5433/" in settings.database_admin_url
    # The app role cannot run DDL (FRE-808), so the migration runs as the admin role.
    admin = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with admin.begin() as conn:
        # The table is new in this PR: drop an older copy of the test stack, so the file is proved.
        await conn.execute(text("DROP TABLE IF EXISTS session_tool_exchanges"))
        code = "\n".join(
            line
            for line in _MIGRATION.read_text().splitlines()
            if not line.lstrip().startswith("--")
        )
        for statement in code.split(";"):
            body = statement.strip()
            if body and body not in ("BEGIN", "COMMIT"):
                await conn.execute(text(body))
    await admin.dispose()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    # The service functions open their own session. The module factory belongs to another event loop.
    with patch.object(session_exchanges, "AsyncSessionLocal", factory):
        yield factory
    await engine.dispose()


async def _new_session(
    maker: async_sessionmaker[AsyncSession], *, last_active: datetime | None = None
) -> UUID:
    user_id, session_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    async with maker() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:uid, :email)"),
            {"uid": user_id, "email": f"fre1990-{user_id}@test.invalid"},
        )
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages)"
                " VALUES (:sid, :uid, :now, :active, '[]')"
            ),
            {"sid": session_id, "uid": user_id, "now": now, "active": last_active or now},
        )
        await db.commit()
    return session_id


async def _drop(maker: async_sessionmaker[AsyncSession], *sessions: UUID) -> None:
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


def _exchange(trace: str, words: int = 50) -> StoredExchange:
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


def _rows(*traces: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for trace in traces:
        out.append({"role": "user", "content": f"q {trace}", "trace_id": trace})
        out.append({"role": "assistant", "content": f"a {trace}", "trace_id": trace})
    return out


async def _count(maker: async_sessionmaker[AsyncSession], sid: UUID) -> int:
    async with maker() as db:
        row = await db.execute(
            text("SELECT count(*) FROM session_tool_exchanges WHERE session_id = :sid"),
            {"sid": sid},
        )
        return int(row.scalar_one())


async def test_a_saved_exchange_is_read_back_after_a_new_connection(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Save through the service function, then read through a fresh engine (a restart)."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid = await _new_session(maker)
    try:
        rounds = [[RetainedCall("bash", {"command": "ls"}, "a.txt")]]
        await session_exchanges.save_turn_exchange(sid, {"tool_rounds": rounds}, trace_id="t1")
        await session_exchanges.save_turn_exchange(sid, {"tool_rounds": rounds}, trace_id="t1")
        assert await _count(maker, sid) == 1, "a second write of the trace changes nothing"
        async with maker() as db:
            exchanges = await SessionRepository(db).list_tool_exchanges(sid)
        assert [e.trace_id for e in exchanges] == ["t1"]
        assert exchanges[0].messages[1]["content"] == "a.txt"
        assert exchanges[0].tokens > 0 and exchanges[0].evicted == frozenset()
    finally:
        await _drop(maker, sid)


async def test_a_session_without_rows_loads_as_the_stored_rows(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old session has no exchange: its history is its rows."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid = await _new_session(maker)
    rows = _rows("t1", "t2")
    try:
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            loaded = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        assert loaded is not None
        assert loaded.messages == rows and loaded.exchange_count == 0
    finally:
        await _drop(maker, sid)


async def test_the_local_model_reads_the_exchange_and_a_paid_model_after_a_switch_does_not(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model of the turn decides. Local reads the result. After a switch, a paid model gets none."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid = await _new_session(maker)
    rows = _rows("t1")
    try:
        await session_exchanges.save_turn_exchange(
            sid,
            {"tool_rounds": [[RetainedCall("fetch_url", {"url": "u"}, "PAGE-TEXT-MARKER")]]},
            trace_id="t1",
        )
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            local = await session_exchanges.load_turn_history(sid, rows, trace_id="t2")
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_PAID):
            paid = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            local_again = await session_exchanges.load_turn_history(sid, rows, trace_id="t4")
        assert local is not None and "PAGE-TEXT-MARKER" in str(local.messages)
        assert paid is None, "the caller then sends the 20-message window of today"
        assert local_again is not None and local_again.messages == local.messages
    finally:
        await _drop(maker, sid)


async def test_an_eviction_is_stored_once_and_read_back(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the limit, the load marks the oldest rows. The next load builds the same stubs."""
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 3_000)
    sid = await _new_session(maker)
    traces = ["t1", "t2", "t3"]
    try:
        async with maker() as db:
            repo = SessionRepository(db)
            for trace in traces:
                await repo.add_tool_exchange(sid, _exchange(trace, words=2_000))
        rows = _rows(*traces)
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            first = await session_exchanges.load_turn_history(sid, rows, trace_id="t4")
            second = await session_exchanges.load_turn_history(sid, rows, trace_id="t5")
        assert first is not None and second is not None
        assert first.newly_evicted, "the limit forced an eviction"
        assert second.newly_evicted == (), "the mark is stored, so nothing is evicted twice"
        assert second.messages == first.messages
        async with maker() as db:
            stored = await SessionRepository(db).list_tool_exchanges(sid)
        assert sorted((e.trace_id, c) for e in stored for c in e.evicted) == sorted(
            first.newly_evicted
        )
    finally:
        await _drop(maker, sid)


async def test_the_retention_sweep_deletes_the_rows_of_an_old_session_only(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """``prune_expired`` clears the exchanges with the messages, the same age."""
    old = await _new_session(maker, last_active=datetime.now(timezone.utc) - timedelta(days=400))
    young = await _new_session(maker)
    try:
        async with maker() as db:
            repo = SessionRepository(db)
            await repo.add_tool_exchange(old, _exchange("t1"))
            await repo.add_tool_exchange(young, _exchange("t1"))
        async with maker() as db:
            await SessionRepository(db).prune_expired(180)
        assert await _count(maker, old) == 0
        assert await _count(maker, young) == 1
    finally:
        await _drop(maker, old, young)


async def test_deleting_a_session_deletes_its_rows(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The foreign key cascades."""
    sid = await _new_session(maker)
    async with maker() as db:
        await SessionRepository(db).add_tool_exchange(sid, _exchange("t1"))
    assert await _count(maker, sid) == 1
    async with maker() as db:
        assert await SessionRepository(db).delete(sid) is True
    assert await _count(maker, sid) == 0
    await _drop(maker, sid)


def _whole_pairs_in_their_own_turn(messages: list[dict[str, Any]]) -> None:
    """Every call has its result after it, and the row before a pair is the user row of its turn."""
    for index, message in enumerate(messages):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            wanted = sorted(c["id"] for c in message["tool_calls"])
            after = index + 1
            answered = []
            while after < len(messages) and messages[after]["role"] == "tool":
                answered.append(messages[after]["tool_call_id"])
                after += 1
            assert sorted(answered) == wanted
            assert messages[index - 1]["role"] == "user"
            assert messages[index - 1]["trace_id"] == message["trace_id"]


async def test_two_turns_at_the_same_time_leave_no_broken_pair(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two saves run together. The rows of the two turns interleave. The history stays clean."""
    import asyncio

    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid = await _new_session(maker)
    try:
        rounds = [[RetainedCall("bash", {"command": "ls"}, "a.txt")]]
        await asyncio.gather(
            session_exchanges.save_turn_exchange(sid, {"tool_rounds": rounds}, trace_id="tA"),
            session_exchanges.save_turn_exchange(sid, {"tool_rounds": rounds}, trace_id="tB"),
        )
        assert await _count(maker, sid) == 2
        rows = [
            {"role": "user", "content": "qA", "trace_id": "tA"},
            {"role": "user", "content": "qB", "trace_id": "tB"},
            {"role": "assistant", "content": "aA", "trace_id": "tA"},
            {"role": "assistant", "content": "aB", "trace_id": "tB"},
        ]
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            loaded = await session_exchanges.load_turn_history(sid, rows, trace_id="t3")
        assert loaded is not None
        _whole_pairs_in_their_own_turn(loaded.messages)
        assert [
            m["content"]
            for m in loaded.messages
            if m["role"] in ("user", "assistant") and not m.get("tool_calls")
        ] == ["qA", "qB", "aA", "aB"]
    finally:
        await _drop(maker, sid)


async def test_a_patch_that_deletes_a_turn_leaves_no_replayed_orphan(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PATCH replaces ``messages``. The row of the deleted turn may stay. It is not replayed."""
    from personal_agent.service.models import SessionUpdate

    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    sid = await _new_session(maker)
    try:
        rounds = [[RetainedCall("bash", {"command": "ls"}, "PAGE-MARKER")]]
        for trace in ("t1", "t2", "t3"):
            await session_exchanges.save_turn_exchange(sid, {"tool_rounds": rounds}, trace_id=trace)
        rows = _rows("t1", "t2", "t3")
        kept = [row for row in rows if row["trace_id"] != "t2"]
        async with maker() as db:
            patched = await SessionRepository(db).update(sid, SessionUpdate(messages=kept))
        assert patched is not None and len(patched.messages) == 4
        with patch.object(session_exchanges, "resolve_active_deployment", return_value=_LOCAL):
            loaded = await session_exchanges.load_turn_history(
                sid, list(patched.messages), trace_id="t4"
            )
        assert loaded is not None
        _whole_pairs_in_their_own_turn(loaded.messages)
        assert {m["trace_id"] for m in loaded.messages if m["role"] == "tool"} == {"t1", "t3"}
        assert await _count(maker, sid) == 3, "the orphan row may stay until the session goes"
    finally:
        await _drop(maker, sid)


async def test_evicted_marks_are_added_once_and_never_removed(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The mark is a set of call ids. A second write of one id changes nothing."""
    sid = await _new_session(maker)
    try:
        exchange = _exchange("t1")
        async with maker() as db:
            repo = SessionRepository(db)
            await repo.add_tool_exchange(sid, exchange)
            await repo.mark_tool_results_evicted(sid, [("t1", "call_a")])
            await repo.mark_tool_results_evicted(sid, [("t1", "call_a"), ("t1", "call_b")])
        async with maker() as db:
            stored = await SessionRepository(db).list_tool_exchanges(sid)
        assert stored[0].evicted == frozenset({"call_a", "call_b"})
    finally:
        await _drop(maker, sid)


async def test_the_app_role_holds_the_rights_that_the_grant_names(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The migration grants SELECT, INSERT, UPDATE and DELETE to ``seshat_app`` by name."""
    async with maker() as db:
        row = await db.execute(
            text(
                "SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
                "FROM information_schema.role_table_grants "
                "WHERE table_name = 'session_tool_exchanges' AND grantee = 'seshat_app'"
            )
        )
        assert row.scalar_one() == "DELETE,INSERT,SELECT,UPDATE"


def test_the_consolidation_never_reads_the_table() -> None:
    """The second brain reads the answer rows and the captures, not the kept tool results."""
    root = Path(__file__).resolve().parents[3] / "src" / "personal_agent"
    readers = [
        path
        for path in root.rglob("*.py")
        if "session_tool_exchanges" in path.read_text() or "list_tool_exchanges" in path.read_text()
    ]
    assert sorted(p.name for p in readers) == [
        "models.py",
        "session_exchanges.py",
        "session_history.py",
        "session_repository.py",
        "tool_result_versions.py",  # the writer of the short versions (FRE-1993)
    ]
