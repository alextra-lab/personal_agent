"""FRE-1884: the place of the turn reorders the multipath recall, and nothing else.

The multipath core is replaced by a fixed fused set. The rest of ``_multipath_query_memory``
is real. The checks: with no place the order, the scores and the gate values equal what the
code produced before FRE-1884; with a place only turns of close relevance trade places; the
set never changes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.memory.fusion import FusedResult, MultiPathRecallResult
from personal_agent.memory.models import MemoryQuery, RecalledPlace, TurnNode
from personal_agent.memory.service import MemoryService

# New York City and Tokyo: generic, well-known places.
_NYC = (40.7128, -74.006)
_TOKYO = (35.6762, 139.6503)
_MODEL = "reranker-test"


def _turn(turn_id: str) -> TurnNode:
    return TurnNode(
        turn_id=turn_id,
        timestamp=datetime(2026, 12, 20, tzinfo=UTC),
        user_message=f"message {turn_id}",
    )


def _service(
    scores: dict[str, float | None], places: dict[str, tuple[float, float]]
) -> MemoryService:
    """A service whose fused set is fixed (best first) and whose turns have the given places."""
    service = MemoryService()  # fre-375-allow: unit test with a fake core, no real connection
    service.driver = MagicMock()
    service.connected = True
    items = [
        FusedResult(
            item_id=turn_id,
            score=1.0 / (rank + 1),
            arm_count=1,
            kind="turn",
            rerank_score=score,
            rerank_model=_MODEL if score is not None else None,
        )
        for rank, (turn_id, score) in enumerate(scores.items())
    ]
    service._multipath_fused_recall = AsyncMock(  # type: ignore[method-assign]
        return_value=MultiPathRecallResult(
            items=items,
            arms_executed=["dense"],
            arms_failed=[],
            per_arm_counts={"dense": len(items)},
            fused_set_size=len(items),
            path="entity",
        )
    )
    service._resolve_fused_turns = AsyncMock(  # type: ignore[method-assign]
        return_value=({t: _turn(t) for t in scores}, {}, False)
    )
    service.get_turn_places = AsyncMock(  # type: ignore[method-assign]
        return_value={
            t: RecalledPlace(town="Somewhere", latitude=lat, longitude=lon)
            for t, (lat, lon) in places.items()
        }
    )
    return service


async def _recall(service: MemoryService, here: TurnPlace | None) -> Any:
    token = current_turn_place.set(here)
    try:
        return await service._multipath_query_memory(
            MemoryQuery(entity_names=["X"], limit=10),
            "query",
            access_context=MagicMock(),
            trace_id="t",
            session_id="s",
            user_id=None,
            authenticated=False,
        )
    finally:
        current_turn_place.reset(token)


_HERE_NYC = TurnPlace(latitude=_NYC[0], longitude=_NYC[1])
_FIVE = {"a": 0.90, "b": 0.88, "c": 0.60, "d": 0.30, "e": 0.10}


@pytest.mark.asyncio
async def test_a_turn_without_a_place_gives_exactly_the_order_and_scores_of_today() -> None:
    service = _service(_FIVE, {"e": _NYC, "d": _NYC})  # the memories have places; the turn none

    without = await _recall(service, None)
    unknown = await _recall(service, TurnPlace())

    for result in (without, unknown):
        assert [c.turn_id for c in result.conversations] == ["a", "b", "c", "d", "e"]
        assert result.relevance_scores == {"a": 1.0, "b": 0.8, "c": 0.6, "d": 0.4, "e": 0.2}
    assert {k: v.score for k, v in without.relevance_values.items()} == {
        f"turn:{k}": v for k, v in _FIVE.items()
    }


@pytest.mark.asyncio
async def test_no_stored_place_on_any_memory_gives_the_order_of_today() -> None:
    result = await _recall(_service(_FIVE, {}), _HERE_NYC)

    assert [c.turn_id for c in result.conversations] == ["a", "b", "c", "d", "e"]


@pytest.mark.asyncio
async def test_a_strong_far_memory_stays_above_a_weak_near_one() -> None:
    service = _service(
        {"far_strong": 0.95, "near_weak": 0.20}, {"near_weak": _NYC, "far_strong": _TOKYO}
    )

    result = await _recall(service, _HERE_NYC)

    assert [c.turn_id for c in result.conversations] == ["far_strong", "near_weak"]


@pytest.mark.asyncio
async def test_a_near_memory_passes_a_far_one_of_close_relevance_and_no_other() -> None:
    service = _service(_FIVE, {"b": _NYC, "a": _TOKYO, "d": _NYC})

    result = await _recall(service, _HERE_NYC)

    # b (0.88, near) passes a (0.90, far). d (0.30, near) cannot pass c (0.60).
    assert [c.turn_id for c in result.conversations] == ["b", "a", "c", "d", "e"]


@pytest.mark.asyncio
async def test_the_set_and_every_gate_value_are_unchanged_by_the_place() -> None:
    places = {"b": _NYC, "a": _TOKYO, "d": _NYC}
    plain = await _recall(_service(_FIVE, places), None)
    placed = await _recall(_service(_FIVE, places), _HERE_NYC)

    assert sorted(c.turn_id for c in placed.conversations) == sorted(
        c.turn_id for c in plain.conversations
    )
    assert placed.relevance_values == plain.relevance_values
    assert placed.relevance_scores == plain.relevance_scores
    assert placed.relevance_scored is plain.relevance_scored is True


@pytest.mark.asyncio
async def test_without_a_reranker_the_fused_rank_is_the_relevance() -> None:
    """No rerank score: the rank score is used, and only adjacent turns can trade places."""
    service = _service({"a": None, "b": None, "c": None, "d": None}, {"b": _NYC, "d": _NYC})

    result = await _recall(service, _HERE_NYC)

    # rank scores 1.0, 0.75, 0.5, 0.25: margin 0.05 * 0.75 = 0.0375. Nobody passes.
    assert [c.turn_id for c in result.conversations] == ["a", "b", "c", "d"]


@pytest.mark.asyncio
async def test_the_stored_town_reaches_the_recalled_turn() -> None:
    result = await _recall(_service({"a": 0.9}, {"a": _NYC}), None)

    assert result.conversations[0].place is not None
    assert result.conversations[0].place.town == "Somewhere"
    assert "40.71" not in str(result.conversations[0].model_dump())
    assert "40.71" not in repr(result.conversations[0])


@pytest.mark.asyncio
async def test_a_failed_place_read_costs_the_recall_nothing_and_logs_no_coordinate() -> None:
    import structlog.testing

    service = MemoryService()  # fre-375-allow: unit test with a failing fake driver
    service.connected = True
    driver = MagicMock()
    driver.session.side_effect = RuntimeError("boom 40.7128 -74.006")
    service.driver = driver

    with structlog.testing.capture_logs() as logs:
        places = await service.get_turn_places(["a", "b"])

    assert places == {}
    (event,) = [e for e in logs if e["event"] == "turn_places_read_failed"]
    assert event["error_type"] == "RuntimeError"
    assert "40.71" not in str(logs)
