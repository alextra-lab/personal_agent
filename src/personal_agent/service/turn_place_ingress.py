"""Build the place of one chat turn at request ingress (FRE-1883).

The PWA sends the browser time zone with every chat request, and, with location consent on, a
fresh position. This module turns those two form fields into one frozen
:class:`~personal_agent.geo.turn_place.TurnPlace`.

Rules:

- The time zone needs no consent. A bad or missing value falls back to the stored zone, then to
  ``Europe/Paris``. Nothing here raises.
- The server checks consent again. A position from a client whose consent is off is dropped.
- A request without a position gives an unknown place. The stored ``CURRENTLY_AT`` position is
  never taken as the current place.
- The remote town lookup runs only when the position moved more than ``_MOVE_KM`` from the
  stored one. Otherwise the stored town is reused, and the stored node is touched so that
  ``resolved_at`` stays fresh.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final, NamedTuple, Protocol
from uuid import UUID

from personal_agent.config import settings
from personal_agent.geo.places import Place, haversine_km, resolve_place
from personal_agent.geo.turn_place import (
    ClientPosition,
    TurnPlace,
    parse_client_position,
    valid_timezone,
)
from personal_agent.probe_context import is_probe_turn
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

#: A position that moved less than this from the stored one keeps the stored town.
_MOVE_KM: Final = 1.0


class _PlaceMemory(Protocol):
    """The memory service methods that ingress uses."""

    connected: bool

    async def get_person_location_consent(self, user_id: str, trace_id: str) -> bool:
        """Return whether the user has opted into location features."""

    async def get_person_location(self, user_id: str, trace_id: str) -> dict[str, object] | None:
        """Return the user's stored location."""

    async def update_person_location(
        self,
        user_id: str,
        latitude: float,
        longitude: float,
        timezone: str | None,
        source: str,
        trace_id: str,
        place: Place | None = None,
    ) -> None:
        """Store the user's current location."""


class _Named(NamedTuple):
    """The town of a position, and the position of the ``:Location`` node that holds it."""

    town: str | None
    country: str | None
    distance_km: float | None
    node_latitude: float
    node_longitude: float


def _number(value: object) -> float | None:
    """Return a stored number as a float, or ``None``."""
    return float(value) if isinstance(value, int | float) else None


def _text(value: object) -> str | None:
    """Return a stored non-empty string, or ``None``."""
    return value.strip() if isinstance(value, str) and value.strip() else None


async def build_turn_place(
    *,
    user_id: UUID | None,
    trace_id: str,
    client_timezone: str | None,
    client_position: str | None,
    memory: _PlaceMemory | None,
) -> TurnPlace:
    """Build the place of the turn from the request. It never raises.

    Args:
        user_id: The authenticated user. ``None`` allows only the time zone.
        trace_id: Trace id for log correlation.
        client_timezone: The ``client_timezone`` form field (an IANA name), or ``None``.
        client_position: The ``client_position`` form field (JSON), or ``None``.
        memory: The memory service, or ``None`` when it is not up.

    Returns:
        The frozen place. Without a usable position the place is unknown.
    """
    request_zone = valid_timezone(client_timezone)
    try:
        return await _build(
            user_id=user_id,
            trace_id=trace_id,
            request_zone=request_zone,
            position=parse_client_position(client_position),
            memory=memory,
        )
    except Exception as exc:
        log.warning("turn_place_build_failed", trace_id=trace_id, error_type=type(exc).__name__)
        return _from_zones(request_zone, None)


def _from_zones(request_zone: str | None, stored_zone: str | None) -> TurnPlace:
    """Build an unknown place with the first usable zone."""
    if request_zone is not None:
        return TurnPlace(timezone=request_zone, timezone_source="request")
    if stored_zone is not None:
        return TurnPlace(timezone=stored_zone, timezone_source="stored")
    return TurnPlace()


async def _build(
    *,
    user_id: UUID | None,
    trace_id: str,
    request_zone: str | None,
    position: ClientPosition | None,
    memory: _PlaceMemory | None,
) -> TurnPlace:
    """Build the place. The caller catches any error.

    Args:
        user_id: The authenticated user.
        trace_id: Trace id for log correlation.
        request_zone: The validated zone of the request, or ``None``.
        position: The parsed position, or ``None``.
        memory: The memory service, or ``None``.

    Returns:
        The place.
    """
    if is_probe_turn():
        # FRE-1886: a probe turn still gets its place for the prompt, but it reads no consent,
        # writes no Person position and no VISITED edge, and makes no town lookup. The global
        # location switch and the missing user still hold: with location off, or with no user,
        # the turn keeps its zone and carries no coordinates.
        if user_id is None or not settings.location_enabled:
            return _from_zones(request_zone, None)
        return _probe_place(request_zone, position)

    needs_store = position is not None or request_zone is None
    if (
        not needs_store
        or user_id is None
        or not settings.location_enabled
        or memory is None
        or not memory.connected
    ):
        return _from_zones(request_zone, None)

    uid = str(user_id)
    # The server enforces consent: a client position with consent off is dropped, and so is
    # the stored zone, which came from a position.
    if not await memory.get_person_location_consent(uid, trace_id):
        if position is not None:
            log.info("turn_place_position_dropped_no_consent", trace_id=trace_id)
        return _from_zones(request_zone, None)

    stored = await memory.get_person_location(uid, trace_id)
    stored_zone = valid_timezone(stored.get("timezone")) if stored else None
    if position is None:
        return _from_zones(request_zone, stored_zone)

    latitude, longitude = position.latitude, position.longitude
    if settings.location_precision == "coarse":
        latitude, longitude = round(latitude, 2), round(longitude, 2)
    zone = request_zone or stored_zone
    named = await _name_and_store(
        memory=memory,
        user_id=uid,
        trace_id=trace_id,
        latitude=latitude,
        longitude=longitude,
        zone=zone,
        stored=stored,
    )
    place = TurnPlace(
        timezone=zone or TurnPlace().timezone,
        timezone_source="request" if request_zone else ("stored" if stored_zone else "default"),
        town=named.town,
        country=named.country,
        town_distance_km=named.distance_km,
        latitude=latitude,
        longitude=longitude,
        accuracy_m=position.accuracy_m,
        captured_at=_not_future(position.captured_at),
        location_latitude=named.node_latitude,
        location_longitude=named.node_longitude,
    )
    log.info("turn_place_built", trace_id=trace_id, **place.log_fields())
    return place


def _probe_place(request_zone: str | None, position: ClientPosition | None) -> TurnPlace:
    """Build the place of a probe turn from the request alone, with no store and no lookup.

    Args:
        request_zone: The validated zone of the request, or ``None``.
        position: The parsed position, or ``None``.

    Returns:
        The place. Without a position it is the unknown place with the first usable zone.
    """
    if position is None:
        return _from_zones(request_zone, None)
    latitude, longitude = position.latitude, position.longitude
    if settings.location_precision == "coarse":
        latitude, longitude = round(latitude, 2), round(longitude, 2)
    return TurnPlace(
        timezone=request_zone or TurnPlace().timezone,
        timezone_source="request" if request_zone else "default",
        latitude=latitude,
        longitude=longitude,
        accuracy_m=position.accuracy_m,
        captured_at=_not_future(position.captured_at),
    )


def _not_future(captured_at: datetime | None) -> datetime | None:
    """Drop a fix time that lies in the future, which a skewed device clock can send."""
    if captured_at is None:
        return None
    return captured_at if captured_at <= datetime.now(UTC) else None


async def _name_and_store(
    *,
    memory: _PlaceMemory,
    user_id: str,
    trace_id: str,
    latitude: float,
    longitude: float,
    zone: str | None,
    stored: dict[str, object] | None,
) -> _Named:
    """Name the position and write ``CURRENTLY_AT``.

    A position within ``_MOVE_KM`` of the stored one reuses the stored town and rewrites the
    stored node (same coordinates), which refreshes ``resolved_at`` without a remote call and
    without a new node for GPS jitter. A position that moved further, or a stored node without
    a town, goes through ``resolve_place`` once and is stored as a new position.

    Returns:
        Town, country, distance to the town (``None`` for a commune), and the position of the
        node that was written or reused. The turn points at that node (FRE-1884), so that GPS
        jitter inside one km does not make a new ``:Location`` node for every turn.
    """
    stored_lat = _number(stored.get("latitude")) if stored else None
    stored_lon = _number(stored.get("longitude")) if stored else None
    stored_city = _text(stored.get("city")) if stored else None
    if (
        stored is not None
        and stored_lat is not None
        and stored_lon is not None
        and stored_city is not None
        and haversine_km(latitude, longitude, stored_lat, stored_lon) <= _MOVE_KM
    ):
        await memory.update_person_location(
            user_id, stored_lat, stored_lon, zone, "client", trace_id, place=None
        )
        return _Named(
            stored_city,
            _text(stored.get("country")),
            _number(stored.get("place_distance_km")),
            stored_lat,
            stored_lon,
        )

    place = await resolve_place(latitude, longitude, trace_id=trace_id)
    await memory.update_person_location(
        user_id, latitude, longitude, zone, "client", trace_id, place=place
    )
    if place is None:
        return _Named(None, None, None, latitude, longitude)
    return _Named(place.city, place.country, place.distance_km, latitude, longitude)
