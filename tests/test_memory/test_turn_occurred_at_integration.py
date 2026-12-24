"""FRE-1884: the OCCURRED_AT edge, proved against the real test graph (port 7688).

The graph is read back with Cypher. Skips when the test Neo4j is not up (make test-infra-up).
The places are generic and well known. Each test removes the nodes it wrote.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
import pytest_asyncio

from personal_agent.geo.turn_place import TurnPlace
from personal_agent.memory.models import TurnNode
from personal_agent.memory.service import MemoryService

# FRE-1979: these tests need the test stack (Postgres :5433, Neo4j :7688, Elasticsearch :9201).
# An integration run starts it. A unit run does not, so they are not unit tests.
pytestmark = pytest.mark.integration

_MARKER = "fre1884"
# New York City and Tokyo. The test graph is separate from production.
_NYC = (40.7128, -74.006)
_TOKYO = (35.6762, 139.6503)
_WHEN = datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def graph() -> Any:
    service = MemoryService()  # fre-375-allow: integration test, skips when Neo4j unavailable
    if not await service.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    await _clean(service)
    yield service
    await _clean(service)
    await service.disconnect()


async def _clean(service: MemoryService) -> None:
    async with service.driver.session() as db:
        await db.run("MATCH (n) WHERE n.fre1884_marker = $m DETACH DELETE n", m=_MARKER)
        for latitude, longitude in (_NYC, _TOKYO):
            await db.run(
                "MATCH (l:Location {latitude: $lat, longitude: $lon}) DETACH DELETE l",
                lat=latitude,
                lon=longitude,
            )


def _place(
    point: tuple[float, float],
    *,
    town: str,
    country: str,
    zone: str,
    jitter: float = 0.0,
):
    """The place of a turn, as ingress builds it. ``jitter`` moves the fix, not the node."""
    return TurnPlace(
        timezone=zone,
        timezone_source="request",
        town=town,
        country=country,
        latitude=point[0] + jitter,
        longitude=point[1],
        location_latitude=point[0],
        location_longitude=point[1],
    )


async def _store(
    graph: MemoryService, place: TurnPlace | None, *, entity: str | None = None
) -> str:
    turn = TurnNode(
        turn_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        timestamp=_WHEN,
        user_message=f"{_MARKER} tell me about {entity or 'nothing'}",
        key_entities=[entity] if entity else [],
    )
    record = place.record(_WHEN) if place is not None else None
    assert await graph.create_conversation(turn, user_id=uuid.uuid4(), place=record) is True
    async with graph.driver.session() as db:
        await db.run(
            "MATCH (t:Turn {turn_id: $id}) SET t.fre1884_marker = $m", id=turn.turn_id, m=_MARKER
        )
        if entity:
            await db.run(
                "MATCH (e:Entity {name: $n}) SET e.fre1884_marker = $m", n=entity, m=_MARKER
            )
    return turn.turn_id


async def _rows(graph: MemoryService, query: str, **params: Any) -> list[dict[str, Any]]:
    async with graph.driver.session() as db:
        return await (await db.run(query, **params)).data()


@pytest.mark.asyncio
async def test_a_known_turn_links_to_its_town_and_keeps_the_local_time(
    graph: MemoryService,
) -> None:
    turn_id = await _store(
        graph,
        _place(_NYC, town="Springfield", country="Exampleland", zone="America/New_York"),
    )

    (row,) = await _rows(
        graph,
        """
        MATCH (t:Turn {turn_id: $id})-[:OCCURRED_AT]->(l:Location)
        RETURN t.place_status AS status, t.timezone AS tz, t.local_time AS local_time,
               l.city AS city, l.country AS country, l.point AS point
        """,
        id=turn_id,
    )
    assert row["status"] == "known"
    assert row["tz"] == "America/New_York"
    assert row["local_time"] == "2026-12-20T10:30:00-05:00"
    assert (row["city"], row["country"]) == ("Springfield", "Exampleland")
    assert (row["point"].latitude, row["point"].longitude) == _NYC


@pytest.mark.asyncio
async def test_two_turns_with_a_jittered_fix_share_one_location_node(
    graph: MemoryService,
) -> None:
    """GPS jitter must not make a new :Location node for every turn."""
    first = _place(_NYC, town="Springfield", country="Exampleland", zone="America/New_York")
    second = _place(
        _NYC, town="Springfield", country="Exampleland", zone="America/New_York", jitter=0.0018
    )  # about 200 m from the first fix
    await _store(graph, first)
    await _store(graph, second)

    (row,) = await _rows(
        graph,
        """
        MATCH (l:Location {latitude: $lat, longitude: $lon})
        OPTIONAL MATCH (:Turn {fre1884_marker: $m})-[r:OCCURRED_AT]->(l)
        RETURN count(DISTINCT l) AS nodes, count(r) AS edges
        """,
        lat=_NYC[0],
        lon=_NYC[1],
        m=_MARKER,
    )
    assert (row["nodes"], row["edges"]) == (1, 2)
    (count,) = await _rows(
        graph,
        "MATCH (l:Location) WHERE abs(l.latitude - $lat) < 0.01 "
        "AND abs(l.longitude - $lon) < 0.01 RETURN count(l) AS n",
        lat=_NYC[0],
        lon=_NYC[1],
    )
    assert count["n"] == 1


@pytest.mark.asyncio
async def test_an_unknown_place_gives_status_unknown_and_no_edge(graph: MemoryService) -> None:
    turn_id = await _store(graph, TurnPlace(timezone="Asia/Tokyo", timezone_source="request"))

    (row,) = await _rows(
        graph,
        """
        MATCH (t:Turn {turn_id: $id})
        OPTIONAL MATCH (t)-[r:OCCURRED_AT]->()
        RETURN t.place_status AS status, count(r) AS edges
        """,
        id=turn_id,
    )
    assert (row["status"], row["edges"]) == ("unknown", 0)


@pytest.mark.asyncio
async def test_an_older_position_is_never_taken_for_an_unknown_turn(
    graph: MemoryService,
) -> None:
    """A stored position exists. A later turn without a position still gets no place."""
    await _store(graph, _place(_TOKYO, town="Shibuya", country="Exampleland", zone="Asia/Tokyo"))
    unknown = await _store(graph, TurnPlace())

    (row,) = await _rows(
        graph,
        "MATCH (t:Turn {turn_id: $id}) OPTIONAL MATCH (t)-[r:OCCURRED_AT]->() "
        "RETURN t.place_status AS status, t.timezone AS tz, count(r) AS edges",
        id=unknown,
    )
    assert (row["status"], row["tz"], row["edges"]) == ("unknown", None, 0)


@pytest.mark.asyncio
async def test_a_turn_without_a_place_record_gets_no_place_property(
    graph: MemoryService,
) -> None:
    """Criterion 6: an old capture is not given a place by guess."""
    turn_id = await _store(graph, None)

    (row,) = await _rows(
        graph,
        "MATCH (t:Turn {turn_id: $id}) OPTIONAL MATCH (t)-[r:OCCURRED_AT]->() "
        "RETURN t.place_status AS status, t.local_time AS lt, count(r) AS edges",
        id=turn_id,
    )
    assert (row["status"], row["lt"], row["edges"]) == (None, None, 0)


@pytest.mark.asyncio
async def test_an_entity_reaches_where_and_when_through_its_turn(graph: MemoryService) -> None:
    """The provenance link that recall follows (DISCUSSES) also leads to the place."""
    entity = f"{_MARKER}-topic"
    await _store(
        graph,
        _place(_NYC, town="Springfield", country="Exampleland", zone="America/New_York"),
        entity=entity,
    )
    await _store(
        graph,
        _place(_TOKYO, town="Shibuya", country="Exampleland", zone="Asia/Tokyo"),
        entity=entity,
    )

    rows = await _rows(
        graph,
        """
        MATCH (e:Entity {name: $n})<-[:DISCUSSES]-(t:Turn)-[:OCCURRED_AT]->(l:Location)
        RETURN l.city AS city, t.local_time AS local_time ORDER BY city
        """,
        n=entity,
    )
    assert [r["city"] for r in rows] == ["Shibuya", "Springfield"]


@pytest.mark.asyncio
async def test_the_indexes_are_created_once_and_a_second_call_changes_nothing(
    graph: MemoryService,
) -> None:
    assert await graph.ensure_location_indexes() is True
    assert await graph.ensure_location_indexes() is True

    rows = await _rows(
        graph,
        "SHOW INDEXES YIELD name, type, labelsOrTypes, properties "
        "WHERE name IN ['location_point_index', 'location_lat_lon_index'] "
        "RETURN name, type, properties ORDER BY name",
    )
    assert [(r["name"], r["type"], r["properties"]) for r in rows] == [
        ("location_lat_lon_index", "RANGE", ["latitude", "longitude"]),
        ("location_point_index", "POINT", ["point"]),
    ]
