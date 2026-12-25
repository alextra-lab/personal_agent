"""FRE-2001 / FRE-674: the backfill of ``Turn.user_id`` and of the marks of the graph.

Runs on the test stack (Neo4j :7688, Postgres :5433; ``make test-infra-up``). Each test scopes the
run to its own sessions (``only_sessions``), so other nodes of the test graph stay out of it. The
data of a test (nodes, sessions, users) is removed at the end.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from scripts.backfill_turn_user_id import _parse_args, main, run_backfill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from personal_agent.config.settings import get_settings
from personal_agent.memory.service import MemoryService

pytestmark = pytest.mark.integration

PREFIX = "fre674-bf-"


@pytest_asyncio.fixture
async def graph() -> AsyncIterator[MemoryService]:
    """A connected memory service on the test graph; removes the seeded nodes at the end."""
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    yield svc
    async with svc.driver.session() as s:
        await s.run("MATCH (n) WHERE n.turn_id STARTS WITH $p DETACH DELETE n", p=PREFIX)
        await s.run("MATCH (n:Entity) WHERE n.name STARTS WITH $p DETACH DELETE n", p=PREFIX)
        await s.run("MATCH (n:Person) WHERE n.user_id STARTS WITH $p DETACH DELETE n", p=PREFIX)
        await s.run("MATCH (n:Session) WHERE n.session_id STARTS WITH $p DETACH DELETE n", p=PREFIX)
    await svc.disconnect()


@pytest_asyncio.fixture
async def pg() -> AsyncIterator[tuple[Any, list[UUID], list[UUID]]]:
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


async def _make_session(pg: tuple[Any, list[UUID], list[UUID]], user: UUID, vis: str) -> UUID:
    engine, users, sessions = pg
    sid = uuid4()
    async with AsyncSession(engine) as db:
        if user not in users:
            await db.execute(
                text("INSERT INTO users (user_id, email, created_at) VALUES (:u, :e, :t)"),
                {"u": user, "e": f"{user}@example.invalid", "t": datetime.now(timezone.utc)},
            )
            users.append(user)
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, visibility) "
                "VALUES (:s, :u, :t, :t, :v)"
            ),
            {"s": sid, "u": user, "t": datetime.now(timezone.utc), "v": vis},
        )
        await db.commit()
    sessions.append(sid)
    return sid


async def _turn(
    svc: MemoryService, name: str, session: str | None, user: str | None, vis: str | None = "group"
) -> str:
    turn_id = f"{PREFIX}{name}-{uuid4().hex[:6]}"
    async with svc.driver.session() as s:
        await s.run(
            "MERGE (t:Turn {turn_id: $id}) SET t.session_id = $sid, t.user_id = $uid, "
            "t.user_message = 'x', t.visibility = $vis, t.timestamp = '2026-01-01T00:00:00'",
            id=turn_id,
            sid=session,
            uid=user,
            vis=vis,
        )
    return turn_id


async def _prop(svc: MemoryService, label: str, key: str, value: str, prop: str) -> Any:
    async with svc.driver.session() as s:
        rec = await (
            await s.run(f"MATCH (n:{label} {{{key}: $v}}) RETURN n.{prop} AS p", v=value)
        ).single()
    return rec["p"] if rec else None


@pytest.mark.asyncio
async def test_dry_run_writes_nothing_apply_marks_everything_and_revert_restores(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    owner, other, stranger = uuid4(), uuid4(), uuid4()
    s_priv = await _make_session(pg, owner, "private")
    s_group = await _make_session(pg, other, "group")
    s_none = str(uuid4())  # no row in Postgres
    scope = [str(s_priv), str(s_group), s_none]

    t_priv = await _turn(graph, "priv", str(s_priv), None)
    t_group = await _turn(graph, "grp", str(s_group), None)
    t_lost = await _turn(graph, "lost", s_none, None)
    t_set = await _turn(graph, "set", str(s_priv), str(stranger))
    async with graph.driver.session() as s:
        await s.run("MERGE (x:Session {session_id: $sid}) SET x.visibility = null", sid=str(s_priv))
        # An entity created by the private turn, and one created by the group turn.
        await s.run(
            "MERGE (e:Entity {name: $n}) SET e.visibility = 'group', "
            "e.originating_trace_id = $t, e.originating_session_id = $sid",
            n=f"{PREFIX}ent-priv",
            t=t_priv,
            sid=str(s_priv),
        )
        await s.run(
            "MERGE (e:Entity {name: $n}) SET e.visibility = 'group', "
            "e.originating_trace_id = $t, e.originating_session_id = $sid",
            n=f"{PREFIX}ent-grp",
            t=t_group,
            sid=str(s_group),
        )

    fact_id = f"{PREFIX}fact-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run(
            "MERGE (f:Fact {fact_id: $id}) SET f.turn_id = $t, f.session_id = $sid, "
            "f.visibility = 'group', f.content = 'x'",
            id=fact_id,
            t=t_priv,
            sid=str(s_priv),
        )

    dry = await run_backfill(apply=False, only_sessions=scope)
    assert (dry.applied, dry.written, dry.stances_moved) == (False, 0, 0)
    assert dry.matched == 2 and dry.no_session == 1 and dry.already_set == 1
    assert dry.turns_marked == 3 and dry.turns_unowned == 1 and dry.sessions_marked == 1
    assert await _prop(graph, "Turn", "turn_id", t_priv, "user_id") is None  # nothing written
    assert await _prop(graph, "Turn", "turn_id", t_priv, "visibility") == "group"

    done = await run_backfill(apply=True, only_sessions=scope, batch_sessions=1)
    assert done.applied and done.written == 2
    assert await _prop(graph, "Turn", "turn_id", t_priv, "user_id") == str(owner)
    assert await _prop(graph, "Turn", "turn_id", t_priv, "visibility") == f"private:{owner}"
    assert await _prop(graph, "Turn", "turn_id", t_group, "visibility") == "group"  # chosen
    assert await _prop(graph, "Turn", "turn_id", t_lost, "visibility") == "private:none"
    assert await _prop(graph, "Turn", "turn_id", t_lost, "user_id") is None
    assert await _prop(graph, "Turn", "turn_id", t_set, "user_id") == str(stranger)  # kept
    assert await _prop(graph, "Session", "session_id", str(s_priv), "visibility") == (
        f"private:{owner}"
    )
    assert await _prop(graph, "Entity", "name", f"{PREFIX}ent-priv", "visibility") == (
        f"private:{owner}"
    )
    assert await _prop(graph, "Entity", "name", f"{PREFIX}ent-grp", "visibility") == "group"

    assert await _prop(graph, "Fact", "fact_id", fact_id, "visibility") == f"private:{owner}"
    again = await run_backfill(apply=True, only_sessions=scope)
    assert (again.written, again.turns_marked, again.sessions_marked, again.entities_marked) == (
        0,
        0,
        0,
        0,
    )

    back = await run_backfill(revert=True, only_sessions=scope)
    assert back.reverted
    assert await _prop(graph, "Fact", "fact_id", fact_id, "visibility") == "group"
    assert await _prop(graph, "Turn", "turn_id", t_priv, "user_id") is None
    assert await _prop(graph, "Turn", "turn_id", t_priv, "visibility") == "group"
    assert await _prop(graph, "Entity", "name", f"{PREFIX}ent-priv", "visibility") == "group"
    assert await _prop(graph, "Turn", "turn_id", t_set, "user_id") == str(stranger)  # never ours


@pytest.mark.asyncio
async def test_a_stance_of_another_user_moves_off_the_owner_node_and_back(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    owner, other = uuid4(), uuid4()
    s_own = await _make_session(pg, owner, "private")
    s_other = await _make_session(pg, other, "private")
    scope = [str(s_own), str(s_other)]
    t_own = await _turn(graph, "so", str(s_own), str(owner))
    t_other = await _turn(graph, "sx", str(s_other), str(other))
    target = f"{PREFIX}target-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run(
            "MERGE (o:Person {user_id: $o}) SET o.is_owner = true "
            "MERGE (p:Person {user_id: $p}) MERGE (c:Entity {name: $n}) SET c.visibility = 'group' "
            "CREATE (o)-[:HAS_STANCE {trace_id: $a, session_id: $sa}]->(c) "
            "CREATE (o)-[:HAS_STANCE {trace_id: $b, session_id: $sb}]->(c)",
            o=str(owner),
            p=str(other),
            n=target,
            a=t_own,
            sa=str(s_own),
            b=t_other,
            sb=str(s_other),
        )

    async def edges(user: UUID) -> int:
        async with graph.driver.session() as s:
            rec = await (
                await s.run(
                    "MATCH (:Person {user_id: $u})-[r:HAS_STANCE]->(:Entity {name: $n}) "
                    "RETURN count(r) AS n",
                    u=str(user),
                    n=target,
                )
            ).single()
        return int(rec["n"])

    dry = await run_backfill(apply=False, only_sessions=scope)
    assert dry.stances_moved == 1 and await edges(owner) == 2
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.stances_moved == 1
    assert (await edges(owner), await edges(other)) == (1, 1)
    assert (await run_backfill(apply=True, only_sessions=scope)).stances_moved == 0
    await run_backfill(revert=True, only_sessions=scope)
    assert (await edges(owner), await edges(other)) == (2, 0)
    async with graph.driver.session() as s:
        await s.run(
            "MATCH (p:Person) WHERE p.user_id IN $ids DETACH DELETE p",
            ids=[str(owner), str(other)],
        )
        await s.run("MATCH (e:Entity {name: $n}) DETACH DELETE e", n=target)


def test_the_cli_is_a_dry_run_without_the_flag_and_prints_counts_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _parse_args([]).apply is False and _parse_args([]).revert is False
    assert _parse_args(["--apply"]).apply is True
    assert _parse_args(["--revert"]).revert is True
    assert main([]) == 0  # no flag: reads the test stack, writes nothing
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "turns written (user_id):  0" in out
    # Numbers and labels only: no id of a user, a session or a turn.
    assert re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", out) is None
