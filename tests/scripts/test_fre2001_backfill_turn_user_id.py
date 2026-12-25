"""FRE-2001: the backfill of ``Turn.user_id`` from ``sessions.user_id``.

Runs on the test stack (Neo4j :7688, Postgres :5433; ``make test-infra-up``). Each test scopes the
run to its own sessions (``only_sessions``), so other turns of the test graph stay out of it. The
data of a test (turns, sessions, users) is removed at the end.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from scripts.backfill_turn_user_id import BackfillReport, _parse_args, main, run_backfill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from personal_agent.config.settings import get_settings
from personal_agent.memory.service import MemoryService

pytestmark = pytest.mark.integration

PREFIX = "fre2001-bf-"


@pytest_asyncio.fixture
async def graph() -> AsyncIterator[MemoryService]:
    """A connected memory service on the test graph; removes the seeded turns at the end."""
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    yield svc
    async with svc.driver.session() as session:
        await session.run("MATCH (t:Turn) WHERE t.turn_id STARTS WITH $p DETACH DELETE t", p=PREFIX)
    await svc.disconnect()


@pytest_asyncio.fixture
async def pg() -> AsyncIterator[tuple[object, list[UUID], list[UUID]]]:
    """An engine, plus the lists of the users and sessions that the test created."""
    engine = create_async_engine(get_settings().database_url)
    users: list[UUID] = []
    sessions: list[UUID] = []
    yield engine, users, sessions
    async with AsyncSession(engine) as db:
        for sid in sessions:
            await db.execute(text("DELETE FROM sessions WHERE session_id = :s"), {"s": sid})
        for uid in users:
            await db.execute(text("DELETE FROM users WHERE user_id = :u"), {"u": uid})
        await db.commit()
    await engine.dispose()


async def _make_session(pg: tuple[object, list[UUID], list[UUID]], user: UUID) -> UUID:
    engine, users, sessions = pg
    sid = uuid4()
    async with AsyncSession(engine) as db:  # type: ignore[arg-type]
        if user not in users:
            await db.execute(
                text("INSERT INTO users (user_id, email, created_at) VALUES (:u, :e, :t)"),
                {"u": user, "e": f"{user}@example.invalid", "t": datetime.now(timezone.utc)},
            )
            users.append(user)
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at) "
                "VALUES (:s, :u, :t, :t)"
            ),
            {"s": sid, "u": user, "t": datetime.now(timezone.utc)},
        )
        await db.commit()
    sessions.append(sid)
    return sid


async def _turn(svc: MemoryService, name: str, session: str | None, user: str | None) -> str:
    turn_id = f"{PREFIX}{name}-{uuid4().hex[:6]}"
    async with svc.driver.session() as s:
        await s.run(
            "MERGE (t:Turn {turn_id: $id}) SET t.session_id = $sid, t.user_id = $uid, "
            "t.user_message = 'x', t.visibility = 'group'",
            id=turn_id,
            sid=session,
            uid=user,
        )
    return turn_id


async def _user_of(svc: MemoryService, turn_id: str) -> str | None:
    async with svc.driver.session() as s:
        rec = await (
            await s.run("MATCH (t:Turn {turn_id: $id}) RETURN t.user_id AS u", id=turn_id)
        ).single()
    return rec["u"] if rec else None


@pytest.mark.asyncio
async def test_dry_run_counts_and_writes_nothing_then_apply_fills_only_null_turns(
    graph: MemoryService, pg: tuple[object, list[UUID], list[UUID]]
) -> None:
    owner, other, stranger = uuid4(), uuid4(), uuid4()
    s_owner = await _make_session(pg, owner)
    s_other = await _make_session(pg, other)
    s_none = str(uuid4())  # no row in Postgres
    scope = [str(s_owner), str(s_other), s_none]

    t_owner = [
        await _turn(graph, "o1", str(s_owner), None),
        await _turn(graph, "o2", str(s_owner), None),
    ]
    t_other = await _turn(graph, "x1", str(s_other), None)
    t_lost = await _turn(graph, "lost", s_none, None)
    t_nosession = await _turn(graph, "nos", None, None)
    # Already set: the value stays, even when it differs from the user of the session.
    t_set = await _turn(graph, "set", str(s_owner), str(stranger))

    dry = await run_backfill(apply=False, only_sessions=scope)
    assert dry == BackfillReport(
        applied=False, already_set=1, matched=3, no_session=1, users=2, written=0
    )
    assert await _user_of(graph, t_owner[0]) is None  # the dry run wrote nothing

    done = await run_backfill(apply=True, only_sessions=scope, batch_sessions=1)
    assert (done.applied, done.matched, done.no_session, done.users, done.written) == (
        True,
        3,
        1,
        2,
        3,
    )
    assert [await _user_of(graph, t) for t in t_owner] == [str(owner)] * 2
    assert await _user_of(graph, t_other) == str(other)
    assert await _user_of(graph, t_lost) is None  # no session: stays NULL
    assert await _user_of(graph, t_nosession) is None  # no session id: stays NULL
    assert await _user_of(graph, t_set) == str(stranger)  # a set value is never changed


@pytest.mark.asyncio
async def test_a_second_run_writes_nothing(
    graph: MemoryService, pg: tuple[object, list[UUID], list[UUID]]
) -> None:
    user = uuid4()
    sid = await _make_session(pg, user)
    await _turn(graph, "again", str(sid), None)
    first = await run_backfill(apply=True, only_sessions=[str(sid)])
    second = await run_backfill(apply=True, only_sessions=[str(sid)])
    assert first.written == 1
    assert (second.matched, second.written, second.already_set) == (0, 0, 1)


def test_the_cli_is_a_dry_run_without_the_flag_and_prints_counts_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _parse_args([]).apply is False
    assert _parse_args(["--apply"]).apply is True
    assert main([]) == 0  # no flag: reads the test stack, writes nothing
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "turns written:            0" in out
    # Numbers and labels only: no id of a user, a session or a turn.
    assert re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", out) is None
