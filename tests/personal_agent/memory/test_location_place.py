"""FRE-1813 item 1: the resolved town is saved on, and read from, the :Location node."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from personal_agent.geo.places import Place
from personal_agent.memory.service import MemoryService


def _make_service_with_mock() -> tuple[MemoryService, AsyncMock]:
    service = MemoryService.__new__(MemoryService)
    service.connected = True
    mock_driver = AsyncMock()
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_driver.session = lambda: mock_session
    service.driver = mock_driver
    return service, mock_session


@pytest.mark.asyncio
async def test_update_person_location_saves_the_place_on_the_node() -> None:
    service, mock_session = _make_service_with_mock()
    mock_session.run = AsyncMock()
    place = Place("Mane", "France", "FR", "geonames_cities500", 0.9)

    await service.update_person_location(
        user_id="user-1",
        latitude=43.938,
        longitude=5.7555,
        timezone="Europe/Paris",
        source="client",
        trace_id="trace-xyz",
        place=place,
    )

    query = mock_session.run.await_args.args[0]
    assert "SET l += $place_props" in query
    assert mock_session.run.await_args.kwargs["place_props"] == {
        "city": "Mane",
        "country": "France",
        "place_source": "geonames_cities500",
        "place_distance_km": 0.9,
    }


@pytest.mark.asyncio
async def test_update_person_location_without_a_place_changes_no_place_property() -> None:
    service, mock_session = _make_service_with_mock()
    mock_session.run = AsyncMock()

    await service.update_person_location("user-1", 1.0, 2.0, None, "client", "trace-xyz")

    assert mock_session.run.await_args.kwargs["place_props"] == {}


@pytest.mark.asyncio
async def test_an_api_commune_clears_an_older_distance() -> None:
    """A null distance in the merged map removes the property from the node."""
    service, mock_session = _make_service_with_mock()
    mock_session.run = AsyncMock()

    await service.update_person_location(
        "user-1",
        1.0,
        2.0,
        None,
        "client",
        "trace-xyz",
        place=Place("Mane", "France", "FR", "geo.api.gouv.fr", None),
    )

    props = mock_session.run.await_args.kwargs["place_props"]
    assert props["place_source"] == "geo.api.gouv.fr"
    assert "place_distance_km" in props
    assert props["place_distance_km"] is None


@pytest.mark.asyncio
async def test_get_person_location_returns_the_place_and_the_date() -> None:
    service, mock_session = _make_service_with_mock()
    record = {
        "latitude": 43.938,
        "longitude": 5.7555,
        "timezone": "Europe/Paris",
        "source": "client",
        "city": "Mane",
        "country": "France",
        "place_source": "geo.api.gouv.fr",
        "place_distance_km": None,
        "resolved_at": "2026-12-02T09:30:00.000000000+00:00",
    }
    result_mock = AsyncMock()
    result_mock.single = AsyncMock(return_value=record)
    mock_session.run = AsyncMock(return_value=result_mock)

    stored = await service.get_person_location("user-1", "trace-1")

    query = mock_session.run.await_args.args[0]
    assert "l.city AS city" in query
    assert "toString(l.resolved_at) AS resolved_at" in query
    assert stored is not None
    assert stored["city"] == "Mane"
    assert stored["resolved_at"] == "2026-12-02T09:30:00.000000000+00:00"
