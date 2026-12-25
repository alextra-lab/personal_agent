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
from scripts.backfill_turn_user_id import (
    BackfillAbortError,
    _parse_args,
    main,
    run_backfill,
)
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
        await s.run(
            "MATCH (e:Entity)-[:HAS_MARK_DESCRIPTION]->(d) WHERE e.name STARTS WITH $p "
            "DETACH DELETE d",
            p=PREFIX,
        )
        await s.run(
            "MATCH (e:Entity)-[:HAD_DESCRIPTION]->(d) WHERE e.name STARTS WITH $p DETACH DELETE d",
            p=PREFIX,
        )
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
    assert _parse_args(["--apply", "--max-unowned-turns", "5"]).apply is True
    with pytest.raises(SystemExit):  # a write needs the limit of turns without an owner
        _parse_args(["--apply"])
    assert _parse_args(["--revert"]).revert is True
    assert main([]) == 0  # no flag: reads the test stack, writes nothing
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "turns written (user_id):  0" in out
    # Numbers and labels only: no id of a user, a session or a turn.
    assert re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", out) is None


@pytest.mark.asyncio
async def test_a_turn_with_no_session_row_takes_the_mark_of_its_own_user_else_nobody(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 3: Turn.user_id is the owner when the session row is gone."""
    gone_user = str(uuid4())
    s_gone = str(uuid4())  # no row in Postgres
    t_user = await _turn(graph, "gone-user", s_gone, gone_user)
    t_none = await _turn(graph, "gone-none", s_gone, None)
    t_nil = await _turn(graph, "gone-nil", s_gone, "00000000-0000-0000-0000-000000000000")
    done = await run_backfill(apply=True, only_sessions=[s_gone])
    assert await _prop(graph, "Turn", "turn_id", t_user, "visibility") == f"private:{gone_user}"
    assert await _prop(graph, "Turn", "turn_id", t_none, "visibility") == "private:none"
    assert await _prop(graph, "Turn", "turn_id", t_nil, "visibility") == "private:none"
    assert (done.turns_by_own_user, done.turns_unowned) == (1, 2)


@pytest.mark.asyncio
async def test_session_ids_are_compared_in_the_normalised_form_in_every_step(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 3: an upper-case id in the graph still finds its Postgres row."""
    owner = uuid4()
    sid = await _make_session(pg, owner, "private")
    stored = str(sid).upper()
    t = await _turn(graph, "upper", stored, None, vis="group")
    async with graph.driver.session() as s:
        await s.run("MERGE (x:Session {session_id: $sid}) SET x.visibility = 'group'", sid=stored)
    done = await run_backfill(apply=True, only_sessions=[str(sid)])
    assert await _prop(graph, "Turn", "turn_id", t, "user_id") == str(owner)
    assert await _prop(graph, "Turn", "turn_id", t, "visibility") == f"private:{owner}"
    assert await _prop(graph, "Session", "session_id", stored, "visibility") == f"private:{owner}"
    assert done.turns_unowned == 0
    await run_backfill(revert=True, only_sessions=[str(sid)])
    assert await _prop(graph, "Turn", "turn_id", t, "visibility") == "group"


@pytest.mark.asyncio
async def test_too_many_turns_without_an_owner_stop_the_run_before_any_write(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    owner = uuid4()
    s_known = await _make_session(pg, owner, "private")
    s_gone = str(uuid4())
    t_known = await _turn(graph, "known", str(s_known), None)
    await _turn(graph, "g1", s_gone, None)
    await _turn(graph, "g2", s_gone, None)
    scope = [str(s_known), s_gone]
    with pytest.raises(BackfillAbortError):
        await run_backfill(apply=True, only_sessions=scope, max_unowned_turns=1)
    assert await _prop(graph, "Turn", "turn_id", t_known, "user_id") is None  # nothing written
    assert await _prop(graph, "Turn", "turn_id", t_known, "visibility") == "group"
    await run_backfill(apply=True, only_sessions=scope, max_unowned_turns=2)
    assert await _prop(graph, "Turn", "turn_id", t_known, "visibility") == f"private:{owner}"


@pytest.mark.asyncio
async def test_an_entity_with_no_origin_and_no_turn_stays_unmarked_and_is_counted(
    graph: MemoryService,
) -> None:
    """Review point 4: fail closed. ``--seed-entities`` must name the count that was read."""
    name = f"{PREFIX}orphan-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run("MERGE (e:Entity {name: $n}) SET e.visibility = null", n=name)
        await s.run(
            "MERGE (e:Entity {name: $n}) SET e.visibility = 'group'", n=f"{name}-open"
        )  # marked group, no turn
    dry = await run_backfill(apply=False)
    assert dry.entities_orphan >= 1 and dry.entities_open_without_turn >= 1
    assert dry.entities_seed == 0 and dry.entities_unmarked >= 1
    # A scoped apply never marks it, and a wrong count stops the run before any write.
    await run_backfill(apply=True, only_sessions=[str(uuid4())])
    assert await _prop(graph, "Entity", "name", name, "visibility") is None
    with pytest.raises(BackfillAbortError):
        await run_backfill(apply=True, seed_entities=dry.entities_orphan + 1000)
    assert await _prop(graph, "Entity", "name", name, "visibility") is None
    # The dry run with the right count only reads.
    seen = await run_backfill(apply=False, seed_entities=dry.entities_orphan)
    assert seen.entities_seed == dry.entities_orphan
    assert await _prop(graph, "Entity", "name", name, "visibility") is None


@pytest.mark.asyncio
async def test_the_mark_follows_the_turn_that_wrote_the_description_and_keeps_the_first_text(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 5: the first turn is B's, the current description is A's."""
    user_a, user_b = uuid4(), uuid4()
    s_a = await _make_session(pg, user_a, "private")
    s_b = await _make_session(pg, user_b, "private")
    scope = [str(s_a), str(s_b)]
    t_a = await _turn(graph, "da", str(s_a), None)
    t_b = await _turn(graph, "db", str(s_b), None)
    name = f"{PREFIX}ent-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run(
            "MERGE (e:Entity {name: $n}) SET e.visibility = 'group', e.description = 'A text', "
            "e.originating_trace_id = $tb, e.originating_session_id = $sb "
            "CREATE (e)-[:HAD_DESCRIPTION]->(:EntityDescriptionVersion {text: 'B text', "
            "confidence: 0.8, valid_to: datetime(), source_trace_id: $ta})",
            n=name,
            ta=t_a,
            tb=t_b,
            sb=str(s_b),
        )
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.entities_marked >= 1 and done.entities_split == 1
    assert await _prop(graph, "Entity", "name", name, "visibility") == f"private:{user_a}"
    async with graph.driver.session() as s:
        rows = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) "
                "RETURN d.visibility AS v, d.text AS t",
                n=name,
            )
        ).data()
    assert rows == [{"v": f"private:{user_b}", "t": "B text"}]  # B keeps the first text
    assert (await run_backfill(apply=True, only_sessions=scope)).entities_split == 0
    await run_backfill(revert=True, only_sessions=scope)
    assert await _prop(graph, "Entity", "name", name, "visibility") == "group"
    async with graph.driver.session() as s:
        rec = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) RETURN count(d) AS n",
                n=name,
            )
        ).single()
    assert rec is not None and rec["n"] == 0  # the way back removes what the script made


@pytest.mark.asyncio
async def test_moving_a_stance_reopens_the_stance_that_it_had_superseded(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 6: owner stance 1, then user B's stance (on the owner node), then owner stance 2."""
    owner, other = uuid4(), uuid4()
    s_own = await _make_session(pg, owner, "private")
    s_other = await _make_session(pg, other, "private")
    scope = [str(s_own), str(s_other)]
    t_own1 = await _turn(graph, "r1", str(s_own), str(owner))
    t_own2 = await _turn(graph, "r2", str(s_own), str(owner))
    t_other = await _turn(graph, "rx", str(s_other), str(other))
    target = f"{PREFIX}target-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run(
            "MERGE (o:Person {user_id: $o}) SET o.is_owner = true "
            "MERGE (p:Person {user_id: $p}) MERGE (c:Entity {name: $n}) SET c.visibility = 'group' "
            "CREATE (o)-[:HAS_STANCE {trace_id: $a, session_id: $sa, valid_from: '2026-01-01', "
            "valid_to: '2026-02-01', invalid_at: '2026-02-01T00:00'}]->(c) "
            "CREATE (o)-[:HAS_STANCE {trace_id: $b, session_id: $sb, valid_from: '2026-02-01', "
            "valid_to: '2026-03-01', invalid_at: '2026-03-01T00:00'}]->(c) "
            "CREATE (o)-[:HAS_STANCE {trace_id: $c2, session_id: $sa, valid_from: '2026-03-01', valid_to: null, "
            "invalid_at: null}]->(c)",
            o=str(owner),
            p=str(other),
            n=target,
            a=t_own1,
            b=t_other,
            c2=t_own2,
            sa=str(s_own),
            sb=str(s_other),
        )

    async def owner_edges() -> list[tuple[str, Any, Any]]:
        async with graph.driver.session() as s:
            rows = await (
                await s.run(
                    "MATCH (:Person {user_id: $u})-[r:HAS_STANCE]->(:Entity {name: $n}) "
                    "RETURN r.valid_from AS vf, r.valid_to AS vt, r.invalid_at AS ia "
                    "ORDER BY r.valid_from",
                    u=str(owner),
                    n=target,
                )
            ).data()
        return [(r["vf"], r["vt"], r["ia"]) for r in rows]

    done = await run_backfill(apply=True, only_sessions=scope)
    # Two edges change: the first owner stance (it ended at B's) and B's own stance (it ended at
    # the second owner stance, which stays on the other node).
    assert (done.stances_moved, done.stances_reopened) == (1, 2)
    # The first owner stance now lasts until the second one, as if B had never spoken.
    assert await owner_edges() == [
        ("2026-01-01", "2026-03-01", "2026-02-01T00:00"),
        ("2026-03-01", None, None),
    ]
    async with graph.driver.session() as s:
        rec = await (
            await s.run(
                "MATCH (:Person {user_id: $u})-[r:HAS_STANCE]->(:Entity {name: $n}) "
                "RETURN r.valid_from AS vf, r.valid_to AS vt, r.invalid_at AS ia",
                u=str(other),
                n=target,
            )
        ).single()
    assert rec is not None and (rec["vf"], rec["vt"], rec["ia"]) == ("2026-02-01", None, None)
    await run_backfill(revert=True, only_sessions=scope)
    assert await owner_edges() == [
        ("2026-01-01", "2026-02-01", "2026-02-01T00:00"),
        ("2026-02-01", "2026-03-01", "2026-03-01T00:00"),
        ("2026-03-01", None, None),
    ]
    async with graph.driver.session() as s:
        await s.run(
            "MATCH (p:Person) WHERE p.user_id IN $ids DETACH DELETE p",
            ids=[str(owner), str(other)],
        )
        await s.run("MATCH (e:Entity {name: $n}) DETACH DELETE e", n=target)


async def _entity_with_chain(
    svc: MemoryService,
    name: str,
    *,
    origin: str | None,
    versions: list[tuple[str, str | None]],
    current: str,
    mark: str | None = "group",
) -> None:
    """Seed an entity whose texts were written in order: the origin text, then each version.

    ``versions`` lists ``(text, source_trace_id)`` oldest first. A version holds the text that a
    later write replaced, and ``source_trace_id`` is the turn of that later write.
    """
    async with svc.driver.session() as s:
        await s.run(
            "MERGE (e:Entity {name: $n}) SET e.visibility = $mark, e.description = $cur, "
            "e.originating_trace_id = $origin "
            "WITH e OPTIONAL MATCH (t:Turn {turn_id: $origin}) "
            "SET e.originating_session_id = t.session_id",
            n=name,
            mark=mark,
            cur=current,
            origin=origin,
        )
        for i, (body, src) in enumerate(versions):
            await s.run(
                "MATCH (e:Entity {name: $n}) CREATE (e)-[:HAD_DESCRIPTION]->"
                "(:EntityDescriptionVersion {text: $t, confidence: 0.8, source_trace_id: $src, "
                "valid_to: datetime('2026-02-0' + $i + 'T00:00:00Z')})",
                n=name,
                t=body,
                src=src,
                i=str(i + 1),
            )


async def _mark_texts(svc: MemoryService, name: str) -> dict[str, str]:
    async with svc.driver.session() as s:
        rows = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) "
                "RETURN d.visibility AS v, d.text AS t",
                n=name,
            )
        ).data()
    return {r["v"]: r["t"] for r in rows}


@pytest.mark.asyncio
async def test_an_entity_whose_description_writer_is_unknown_is_left_unmarked_not_given_the_origin(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 1: no fall back to the origin turn, it could show the owner's text to another user."""
    user_a = uuid4()
    s_a = await _make_session(pg, user_a, "private")
    scope = [str(s_a)]
    t_a = await _turn(graph, "ua", str(s_a), None)
    name = f"{PREFIX}unk-{uuid4().hex[:6]}"
    await _entity_with_chain(
        graph,
        name,
        origin=t_a,
        versions=[("first text", f"{PREFIX}no-such-turn")],
        current="text of a writer that nobody can name",
    )
    dry = await run_backfill(apply=False, only_sessions=scope)
    assert dry.entities_unresolved == 1
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.entities_unresolved == 1
    # The mark was 'group' (the old world). It is gone, and it is not the mark of the origin turn.
    assert await _prop(graph, "Entity", "name", name, "visibility") is None
    # The user of the origin turn still keeps the first text under their own mark.
    assert await _mark_texts(graph, name) == {f"private:{user_a}": "first text"}
    await run_backfill(revert=True, only_sessions=scope)
    assert await _prop(graph, "Entity", "name", name, "visibility") == "group"


@pytest.mark.asyncio
async def test_each_user_keeps_their_newest_own_description_also_one_who_wrote_a_middle_version(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 3: B wrote texts 0 and 2, A text 1, C the current one."""
    user_a, user_b, user_c = uuid4(), uuid4(), uuid4()
    s_a = await _make_session(pg, user_a, "private")
    s_b = await _make_session(pg, user_b, "private")
    s_c = await _make_session(pg, user_c, "private")
    scope = [str(s_a), str(s_b), str(s_c)]
    t_a = await _turn(graph, "ma", str(s_a), None)
    t_b = await _turn(graph, "mb", str(s_b), None)
    t_c = await _turn(graph, "mc", str(s_c), None)
    name = f"{PREFIX}chain-{uuid4().hex[:6]}"
    await _entity_with_chain(
        graph,
        name,
        origin=t_b,
        # text 0 (B) is replaced by A, text 1 (A) by B, text 2 (B) by C; the current text is C's.
        versions=[("b old", t_a), ("a middle", t_b), ("b newest", t_c)],
        current="c current",
    )
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.entities_split == 1 and done.texts_unattributed == 0
    assert await _prop(graph, "Entity", "name", name, "visibility") == f"private:{user_c}"
    assert await _mark_texts(graph, name) == {
        f"private:{user_b}": "b newest",  # the newest of the two texts of B
        f"private:{user_a}": "a middle",  # a middle version still belongs to its writer
    }
    assert (await run_backfill(apply=True, only_sessions=scope)).entities_split == 0


@pytest.mark.asyncio
async def test_a_text_whose_writer_is_not_known_goes_to_nobody_and_is_counted(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review point 3: text 1 has no known writer. It is stored for no user."""
    user_b, user_c = uuid4(), uuid4()
    s_b = await _make_session(pg, user_b, "private")
    s_c = await _make_session(pg, user_c, "private")
    scope = [str(s_b), str(s_c)]
    t_b = await _turn(graph, "ub", str(s_b), None)
    t_c = await _turn(graph, "uc", str(s_c), None)
    name = f"{PREFIX}nobody-{uuid4().hex[:6]}"
    await _entity_with_chain(
        graph,
        name,
        origin=t_b,
        versions=[("b first", None), ("text of nobody", t_c)],
        current="c current",
    )
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.texts_unattributed == 1
    assert await _mark_texts(graph, name) == {f"private:{user_b}": "b first"}
    assert await _prop(graph, "Entity", "name", name, "visibility") == f"private:{user_c}"


@pytest.mark.asyncio
async def test_the_dry_run_knows_the_future_marks_before_anything_is_written(
    graph: MemoryService, pg: tuple[Any, list[UUID], list[UUID]]
) -> None:
    """Review of the run book: the counts per user, moved and unmarked come from Postgres."""
    user_a, user_b = uuid4(), uuid4()
    s_a = await _make_session(pg, user_a, "private")
    s_b = await _make_session(pg, user_b, "group")
    scope = [str(s_a), str(s_b)]
    t_a = await _turn(graph, "fa", str(s_a), None)
    t_b = await _turn(graph, "fb", str(s_b), None)
    names = [f"{PREFIX}fut-{i}-{uuid4().hex[:4]}" for i in range(3)]
    await _entity_with_chain(graph, names[0], origin=t_a, versions=[], current="a", mark=None)
    await _entity_with_chain(graph, names[1], origin=t_b, versions=[], current="b", mark=None)
    await _entity_with_chain(graph, names[2], origin=None, versions=[], current="x", mark=None)
    before = {n: await _prop(graph, "Entity", "name", n, "visibility") for n in names}
    dry = await run_backfill(apply=False, only_sessions=scope)
    after_dry = {n: await _prop(graph, "Entity", "name", n, "visibility") for n in names}
    assert before == after_dry  # a dry run writes nothing, though the turns still carry old marks
    assert dry.entities_marked == 2
    done = await run_backfill(apply=True, only_sessions=scope)
    assert done.entities_marked == 2
    again = await run_backfill(apply=False, only_sessions=scope)
    # What the dry run said before the write is what the graph holds after it.
    assert again.entities_per_user == dry.entities_per_user
    assert again.entities_group == dry.entities_group
    assert again.entities_unmarked == dry.entities_unmarked
    assert await _prop(graph, "Entity", "name", names[0], "visibility") == f"private:{user_a}"
    assert await _prop(graph, "Entity", "name", names[1], "visibility") == "group"


@pytest.mark.asyncio
async def test_entities_marked_open_with_no_turn_lose_the_mark_unless_they_are_kept(
    graph: MemoryService,
) -> None:
    """Nobody chose Group for them. Only an unscoped run clears them, and ``keep`` stops it."""
    name = f"{PREFIX}open-{uuid4().hex[:6]}"
    async with graph.driver.session() as s:
        await s.run("MERGE (e:Entity {name: $n}) SET e.visibility = 'public'", n=name)
    dry = await run_backfill(apply=False)
    assert dry.entities_open_without_turn >= 1
    limit = 10**9  # the turns of other tests that hold no owner are not what this test checks
    kept = await run_backfill(apply=True, max_unowned_turns=limit, keep_open_entities=True)
    assert kept.entities_open_without_turn >= 1
    assert await _prop(graph, "Entity", "name", name, "visibility") == "public"
    await run_backfill(apply=True, max_unowned_turns=limit)
    assert await _prop(graph, "Entity", "name", name, "visibility") is None
    await run_backfill(revert=True)
    assert await _prop(graph, "Entity", "name", name, "visibility") == "public"
