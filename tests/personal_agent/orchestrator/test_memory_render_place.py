"""FRE-1884: a recalled turn shows where and when it took place, short, and only when stored."""

from __future__ import annotations

from typing import Any

from personal_agent.orchestrator.executor import _episode_line, _place_clause


def _episode(**extra: Any) -> dict[str, Any]:
    return {
        "type": "episode",
        "conversation_id": "t1",
        "timestamp": "2026-12-20T15:30:00+00:00",
        "summary": "The sourdough starter needs feeding twice a day.",
        "key_entities": ["Sourdough"],
        **extra,
    }


def test_an_episode_without_a_place_renders_exactly_as_before() -> None:
    assert _episode_line(_episode(), 1) == (
        "1. (2026-12-20 15:30 UTC) The sourdough starter needs feeding twice a day."
    )


def test_a_stored_town_and_local_time_follow_the_utc_time() -> None:
    place = {
        "town": "Springfield",
        "country": "Exampleland",
        "local_time": "2026-12-20T10:30:00-05:00",
    }

    assert _episode_line(_episode(place=place), 1) == (
        "1. (2026-12-20 15:30 UTC, in Springfield, Exampleland, 10:30 local) "
        "The sourdough starter needs feeding twice a day."
    )


def test_a_part_that_is_not_stored_is_left_out() -> None:
    assert _place_clause({"town": "Springfield"}) == "in Springfield"
    assert _place_clause({"local_time": "2026-12-20T10:30:00+09:00"}) == "10:30 local"
    assert _place_clause({"country": "Exampleland"}) == "in Exampleland"


def test_nothing_stored_renders_nothing() -> None:
    for place in (None, {}, "Springfield", {"town": None, "local_time": ""}, {"local_time": "bad"}):
        assert _place_clause(place) is None
    assert "in " not in _episode_line(_episode(place={}), 1)


def test_the_clause_never_holds_a_coordinate() -> None:
    clause = _place_clause(
        {"town": "Springfield", "latitude": 40.7128, "longitude": -74.006, "local_time": None}
    )

    assert clause == "in Springfield"
