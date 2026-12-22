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


# --- FRE-1884: the record of a turn's place, stored with the capture --------------------------

_AT = datetime(2026, 12, 20, 15, 30, 0, tzinfo=UTC)


def test_a_known_place_gives_a_known_record_with_the_request_zone_and_local_time() -> None:
    from personal_agent.geo.turn_place import TurnPlaceRecord

    place = TurnPlace(
        timezone="America/New_York",
        timezone_source="request",
        town="Springfield",
        country="Exampleland",
        latitude=40.7128,
        longitude=-74.006,
    )

    record = place.record(_AT)

    assert isinstance(record, TurnPlaceRecord)
    assert record.place_status == "known"
    assert (record.town, record.country) == ("Springfield", "Exampleland")
    assert (record.latitude, record.longitude) == (40.7128, -74.006)
    assert record.timezone == "America/New_York"
    assert record.local_time == "2026-12-20T10:30:00-05:00"


def test_the_record_uses_the_coordinates_of_the_node_that_ingress_wrote() -> None:
    place = TurnPlace(
        timezone_source="request",
        timezone="Asia/Tokyo",
        latitude=35.6762,
        longitude=139.6503,
        location_latitude=35.676,
        location_longitude=139.65,
    )

    record = place.record(_AT)

    assert (record.latitude, record.longitude) == (35.676, 139.65)


def test_an_unknown_place_gives_an_unknown_record_with_no_position() -> None:
    record = TurnPlace(timezone="Asia/Tokyo", timezone_source="request").record(_AT)

    assert record.place_status == "unknown"
    assert (record.town, record.country, record.latitude, record.longitude) == (None,) * 4
    # The device zone of this very request is a fact of the turn, so it stays.
    assert record.timezone == "Asia/Tokyo"
    assert record.local_time == "2026-12-21T00:30:00+09:00"


@pytest.mark.parametrize("source", ["stored", "default"])
def test_a_zone_that_the_request_did_not_carry_is_not_recorded_as_the_turn_zone(
    source: str,
) -> None:
    record = TurnPlace(timezone="Europe/Paris", timezone_source=source).record(_AT)  # type: ignore[arg-type]

    assert record.timezone is None
    assert record.local_time is None


def test_a_naive_time_counts_as_utc() -> None:
    place = TurnPlace(timezone="Asia/Tokyo", timezone_source="request")

    assert place.record(datetime(2026, 12, 20, 15, 30)).local_time == "2026-12-21T00:30:00+09:00"


def test_the_coordinates_stay_out_of_the_repr_and_the_log_fields() -> None:
    place = TurnPlace(
        town="Springfield",
        latitude=40.7128,
        longitude=-74.006,
        location_latitude=40.7128,
        location_longitude=-74.006,
    )
    record = place.record(_AT)

    for text in (repr(place), str(place.log_fields()), repr(record), str(record.log_fields())):
        assert "40.7128" not in text
        assert "74.006" not in text
    assert record.log_fields()["place_town"] == "Springfield"
