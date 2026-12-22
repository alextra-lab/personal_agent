"""FRE-1884: consolidation writes the place that the capture stored, and no other.

Consolidation runs later and outside the turn. The user may be somewhere else by then. The
consolidator must pass ``capture.turn_place`` to the write and must never read a position.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.captains_log.capture import TaskCapture
from personal_agent.geo.turn_place import TurnPlaceRecord
from personal_agent.second_brain.consolidator import SecondBrainConsolidator
from personal_agent.second_brain.entity_extraction import default_extraction_summary

_MOD = "personal_agent.second_brain.consolidator"
_PLACE = TurnPlaceRecord(
    place_status="known",
    town="Springfield",
    country="Exampleland",
    latitude=40.7128,
    longitude=-74.006,
    timezone="America/New_York",
    local_time="2026-12-20T10:30:00-05:00",
)


def _capture(place: TurnPlaceRecord | None) -> TaskCapture:
    return TaskCapture(
        trace_id=str(uuid.uuid4()),
        timestamp=datetime(2026, 12, 20, 15, 30, tzinfo=UTC),
        user_message="What is the meaning of life?",
        assistant_response="42, of course.",
        session_id=str(uuid.uuid4()),
        outcome="completed",
        user_id=uuid.uuid4(),
        turn_place=place,
    )


def _memory() -> MagicMock:
    svc = MagicMock()
    svc.create_conversation = AsyncMock(return_value=True)
    svc.create_entity = AsyncMock(side_effect=lambda entity, **kw: entity.name)
    svc.create_relationship = AsyncMock(return_value="rel-elem-1")
    svc.fetch_turn_discusses_relationship_element_ids = AsyncMock(return_value=[])
    svc.get_person_location = AsyncMock()
    return svc


def _success() -> dict[str, Any]:
    return {
        "entities": [{"name": "Life", "type": "Concept", "description": "abstract"}],
        "relationships": [],
        "entity_names": ["Life"],
        "summary": "Discussion about life",
    }


async def _process(
    capture: TaskCapture, memory: MagicMock, *, extraction: dict[str, Any], prior: int
):
    consolidator = SecondBrainConsolidator(memory_service=memory)
    with (
        patch(f"{_MOD}.extract_entities_and_relationships", AsyncMock(return_value=extraction)),
        patch(f"{_MOD}.previous_attempt_count", AsyncMock(return_value=prior)),
        patch(f"{_MOD}.record_consolidation_attempt", AsyncMock(return_value=None)),
    ):
        return await consolidator._process_capture(capture)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [_PLACE, TurnPlaceRecord(place_status="unknown"), None])
async def test_the_normal_path_passes_the_stored_place_unchanged(
    place: TurnPlaceRecord | None,
) -> None:
    memory = _memory()

    await _process(_capture(place), memory, extraction=_success(), prior=0)

    assert memory.create_conversation.await_args.kwargs["place"] == place
    memory.get_person_location.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [_PLACE, TurnPlaceRecord(place_status="unknown"), None])
async def test_the_capped_stub_path_passes_the_stored_place_unchanged(
    place: TurnPlaceRecord | None,
) -> None:
    memory = _memory()
    capture = _capture(place)
    fallback = {
        "entities": [],
        "relationships": [],
        "entity_names": [],
        "summary": default_extraction_summary(capture.user_message),
    }

    await _process(capture, memory, extraction=fallback, prior=4)

    assert memory.create_conversation.await_args.kwargs["place"] == place
    memory.get_person_location.assert_not_awaited()
