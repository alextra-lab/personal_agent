"""FRE-1883: the place of a turn is built once at ingress from the request."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.geo.places import Place
from personal_agent.service.turn_place_ingress import build_turn_place

_USER = uuid4()
# New York City, and a point about 0.4 km from it, and one about 8 km from it.
_NYC = (40.7128, -74.0060)
_NEAR = (40.7160, -74.0060)
_FAR = (40.7850, -74.0060)


def _position(point: tuple[float, float], **extra: object) -> str:
    return json.dumps({"latitude": point[0], "longitude": point[1], **extra})


def _stored(**overrides: object) -> dict[str, object]:
    stored: dict[str, object] = {
        "latitude": _NYC[0],
        "longitude": _NYC[1],
        "timezone": "America/New_York",
        "source": "client",
        "city": "Springfield",
        "country": "Exampleland",
        "place_source": "geo.api.gouv.fr",
        "place_distance_km": None,
        "resolved_at": "2026-12-05T10:00:00+00:00",
    }
    stored.update(overrides)
    return stored


def _memory(consent: bool = True, stored: dict[str, object] | None = None) -> MagicMock:
    memory = MagicMock()
    memory.connected = True
    memory.get_person_location_consent = AsyncMock(return_value=consent)
    memory.get_person_location = AsyncMock(return_value=stored)
    memory.update_person_location = AsyncMock()
    return memory


@pytest.fixture(autouse=True)
def _location_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "location_enabled", True)
    monkeypatch.setattr(settings, "location_precision", "precise")


@pytest.fixture
def resolve() -> Iterator[AsyncMock]:
    place = Place(
        city="Farville",
        country="Exampleland",
        country_code="XX",
        source="geo.api.gouv.fr",
        distance_km=None,
    )
    with patch(
        "personal_agent.service.turn_place_ingress.resolve_place", new=AsyncMock(return_value=place)
    ) as mocked:
        yield mocked


async def _build(
    memory: MagicMock | None,
    *,
    tz: str | None = "Asia/Tokyo",
    position: str | None = None,
) -> object:
    return await build_turn_place(
        user_id=_USER,
        trace_id="t",
        client_timezone=tz,
        client_position=position,
        memory=memory,
    )


@pytest.mark.asyncio
async def test_a_request_zone_alone_needs_no_consent_and_no_store_read() -> None:
    memory = _memory(consent=False)

    place = await _build(memory)

    assert place.timezone == "Asia/Tokyo"  # type: ignore[attr-defined]
    assert place.timezone_source == "request"  # type: ignore[attr-defined]
    assert place.position_known is False  # type: ignore[attr-defined]
    memory.get_person_location_consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_position_is_dropped_when_consent_is_off(resolve: AsyncMock) -> None:
    memory = _memory(consent=False, stored=_stored())

    place = await _build(memory, position=_position(_FAR))

    assert place.position_known is False  # type: ignore[attr-defined]
    assert place.town is None  # type: ignore[attr-defined]
    assert place.timezone == "Asia/Tokyo"  # type: ignore[attr-defined]
    resolve.assert_not_awaited()
    memory.update_person_location.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_invalid_zone_falls_back_to_the_stored_zone() -> None:
    memory = _memory(stored=_stored(timezone="America/Chicago"))

    place = await _build(memory, tz="Mars/Olympus")

    assert place.timezone == "America/Chicago"  # type: ignore[attr-defined]
    assert place.timezone_source == "stored"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_no_zone_anywhere_falls_back_to_europe_paris() -> None:
    place = await _build(_memory(stored=None), tz=None)

    assert place.timezone == "Europe/Paris"  # type: ignore[attr-defined]
    assert place.timezone_source == "default"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_request_without_a_position_is_unknown_even_with_a_stored_position() -> None:
    memory = _memory(stored=_stored())

    place = await _build(memory, tz="America/New_York")

    assert place.position_known is False  # type: ignore[attr-defined]
    assert place.town is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_moved_position_is_named_once_and_stored(resolve: AsyncMock) -> None:
    memory = _memory(stored=_stored())

    place = await _build(memory, position=_position(_FAR, accuracy_m=20))

    assert (place.town, place.country) == ("Farville", "Exampleland")  # type: ignore[attr-defined]
    assert place.position_known is True  # type: ignore[attr-defined]
    resolve.assert_awaited_once()
    args = memory.update_person_location.await_args
    assert args.args[1:3] == _FAR
    assert args.kwargs["place"].city == "Farville"


@pytest.mark.asyncio
async def test_a_position_within_one_km_reuses_the_stored_town_without_a_remote_call(
    resolve: AsyncMock,
) -> None:
    memory = _memory(stored=_stored())

    place = await _build(memory, position=_position(_NEAR))

    assert place.town == "Springfield"  # type: ignore[attr-defined]
    assert place.position_known is True  # type: ignore[attr-defined]
    resolve.assert_not_awaited()
    # The stored node is touched (same coordinates) so that resolved_at stays fresh.
    args = memory.update_person_location.await_args
    assert args.args[1:3] == _NYC
    assert args.kwargs["place"] is None


@pytest.mark.asyncio
async def test_a_position_with_no_stored_town_is_named(resolve: AsyncMock) -> None:
    memory = _memory(stored=_stored(city=None))

    place = await _build(memory, position=_position(_NEAR))

    assert place.town == "Farville"  # type: ignore[attr-defined]
    resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_position_nothing_is_near_has_no_town() -> None:
    memory = _memory(stored=None)
    with patch(
        "personal_agent.service.turn_place_ingress.resolve_place", new=AsyncMock(return_value=None)
    ):
        place = await _build(memory, position=_position(_FAR))

    assert place.position_known is True  # type: ignore[attr-defined]
    assert place.town is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_future_fix_time_is_dropped_and_a_past_one_kept(resolve: AsyncMock) -> None:
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()

    kept = await _build(_memory(stored=None), position=_position(_FAR, captured_at=past))
    dropped = await _build(_memory(stored=None), position=_position(_FAR, captured_at=future))

    assert kept.captured_at is not None  # type: ignore[attr-defined]
    assert dropped.captured_at is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_coarse_deployment_rounds_the_position(
    monkeypatch: pytest.MonkeyPatch, resolve: AsyncMock
) -> None:
    monkeypatch.setattr(settings, "location_precision", "coarse")

    place = await _build(_memory(stored=None), position=_position((40.71284, -74.00601)))

    assert (place.latitude, place.longitude) == (40.71, -74.01)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_failing_store_never_raises() -> None:
    memory = _memory()
    memory.get_person_location_consent = AsyncMock(side_effect=RuntimeError("down"))

    place = await _build(memory, position=_position(_FAR))

    assert place.timezone == "Asia/Tokyo"  # type: ignore[attr-defined]
    assert place.position_known is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_disabled_feature_or_a_missing_store_keeps_only_the_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_store = await _build(None, position=_position(_FAR))
    monkeypatch.setattr(settings, "location_enabled", False)
    disabled = await _build(_memory(stored=_stored()), position=_position(_FAR))

    for place in (without_store, disabled):
        assert place.position_known is False  # type: ignore[attr-defined]
        assert place.timezone == "Asia/Tokyo"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_log_holds_the_town_and_never_the_coordinates(resolve: AsyncMock) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        await _build(_memory(stored=None), position=_position((40.71284, -74.00601)))

    text = str(logs)
    assert "turn_place_built" in text
    assert "Farville" in text
    assert "40.71284" not in text
    assert "74.00601" not in text


# --- FRE-1884: the node that the turn will point to --------------------------------------------


@pytest.mark.asyncio
async def test_a_position_within_one_km_points_the_turn_at_the_stored_node(
    resolve: AsyncMock,
) -> None:
    """The turn keeps its own fix, and also the key of the node that ingress reused."""
    place = await _build(_memory(stored=_stored()), position=_position(_NEAR))

    assert (place.latitude, place.longitude) == _NEAR  # type: ignore[attr-defined]
    assert (place.location_latitude, place.location_longitude) == _NYC  # type: ignore[attr-defined]
    record = place.record(datetime.now(UTC))  # type: ignore[attr-defined]
    assert (record.latitude, record.longitude) == _NYC
    assert record.town == "Springfield"


@pytest.mark.asyncio
async def test_a_moved_position_points_the_turn_at_the_node_that_was_written(
    resolve: AsyncMock,
) -> None:
    place = await _build(_memory(stored=_stored()), position=_position(_FAR))

    assert (place.location_latitude, place.location_longitude) == _FAR  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_coarse_deployment_keys_the_node_on_the_rounded_position(
    monkeypatch: pytest.MonkeyPatch, resolve: AsyncMock
) -> None:
    monkeypatch.setattr(settings, "location_precision", "coarse")

    place = await _build(_memory(stored=None), position=_position((40.71284, -74.00601)))

    record = place.record(datetime.now(UTC))  # type: ignore[attr-defined]
    assert (record.latitude, record.longitude) == (40.71, -74.01)


@pytest.mark.asyncio
async def test_a_turn_without_a_position_has_no_node_even_with_a_stored_position() -> None:
    place = await _build(_memory(stored=_stored()), tz="America/New_York")

    assert place.location_latitude is None  # type: ignore[attr-defined]
    assert place.record(datetime.now(UTC)).place_status == "unknown"  # type: ignore[attr-defined]
