"""FRE-1884: the recall adapter hands the stored town and local time to the context assembler."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.memory.models import MemoryQueryResult, RecalledPlace, TurnNode
from personal_agent.memory.protocol import MemoryRecallQuery
from personal_agent.memory.protocol_adapter import MemoryServiceAdapter


def _turn(turn_id: str, place: RecalledPlace | None) -> TurnNode:
    return TurnNode(
        turn_id=turn_id,
        timestamp=datetime(2026, 12, 20, tzinfo=UTC),
        user_message="m",
        place=place,
    )


@pytest.mark.asyncio
async def test_an_episode_carries_its_stored_place_and_no_coordinates() -> None:
    service = MagicMock()
    service.query_memory = AsyncMock(
        return_value=MemoryQueryResult(
            conversations=[
                _turn(
                    "with",
                    RecalledPlace(
                        town="Springfield",
                        country="Exampleland",
                        local_time="2026-12-20T10:30:00-05:00",
                        latitude=40.7128,
                        longitude=-74.006,
                    ),
                ),
                _turn("without", None),
            ]
        )
    )

    out = await MemoryServiceAdapter(service=service).recall(
        MemoryRecallQuery(entity_names=["X"], query_text="q"), trace_id="t"
    )

    with_place, without = out.episodes
    assert with_place["place"] == {
        "town": "Springfield",
        "country": "Exampleland",
        "local_time": "2026-12-20T10:30:00-05:00",
    }
    assert "place" not in without
    assert "40.71" not in str(out.episodes)
