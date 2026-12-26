"""FRE-674: a conversation of another mark never changes what an entity of a first mark holds.

Runs on the test stack (Neo4j :7688). User A names an entity in a private conversation. User B names
the same entity in a private conversation, with another description, properties, vector, place and
sources. The entity keeps what A wrote, and B's description lands under B's mark only. The test
data carries the prefix ``fre674ew`` and is removed at the end.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from personal_agent.memory.models import Entity
from personal_agent.memory.provenance import SourceRecord
from personal_agent.memory.service import MemoryService

pytestmark = pytest.mark.integration

P = "fre674ew"
USER_A = uuid.uuid4()
USER_B = uuid.uuid4()
_TS = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _source(tag: str) -> SourceRecord:
    return SourceRecord(
        source_id=f"{P}-src-{tag}",
        referent=f"https://{P}.example/{tag}",
        authority=f"{P}.example",
        retrieved_at=_TS,
        content_hash=f"hash-{tag}",
        retained_pointer=f"capture://{P}{tag}#tool_results/0",
        content=f"{P} {tag} content",
    )


async def _clean(svc: MemoryService) -> None:
    async with svc.driver.session() as s:
        await s.run(
            "MATCH (e:Entity)-[:HAS_MARK_DESCRIPTION]->(d) WHERE e.name STARTS WITH $p "
            "DETACH DELETE d",
            p=P,
        )
        await s.run("MATCH (n:Entity) WHERE n.name STARTS WITH $p DETACH DELETE n", p=P)
        await s.run("MATCH (n:Source) WHERE n.source_id STARTS WITH $p DETACH DELETE n", p=P)


@pytest_asyncio.fixture
async def svc() -> AsyncIterator[MemoryService]:
    service = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await service.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    await _clean(service)
    yield service
    await _clean(service)
    await service.disconnect()


@pytest.mark.asyncio
async def test_another_mark_writes_no_field_of_the_entity_only_its_own_description(
    svc: MemoryService,
) -> None:
    name = f"{P}_Place"
    a_mark, b_mark = f"private:{USER_A}", f"private:{USER_B}"
    await svc.create_entity(
        Entity(
            name=name,
            entity_type="Place",
            description="A description",
            properties={"k": "a"},
            embedding=[0.1, 0.2, 0.3],
            coordinates=(48.0, 2.0),
            geocoded=True,
        ),
        visibility=a_mark,
        source_records=[_source("a")],
    )
    await svc.create_entity(
        Entity(
            name=name,
            entity_type="Place",
            description="B description",
            properties={"k": "b"},
            embedding=[0.9, 0.8, 0.7],
            coordinates=(10.0, 20.0),
            geocoded=False,
        ),
        visibility=b_mark,
        source_records=[_source("b")],
    )
    async with svc.driver.session() as s:
        row = await (
            await s.run(
                "MATCH (e:Entity {name: $n}) "
                "OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source) "
                "RETURN e.visibility AS v, e.description AS d, e.properties AS p, "
                "e.embedding AS emb, e.location.latitude AS lat, e.geocoded AS geo, "
                "collect(src.referent) AS refs",
                n=name,
            )
        ).single()
        marks = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) "
                "RETURN d.visibility AS v, d.text AS t",
                n=name,
            )
        ).data()
    assert row is not None
    assert row["v"] == a_mark
    assert row["d"] == "A description"
    assert row["p"] == '{"k":"a"}'
    assert [round(x, 1) for x in row["emb"]] == [0.1, 0.2, 0.3]
    assert row["lat"] == 48.0
    assert row["geo"] is True
    assert row["refs"] == [f"https://{P}.example/a"]  # B's source is not attached to A's entity
    assert marks == [{"v": b_mark, "t": "B description"}]  # B's text sits under B's mark


@pytest.mark.asyncio
async def test_a_better_description_of_the_same_mark_replaces_the_stored_one(
    svc: MemoryService,
) -> None:
    name = f"{P}_Topic"
    await svc.create_entity(
        Entity(name=name, entity_type="Concept", description="first"),
        visibility=f"private:{USER_A}",
    )
    for text, confidence in (("low", 0.5), ("B one", 0.7), ("B better", 0.9)):
        await svc.create_entity(
            Entity(name=name, entity_type="Concept", description=text),
            visibility=f"private:{USER_B}",
            description_confidence=confidence,
        )
    async with svc.driver.session() as s:
        marks = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) "
                "RETURN d.visibility AS v, d.text AS t",
                n=name,
            )
        ).data()
    assert marks == [{"v": f"private:{USER_B}", "t": "B better"}]


@pytest.mark.asyncio
async def test_a_write_to_an_unmarked_entity_stores_the_description_for_the_writer_only(
    svc: MemoryService,
) -> None:
    """Review point 2: an entity with no mark never gets a description in the shared field."""
    name = f"{P}_Unmarked"
    async with svc.driver.session() as s:
        await s.run("CREATE (e:Entity {name: $n, entity_type: 'Concept'})", n=name)
    for user, text in ((USER_A, "A text"), (USER_B, "B text")):
        await svc.create_entity(
            Entity(
                name=name,
                entity_type="Concept",
                description=text,
                properties={"k": text},
                embedding=[0.1, 0.2, 0.3],
            ),
            visibility=f"private:{user}",
            source_records=[_source("u" + text[0])],
        )
    async with svc.driver.session() as s:
        row = await (
            await s.run(
                "MATCH (e:Entity {name: $n}) OPTIONAL MATCH (e)-[:SOURCED_FROM]->(src:Source) "
                "RETURN e.visibility AS v, e.description AS d, e.properties AS p, "
                "e.embedding AS emb, count(src) AS sources",
                n=name,
            )
        ).single()
        marks = await (
            await s.run(
                "MATCH (:Entity {name: $n})-[:HAS_MARK_DESCRIPTION]->(d) "
                "RETURN d.visibility AS v, d.text AS t",
                n=name,
            )
        ).data()
    assert row is not None
    # The entity stays unmarked and holds no description, properties, vector or source.
    assert (row["v"], row["d"], row["p"], row["emb"], row["sources"]) == (None, None, None, None, 0)
    assert {m["v"]: m["t"] for m in marks} == {
        f"private:{USER_A}": "A text",
        f"private:{USER_B}": "B text",
    }
