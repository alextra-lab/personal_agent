"""FRE-1884 part B: recall answers "where and when", against the real test graph (port 7688).

Skips when the test Neo4j is not up (make test-infra-up). The places are generic and well known.
The three questions of the ticket run through the real tool executor:

- where and when for a memory (criterion 3),
- "Where was I when we discussed X?" (criterion 4),
- "What did we discuss in <town>?" (criterion 4).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from personal_agent.geo.geocoding import Candidate, PlaceNotFoundError, Resolution
from personal_agent.geo.turn_place import TurnPlace
from personal_agent.memory.models import MemoryQuery, TurnNode
from personal_agent.memory.service import MemoryService
from personal_agent.tools.personal_history import recall_personal_history_executor

# FRE-1979: these tests need the test stack (Postgres :5433, Neo4j :7688, Elasticsearch :9201).
# An integration run starts it. A unit run does not, so they are not unit tests.
pytestmark = pytest.mark.integration

_MARKER = "fre1884b"
_NYC = (40.7128, -74.006)
_TOKYO = (35.6762, 139.6503)
# A point 8 km from the Tokyo node, for the geocoded-name case.
_NEAR_TOKYO = (35.7400, 139.6503)
_USER = uuid.uuid4()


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
        await db.run("MATCH (n) WHERE n.fre1884b_marker = $m DETACH DELETE n", m=_MARKER)
        for latitude, longitude in (_NYC, _TOKYO):
            await db.run(
                "MATCH (l:Location {latitude: $lat, longitude: $lon}) DETACH DELETE l",
                lat=latitude,
                lon=longitude,
            )


def _place(point: tuple[float, float], *, town: str, zone: str) -> TurnPlace:
    return TurnPlace(
        timezone=zone,
        timezone_source="request",
        town=town,
        country="Exampleland",
        latitude=point[0],
        longitude=point[1],
        location_latitude=point[0],
        location_longitude=point[1],
    )


async def _store(
    graph: MemoryService,
    message: str,
    place: TurnPlace,
    *,
    entity: str,
    days_ago: int,
) -> str:
    when = datetime.now(UTC) - timedelta(days=days_ago)
    turn = TurnNode(
        turn_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        timestamp=when,
        summary=message,
        user_message=message,
        key_entities=[entity],
    )
    assert await graph.create_conversation(
        turn, user_id=_USER, visibility="group", place=place.record(when)
    )
    async with graph.driver.session() as db:
        await db.run(
            "MATCH (t:Turn {turn_id: $id}) SET t.fre1884b_marker = $m", id=turn.turn_id, m=_MARKER
        )
        await db.run("MATCH (e:Entity {name: $n}) SET e.fre1884b_marker = $m", n=entity, m=_MARKER)
    return turn.turn_id


@pytest_asyncio.fixture
async def two_places(graph: MemoryService, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """One topic discussed in two towns, and another topic discussed in one."""
    ids = {
        "nyc": await _store(
            graph,
            f"{_MARKER} the sourdough starter",
            _place(_NYC, town="Springfield", zone="America/New_York"),
            entity=f"{_MARKER}-sourdough",
            days_ago=3,
        ),
        "tokyo": await _store(
            graph,
            f"{_MARKER} the kayak trip",
            _place(_TOKYO, town="Shibuya", zone="Asia/Tokyo"),
            entity=f"{_MARKER}-kayak",
            days_ago=2,
        ),
    }
    monkeypatch.setattr("personal_agent.tools.personal_history._get_memory_service", lambda: graph)
    return ids


def _ctx() -> Any:
    return SimpleNamespace(trace_id="t", user_id=_USER, authenticated=True, session_id="s")


@pytest.mark.asyncio
async def test_recall_returns_where_and_when_for_one_entity(
    graph: MemoryService, two_places: dict[str, str]
) -> None:
    """Criterion 3: an entity reaches its place through the turn that discussed it."""
    result = await graph.query_memory(
        MemoryQuery(entity_names=[f"{_MARKER}-sourdough"], user_id=_USER, authenticated=True),
        query_text=f"{_MARKER} sourdough",
    )

    (turn,) = [c for c in result.conversations if c.turn_id == two_places["nyc"]]
    assert turn.place is not None
    assert (turn.place.town, turn.place.country) == ("Springfield", "Exampleland")
    assert turn.place.timezone == "America/New_York"
    assert turn.place.local_time is not None
    assert turn.place.local_time.endswith(("-05:00", "-04:00"))
    assert "40.71" not in str(turn.model_dump())


@pytest.mark.asyncio
async def test_where_was_i_when_we_discussed_x(
    graph: MemoryService, two_places: dict[str, str]
) -> None:
    out = await recall_personal_history_executor(days_ago=30, topic=f"{_MARKER}-kayak", ctx=_ctx())

    first = out["turns"][0]
    assert first["turn_id"] == two_places["tokyo"]
    assert first["topic_matched"] is True
    assert first["place"]["town"] == "Shibuya"
    assert first["place"]["local_time"].endswith("+09:00")
    assert "latitude" not in str(first["place"])


@pytest.mark.asyncio
async def test_each_topic_gives_its_own_town(
    graph: MemoryService, two_places: dict[str, str]
) -> None:
    """Live check shape (criterion 8): two places, each topic answers its own town."""
    out_a = await recall_personal_history_executor(
        days_ago=30, topic=f"{_MARKER}-sourdough", ctx=_ctx()
    )
    out_b = await recall_personal_history_executor(
        days_ago=30, topic=f"{_MARKER}-kayak", ctx=_ctx()
    )

    assert out_a["turns"][0]["place"]["town"] == "Springfield"
    assert out_b["turns"][0]["place"]["town"] == "Shibuya"


@pytest.mark.asyncio
async def test_what_did_we_discuss_in_a_town_matches_the_stored_town_without_a_lookup(
    graph: MemoryService, two_places: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = AsyncMock(side_effect=AssertionError("a stored town matched: no lookup"))
    monkeypatch.setattr("personal_agent.tools.personal_history.lookup_place", lookup)

    out = await recall_personal_history_executor(days_ago=30, place="springfield", ctx=_ctx())

    assert [t["turn_id"] for t in out["turns"]] == [two_places["nyc"]]
    assert out["place_filter"] == {"requested": "springfield", "matched_by": "stored_town"}
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_name_that_matches_no_stored_town_goes_through_the_shared_lookup(
    graph: MemoryService, two_places: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user says a larger or other name. The lookup places it, and nearby turns count."""
    found = Resolution(
        place=Candidate(
            name="Greater Tokyo",
            admin1=None,
            regions=(),
            country="Exampleland",
            country_code="XX",
            latitude=_NEAR_TOKYO[0],
            longitude=_NEAR_TOKYO[1],
            population=9_000_000,
            feature_code="PPLC",
        ),
        matched_by="name",
        latitude=_NEAR_TOKYO[0],
        longitude=_NEAR_TOKYO[1],
    )
    lookup = AsyncMock(return_value=found)
    monkeypatch.setattr("personal_agent.tools.personal_history.lookup_place", lookup)

    out = await recall_personal_history_executor(days_ago=30, place="Greater Tokyo", ctx=_ctx())

    lookup.assert_awaited_once()
    assert [t["turn_id"] for t in out["turns"]] == [two_places["tokyo"]]
    assert out["place_filter"]["matched_by"] == "geocoded"


@pytest.mark.asyncio
async def test_a_name_that_nothing_matches_returns_no_turns(
    graph: MemoryService, two_places: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "personal_agent.tools.personal_history.lookup_place",
        AsyncMock(side_effect=PlaceNotFoundError("Atlantis")),
    )

    out = await recall_personal_history_executor(days_ago=30, place="Atlantis", ctx=_ctx())

    assert out["turns"] == []
    assert out["total"] == 0
    assert out["place_filter"] == {"requested": "Atlantis", "matched_by": "none"}


@pytest.mark.asyncio
async def test_a_turn_without_a_stored_place_has_no_place_key(
    graph: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    when = datetime.now(UTC)
    turn = TurnNode(
        turn_id=str(uuid.uuid4()),
        timestamp=when,
        user_message=f"{_MARKER} no place here",
        key_entities=[],
    )
    await graph.create_conversation(turn, user_id=_USER, visibility="group", place=None)
    async with graph.driver.session() as db:
        await db.run(
            "MATCH (t:Turn {turn_id: $id}) SET t.fre1884b_marker = $m", id=turn.turn_id, m=_MARKER
        )
    monkeypatch.setattr("personal_agent.tools.personal_history._get_memory_service", lambda: graph)
    out = await recall_personal_history_executor(days_ago=1, topic=_MARKER, ctx=_ctx())

    (row,) = [t for t in out["turns"] if t["turn_id"] == turn.turn_id]
    assert "place" not in row


@pytest.mark.asyncio
async def test_the_legacy_path_changes_no_set_and_carries_the_place(
    graph: MemoryService, two_places: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With multipath off, a place on the turn adds the town to the result and drops nothing."""
    from personal_agent.config.settings import get_settings
    from personal_agent.geo.turn_place import current_turn_place

    settings = get_settings()
    monkeypatch.setattr(settings, "multipath_recall_enabled", False, raising=False)
    monkeypatch.setattr(settings, "reranker_enabled", False, raising=False)
    names = [f"{_MARKER}-sourdough", f"{_MARKER}-kayak"]
    query = MemoryQuery(entity_names=names, user_id=_USER, authenticated=True, limit=10)

    plain = await graph.query_memory(query, query_text=f"{_MARKER} sourdough kayak")
    token = current_turn_place.set(_place(_TOKYO, town="Shibuya", zone="Asia/Tokyo"))
    try:
        placed = await graph.query_memory(query, query_text=f"{_MARKER} sourdough kayak")
    finally:
        current_turn_place.reset(token)

    assert {c.turn_id for c in placed.conversations} == {c.turn_id for c in plain.conversations}
    assert {two_places["nyc"], two_places["tokyo"]} <= {c.turn_id for c in placed.conversations}
    assert all(
        c.place is not None for c in placed.conversations if c.turn_id in two_places.values()
    )
    assert all(0.0 <= s <= 1.0 for s in placed.relevance_scores.values())
