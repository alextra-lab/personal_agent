"""FRE-1883 criterion 6: ``get_location`` gives the age of the position and a zone mismatch note."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.geo.turn_place import TurnPlace, current_turn_place
from personal_agent.service import app as service_app
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.location import get_location_executor


@pytest.fixture(autouse=True)
def _no_turn_place() -> Iterator[None]:
    token = current_turn_place.set(None)
    yield
    current_turn_place.reset(token)


async def _run(
    monkeypatch: pytest.MonkeyPatch, *, age: timedelta, stored_zone: str = "America/New_York"
) -> dict[str, object]:
    resolved_at = (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%S.123456789+00:00")
    memory = AsyncMock()
    memory.connected = True
    memory.get_person_location_consent = AsyncMock(return_value=True)
    memory.get_person_location = AsyncMock(
        return_value={
            "latitude": 40.7128,
            "longitude": -74.006,
            "timezone": stored_zone,
            "source": "client",
            "city": "Springfield",
            "country": "Exampleland",
            "place_source": "geo.api.gouv.fr",
            "place_distance_km": None,
            "resolved_at": resolved_at,
        }
    )
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(service_app, "memory_service", memory)
    return dict(await get_location_executor(ctx=TraceContext.new_trace(user_id=uuid4())))


@pytest.mark.asyncio
async def test_the_age_of_the_stored_position_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _run(monkeypatch, age=timedelta(days=14))

    age = result["position_age_seconds"]
    assert isinstance(age, int)
    assert abs(age - 14 * 86400) < 60


@pytest.mark.asyncio
async def test_a_request_zone_that_differs_says_the_position_is_probably_out_of_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_turn_place.set(TurnPlace(timezone="Asia/Tokyo", timezone_source="request"))

    result = await _run(monkeypatch, age=timedelta(days=14))

    note = str(result["note"])
    assert "Asia/Tokyo" in note
    assert "America/New_York" in note
    assert "probably out of date" in note


@pytest.mark.asyncio
async def test_a_request_zone_that_agrees_adds_no_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    current_turn_place.set(TurnPlace(timezone="America/New_York", timezone_source="request"))

    result = await _run(monkeypatch, age=timedelta(minutes=2))

    assert "out of date" not in str(result["note"])


@pytest.mark.asyncio
async def test_a_default_zone_is_not_a_request_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fallback zone says nothing about where the device is, so it cannot contradict."""
    current_turn_place.set(TurnPlace())

    result = await _run(monkeypatch, age=timedelta(days=14))

    assert "out of date" not in str(result["note"])
