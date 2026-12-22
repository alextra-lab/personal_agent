"""FRE-1884: a stored Turn records where it took place (ADR-0035 P2, edge OCCURRED_AT).

These run against a fake Neo4j driver and check the Cypher and the parameters of
:meth:`MemoryService.create_conversation`. The proof against a real graph is in
``test_turn_occurred_at_integration.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from personal_agent.geo.turn_place import TurnPlaceRecord
from personal_agent.memory.models import TurnNode
from personal_agent.memory.service import MemoryService

# Generic, well-known places. Never a place of the owner.
_NYC = TurnPlaceRecord(
    place_status="known",
    town="Springfield",
    country="Exampleland",
    latitude=40.7128,
    longitude=-74.006,
    timezone="America/New_York",
    local_time="2026-12-20T10:30:00-05:00",
)
_UNKNOWN = TurnPlaceRecord(
    place_status="unknown", timezone="Asia/Tokyo", local_time="2026-12-21T00:30:00+09:00"
)


class _Result:
    async def single(self) -> object:
        return {"ok": 1}


class _Session:
    def __init__(self, recorder: list[tuple[str, dict[str, Any]]]) -> None:
        self._recorder = recorder

    async def run(self, query: str, **params: Any) -> _Result:
        self._recorder.append((query, params))
        return _Result()

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def _service() -> tuple[MemoryService, list[tuple[str, dict[str, Any]]]]:
    service = MemoryService()  # fre-375-allow: unit test with a fake driver, no real connection
    recorder: list[tuple[str, dict[str, Any]]] = []
    driver = MagicMock()
    driver.session = lambda: _Session(recorder)
    service.driver = driver
    service.connected = True
    return service, recorder


def _turn() -> TurnNode:
    return TurnNode(
        turn_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        timestamp=datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc),
        user_message="hello",
        key_entities=[],
    )


def _with(recorder: list[tuple[str, dict[str, Any]]], needle: str) -> list[tuple[str, dict]]:
    return [entry for entry in recorder if needle in entry[0]]


@pytest.mark.asyncio
async def test_a_known_place_writes_the_edge_and_the_local_time() -> None:
    service, recorder = _service()
    turn = _turn()

    assert await service.create_conversation(turn, user_id=uuid.uuid4(), place=_NYC) is True

    ((query, params),) = _with(recorder, "OCCURRED_AT")
    assert "MERGE (t)-[r:OCCURRED_AT]->(l)" in query
    assert params["turn_id"] == turn.turn_id
    assert (params["latitude"], params["longitude"]) == (40.7128, -74.006)
    assert (params["town"], params["country"]) == ("Springfield", "Exampleland")
    ((props_query, props),) = _with(recorder, "place_status")
    assert props["place_status"] == "known"
    assert props["timezone"] == "America/New_York"
    assert props["local_time"] == "2026-12-20T10:30:00-05:00"
    assert "t.local_time" in props_query


@pytest.mark.asyncio
async def test_an_unknown_place_writes_status_unknown_and_no_edge() -> None:
    service, recorder = _service()

    await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=_UNKNOWN)

    assert _with(recorder, "OCCURRED_AT") == []
    assert _with(recorder, "MERGE (l:Location") == []
    ((_, props),) = _with(recorder, "place_status")
    assert props["place_status"] == "unknown"


@pytest.mark.asyncio
async def test_a_capture_that_predates_the_field_writes_no_place_property_at_all() -> None:
    """Criterion 6: no backfill by guess. 'No record' is not 'unknown'."""
    service, recorder = _service()

    await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=None)

    assert _with(recorder, "place_status") == []
    assert _with(recorder, "OCCURRED_AT") == []
    assert _with(recorder, "Location") == []


@pytest.mark.asyncio
async def test_a_known_place_without_coordinates_writes_no_edge() -> None:
    """A record read back from Elasticsearch has the town and no coordinates."""
    service, recorder = _service()
    no_coordinates = _NYC.model_copy(update={"latitude": None, "longitude": None})

    await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=no_coordinates)

    assert _with(recorder, "OCCURRED_AT") == []


@pytest.mark.asyncio
async def test_the_write_never_reads_the_stored_position() -> None:
    service, recorder = _service()

    await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=_UNKNOWN)

    assert _with(recorder, "CURRENTLY_AT") == []
    assert _with(recorder, "VISITED") == []


@pytest.mark.asyncio
async def test_the_log_holds_the_town_and_never_the_coordinates() -> None:
    service, _ = _service()

    with capture_logs() as logs:
        await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=_NYC)

    text = str(logs)
    assert "Springfield" in text
    assert "40.7128" not in text
    assert "74.006" not in text


@pytest.mark.asyncio
async def test_the_edge_merge_reuses_the_node_and_keeps_its_town() -> None:
    service, recorder = _service()

    await service.create_conversation(_turn(), user_id=uuid.uuid4(), place=_NYC)

    ((query, _),) = _with(recorder, "OCCURRED_AT")
    assert "MERGE (l:Location {latitude: $latitude, longitude: $longitude})" in query
    assert "coalesce(l.city, $town)" in query


class _FailingSession(_Session):
    """A session whose place write fails. Every other statement works."""

    async def run(self, query: str, **params: Any) -> _Result:
        if "place_status" in query or "OCCURRED_AT" in query:
            raise RuntimeError("place write failed")
        return await super().run(query, **params)


@pytest.mark.asyncio
async def test_a_failed_place_write_never_costs_the_turn_its_user_edge_or_entities() -> None:
    """The place must never cost a memory (master review of part A)."""
    service, recorder = _service()
    service.driver.session = lambda: _FailingSession(recorder)
    turn = _turn().model_copy(update={"key_entities": ["Topic"]})

    with capture_logs() as logs:
        ok = await service.create_conversation(turn, user_id=uuid.uuid4(), place=_NYC)

    assert ok is True
    assert _with(recorder, "MERGE (t:Turn")
    assert _with(recorder, "PARTICIPATED_IN")
    assert _with(recorder, "DISCUSSES")
    failed = [entry for entry in logs if entry["event"] == "turn_place_write_failed"]
    assert len(failed) == 1
    assert failed[0]["error_type"] == "RuntimeError"
    assert "40.7128" not in str(logs)
    assert "74.006" not in str(logs)
