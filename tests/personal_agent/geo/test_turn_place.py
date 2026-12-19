"""FRE-1883: the validators and the value of one turn's place."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from personal_agent.geo.turn_place import (
    DEFAULT_TIMEZONE,
    TurnPlace,
    parse_client_position,
    valid_timezone,
)


@pytest.mark.parametrize("name", ["America/New_York", "Asia/Tokyo", "UTC", "Etc/GMT+5"])
def test_a_known_zone_is_accepted(name: str) -> None:
    assert valid_timezone(name) == name


@pytest.mark.parametrize(
    "name",
    [None, "", "   ", "Mars/Olympus", "../etc/passwd", "/etc/passwd", "America", "x" * 200, 42],
)
def test_a_bad_zone_gives_none_and_never_raises(name: object) -> None:
    assert valid_timezone(name) is None


def _position(**overrides: object) -> str:
    payload: dict[str, object] = {
        "latitude": 40.7128,
        "longitude": -74.006,
        "accuracy_m": 35.0,
        "captured_at": "2026-12-19T18:00:00Z",
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_a_valid_position_parses() -> None:
    position = parse_client_position(_position())

    assert position is not None
    assert position.latitude == 40.7128
    assert position.captured_at == datetime(2026, 12, 19, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "not json",
        "[]",
        '{"latitude": 1}',
        _position(latitude=91),
        _position(longitude=-181),
        _position(latitude="north"),
        '{"latitude": NaN, "longitude": 1}',
        "x" * 2000,
    ],
)
def test_a_bad_position_gives_none_and_never_raises(raw: str | None) -> None:
    assert parse_client_position(raw) is None


def test_the_default_place_is_unknown_in_the_fallback_zone() -> None:
    place = TurnPlace()

    assert place.timezone == DEFAULT_TIMEZONE
    assert place.timezone_source == "default"
    assert place.position_known is False


def test_coordinates_stay_out_of_the_repr_and_the_log_fields() -> None:
    place = TurnPlace(town="Springfield", latitude=40.7128, longitude=-74.006, accuracy_m=12.0)

    assert "40.7128" not in repr(place)
    assert "74.006" not in repr(place)
    assert "40.7128" not in str(place.log_fields())
    assert place.log_fields()["place_town"] == "Springfield"
    assert place.log_fields()["place_position_known"] is True


def test_the_place_is_frozen() -> None:
    with pytest.raises(Exception):
        TurnPlace().town = "Elsewhere"  # type: ignore[misc]
