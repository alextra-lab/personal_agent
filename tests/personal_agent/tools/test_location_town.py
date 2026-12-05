"""FRE-1813 item 1: ``get_location`` returns a town, its source and the date of the position.

The local table is the real baked file. No test calls the network.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.geo import places
from personal_agent.service import app as service_app
from personal_agent.service.auth import RequestUser
from personal_agent.service.models import LocationPreferenceUpdate
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.location import get_location_executor, get_location_tool

# GeoNames centre of Mane (43.93795, 5.76718), moved west by about 1 km.
_MANE_LAT, _MANE_LON = 43.9380, 5.7555
_STORED_AT = "2026-12-02T09:30:00.000000000+00:00"


def _stored(**overrides: object) -> dict[str, object]:
    stored: dict[str, object] = {
        "latitude": _MANE_LAT,
        "longitude": _MANE_LON,
        "timezone": "Europe/Paris",
        "source": "client",
        "city": None,
        "country": None,
        "place_source": None,
        "place_distance_km": None,
        "resolved_at": _STORED_AT,
    }
    stored.update(overrides)
    return stored


async def _run_executor(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, object]
) -> dict[str, object]:
    mock_memory = AsyncMock()
    mock_memory.connected = True
    mock_memory.get_person_location_consent = AsyncMock(return_value=True)
    mock_memory.get_person_location = AsyncMock(return_value=stored)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(service_app, "memory_service", mock_memory)
    return dict(await get_location_executor(ctx=TraceContext.new_trace(user_id=uuid4())))


def _location(result: dict[str, object]) -> dict[str, object]:
    location = result["location"]
    assert isinstance(location, dict)
    return location


@pytest.mark.asyncio
async def test_a_stored_town_is_returned_with_its_source_and_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = _stored(city="Mane", country="France", place_source="geo.api.gouv.fr")

    location = _location(await _run_executor(monkeypatch, stored))

    assert location["city"] == "Mane"
    assert location["country"] == "France"
    assert location["place_source"] == "geo.api.gouv.fr"
    assert location["distance_km"] is None
    assert location["resolved_at"] == _STORED_AT


@pytest.mark.asyncio
async def test_a_stored_cities500_town_returns_its_distance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = _stored(
        city="Mane", country="France", place_source="geonames_cities500", place_distance_km=0.9
    )

    location = _location(await _run_executor(monkeypatch, stored))

    assert location["place_source"] == "geonames_cities500"
    assert location["distance_km"] == 0.9


@pytest.mark.asyncio
async def test_an_old_position_gets_its_town_from_the_local_table_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node saved before FRE-1813 has no city: the read names it locally, with no network."""

    async def no_api(*args: object, **kwargs: object) -> str | None:
        raise AssertionError("get_location must never call the commune API")

    monkeypatch.setattr(places, "lookup_commune", no_api)

    location = _location(await _run_executor(monkeypatch, _stored()))

    assert location["city"] == "Mane"
    assert location["country"] == "France"
    assert location["place_source"] == "geonames_cities500"
    distance = location["distance_km"]
    assert isinstance(distance, float) and 0.5 <= distance <= 1.5
    assert location["resolved_at"] == _STORED_AT


@pytest.mark.asyncio
async def test_the_result_says_that_the_position_is_stored_not_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run_executor(monkeypatch, _stored())

    assert "not a live reading" in str(result["note"])


@pytest.mark.asyncio
async def test_a_position_with_no_place_near_it_returns_no_city(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    location = _location(await _run_executor(monkeypatch, _stored(latitude=0.0, longitude=-30.0)))

    assert location["city"] is None
    assert location["place_source"] is None


def test_the_description_forbids_naming_a_place_the_tool_did_not_return() -> None:
    text = get_location_tool.description.lower()
    assert "do not name a place that this tool did not return" in text
    assert "last stored position" in text
    assert "not a live reading" in text
    assert "resolved_at" in text


async def _patch(
    monkeypatch: pytest.MonkeyPatch, resolved: places.Place | None, lat: float, lon: float
) -> tuple[AsyncMock, list[tuple[float, float]]]:
    calls: list[tuple[float, float]] = []

    async def fake_resolve(
        latitude: float, longitude: float, **kwargs: object
    ) -> places.Place | None:
        calls.append((latitude, longitude))
        return resolved

    monkeypatch.setattr(places, "resolve_place", fake_resolve)
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "location_precision", "precise")
    mock_memory = AsyncMock()
    mock_memory.connected = True
    mock_memory.set_person_location_consent = AsyncMock(return_value=None)
    mock_memory.update_person_location = AsyncMock(return_value=None)
    monkeypatch.setattr(service_app, "memory_service", mock_memory)
    payload = LocationPreferenceUpdate(consent_enabled=True, latitude=lat, longitude=lon)
    await service_app.update_location_preference(
        payload, request_user=RequestUser(user_id=uuid4(), email="owner@example.com")
    )
    return mock_memory, calls


@pytest.mark.asyncio
async def test_patch_resolves_the_place_once_and_stores_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    place = places.Place("Mane", "France", "FR", "geo.api.gouv.fr", None)

    memory, calls = await _patch(monkeypatch, place, _MANE_LAT, _MANE_LON)

    assert calls == [(_MANE_LAT, _MANE_LON)]
    assert memory.update_person_location.await_args.kwargs["place"] == place


@pytest.mark.asyncio
async def test_patch_still_stores_the_position_when_no_place_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory, _ = await _patch(monkeypatch, None, 0.0, -30.0)

    memory.update_person_location.assert_awaited_once()
    assert memory.update_person_location.await_args.kwargs["place"] is None
