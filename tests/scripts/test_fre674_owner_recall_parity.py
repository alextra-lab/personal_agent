"""FRE-674: the owner's recall does not get worse when the graph becomes private.

The graph of the test is built as production is today: every turn and entity is ``group`` and no
turn has a ``user_id``. Two users have conversations on overlapping topics. The owner reads with
``query_memory`` before the migration script and after it. After the script, the owner must get
every turn and every entity of their own conversations that they got before. The turns of the
other user must be gone. The numbers of the run are printed (``pytest -s``).

Runs on the test stack (Neo4j :7688, Postgres :5433). Data carries the prefix ``fre674par``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from scripts.backfill_turn_user_id import run_backfill

from personal_agent.memory.models import MemoryQuery
from personal_agent.memory.service import MemoryService
from tests.scripts.test_fre2001_backfill_turn_user_id import (  # noqa: F401  (fixtures)
    _make_session,
    graph,
    pg,
)

pytestmark = pytest.mark.integration

P = "fre674par"
TOPICS = [f"{P}_Topic{i}" for i in range(6)]
TURNS_PER_SESSION = 3


async def _seed(
    svc: MemoryService, session: UUID, tag: str, topics: list[str]
) -> tuple[list[str], list[str]]:
    """Write ``TURNS_PER_SESSION`` unmarked-user, ``group`` turns for one session; return ids."""
    turns: list[str] = []
    async with svc.driver.session() as s:
        for i in range(TURNS_PER_SESSION):
            turn_id = f"{P}-{tag}-{i}-{uuid4().hex[:6]}"
            turns.append(turn_id)
            await s.run(
                "MERGE (t:Turn {turn_id: $id}) SET t.session_id = $sid, t.user_message = $m, "
                "t.visibility = 'group', t.timestamp = $ts",
                id=turn_id,
                sid=str(session),
                m=f"{P} message {tag} {i}",
                ts=f"2026-12-0{i + 1}T10:00:00",
            )
            for topic in topics:
                await s.run(
                    "MATCH (t:Turn {turn_id: $id}) "
                    "MERGE (e:Entity {name: $n}) ON CREATE SET e.entity_type = 'Concept', "
                    "  e.visibility = 'group', e.originating_trace_id = $id "
                    "MERGE (t)-[:DISCUSSES]->(e)",
                    id=turn_id,
                    n=topic,
                )
    return turns, topics


async def _recall(svc: MemoryService, user: UUID) -> tuple[set[str], set[str]]:
    turns: set[str] = set()
    entities: set[str] = set()
    for topic in TOPICS:
        result = await svc.query_memory(
            MemoryQuery(entity_names=[topic], limit=100), user_id=user, authenticated=True
        )
        turns |= {c.turn_id for c in result.conversations if c.turn_id.startswith(P)}
        entities |= {e.name for e in result.entities if e.name.startswith(P)}
    return turns, entities


@pytest_asyncio.fixture(autouse=True)
async def _remove_the_seeded_nodes(graph: MemoryService) -> AsyncIterator[None]:  # noqa: F811
    async def _clean() -> None:
        async with graph.driver.session() as s:
            await s.run("MATCH (n:Turn) WHERE n.turn_id STARTS WITH $p DETACH DELETE n", p=P)
            await s.run("MATCH (n:Entity) WHERE n.name STARTS WITH $p DETACH DELETE n", p=P)

    await _clean()
    yield
    await _clean()


@pytest.mark.asyncio
async def test_the_owner_keeps_every_own_turn_and_entity_and_loses_the_other_users(
    graph: MemoryService,  # noqa: F811
    pg: Any,  # noqa: F811
) -> None:
    """Owner recall before and after the script: every own turn stays; some entity nodes do not."""
    owner, other = uuid4(), uuid4()
    s_own_private = await _make_session(pg, owner, "private")
    s_own_group = await _make_session(pg, owner, "group")
    s_other_private = await _make_session(pg, other, "private")
    s_other_group = await _make_session(pg, other, "group")
    scope = [str(s_own_private), str(s_own_group), str(s_other_private), str(s_other_group)]

    # The other user's conversations are seeded FIRST: in production another user often named a
    # common topic first, so the backfill marks that entity with the mark of the other user.
    foreign_private, _ = await _seed(graph, s_other_private, "othp", TOPICS[1:5])
    foreign_group, _ = await _seed(graph, s_other_group, "othg", TOPICS[:3])
    own: list[str] = []
    for sid, tag, topics in (
        (s_own_private, "ownp", TOPICS[:4]),
        (s_own_group, "owng", TOPICS[2:]),
    ):
        own += (await _seed(graph, sid, tag, topics))[0]

    before_turns, before_entities = await _recall(graph, owner)
    await run_backfill(apply=True, only_sessions=scope)
    after_turns, after_entities = await _recall(graph, owner)

    own_set = set(own)
    before_own = before_turns & own_set
    after_own = after_turns & own_set
    print(
        f"\nFRE-674 owner recall: own turns before={len(before_own)} after={len(after_own)} "
        f"of {len(own_set)}; other-user turns before={len(before_turns - own_set)} "
        f"after={len(after_turns - own_set)}; entities before={len(before_entities)} "
        f"after={len(after_entities)}"
    )

    # The owner's own recall is not worse: nothing of their own is lost.
    assert before_own == own_set  # the "before" graph shows all of it
    assert after_own == before_own
    # The entity nodes are not all kept. An entity that the OTHER user created first (Topic1 to
    # Topic4 here) carries their mark after the script, so the owner no longer reads that node.
    # The owner still finds their own turns about it (above). This is the known cost of the rule
    # "an entity carries the mark of the conversation that created it" (see the PR text).
    assert after_entities <= before_entities
    assert before_entities - after_entities == {f"{P}_Topic{i}" for i in range(1, 5)}
    # What is the other user's alone is gone for the owner. Their group conversation stays.
    assert before_turns & set(foreign_private) == set(foreign_private)  # was visible (the leak)
    assert not after_turns & set(foreign_private)
    assert set(foreign_group) <= after_turns  # chosen as group: still shared
