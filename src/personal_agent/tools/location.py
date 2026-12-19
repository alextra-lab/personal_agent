"""Location resolution tool for FRE-230."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol, cast

from personal_agent.config import settings
from personal_agent.geo.places import nearest_local_place
from personal_agent.geo.turn_place import current_turn_place
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

LocationCode = Literal["location_disabled", "memory_unavailable"]


class LocationError(ToolError[LocationCode]):
    """A ``get_location`` failure (ADR-0156 D6.1).

    An unresolved location (``resolved: false`` with a reason) is an answer, not a failure.
    """


_EXPLICIT_LOCATION_RE = re.compile(
    r"\b(?:i\s+am|i'm|im|i\s+was|currently|today)\s+(?:in|near|at)\s+"
    r"(?P<city>[A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,80})",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class LocationResolution:
    """Resolved location value object.

    Args:
        city: City or locality name when available.
        country: Country name when available.
        latitude: Device latitude when available.
        longitude: Device longitude when available.
        timezone: Browser-provided IANA timezone name when available.
        source: Source used to resolve the location.
        precise: Whether the result contains full device-fidelity coordinates.
        distance_km: Distance from the position to ``city`` for a GeoNames cities500 name.
            ``None`` for a commune from the official API (the position is inside it) and for
            a place the user named.
        place_source: Where ``city`` came from (``geo.api.gouv.fr`` or ``geonames_cities500``).
        resolved_at: ISO time of the stored position. ``None`` for a place the user named.
    """

    city: str | None
    country: str | None
    latitude: float | None
    longitude: float | None
    timezone: str | None
    source: Literal["explicit", "client"]
    precise: bool
    distance_km: float | None = None
    place_source: str | None = None
    resolved_at: str | None = None


class LocationProvider(Protocol):
    """Protocol for resolving a location from request context."""

    async def resolve(self, context: TraceContext) -> LocationResolution | None:
        """Resolve a location for a trace.

        Args:
            context: Trace context used for telemetry correlation.

        Returns:
            LocationResolution when a location can be resolved, otherwise None.
        """


class ExplicitLocationProvider:
    """Resolve a city-only location from user-stated session notes.

    This parser intentionally does not geocode the city, infer a country, or
    infer timezone. It only recognizes simple phrases such as "I'm in Lisbon".
    """

    def __init__(self, session_notes: str | None) -> None:
        """Initialize the provider.

        Args:
            session_notes: Session notes or recent user text to scan.
        """
        self._session_notes = session_notes or ""

    async def resolve(self, context: TraceContext) -> LocationResolution | None:
        """Parse an explicit city mention from session notes.

        Args:
            context: Trace context used for telemetry correlation.

        Returns:
            City-level LocationResolution, or None when no location is found.
        """
        match = _EXPLICIT_LOCATION_RE.search(self._session_notes)
        if not match:
            log.info("explicit_location_not_found", trace_id=context.trace_id)
            return None

        city = _clean_city(match.group("city"))
        if not city:
            log.info("explicit_location_not_found", trace_id=context.trace_id)
            return None

        resolution = LocationResolution(
            city=city,
            country=None,
            latitude=None,
            longitude=None,
            timezone=None,
            source="explicit",
            precise=False,
        )
        log.info(
            "explicit_location_resolved",
            trace_id=context.trace_id,
            city=resolution.city,
            country=resolution.country,
            source=resolution.source,
        )
        return resolution


class ClientCoordinatesProvider:
    """Resolve location from browser/device supplied coordinates."""

    def __init__(
        self,
        latitude: float,
        longitude: float,
        timezone: str | None,
        precision: str,
    ) -> None:
        """Initialize the provider.

        Args:
            latitude: Browser/device latitude.
            longitude: Browser/device longitude.
            timezone: Browser-provided IANA timezone string.
            precision: ``"precise"`` keeps coordinates verbatim; ``"coarse"``
                rounds latitude and longitude to two decimals.
        """
        self._latitude = latitude
        self._longitude = longitude
        self._timezone = timezone
        self._precision = precision

    async def resolve(self, context: TraceContext) -> LocationResolution:
        """Return client-provided coordinates.

        Args:
            context: Trace context used for telemetry correlation.

        Returns:
            LocationResolution built from device coordinates.
        """
        coarse = self._precision == "coarse"
        latitude = round(self._latitude, 2) if coarse else self._latitude
        longitude = round(self._longitude, 2) if coarse else self._longitude
        resolution = LocationResolution(
            city=None,
            country=None,
            latitude=latitude,
            longitude=longitude,
            timezone=self._timezone,
            source="client",
            precise=not coarse,
        )
        log.info(
            "client_location_resolved",
            trace_id=context.trace_id,
            city=resolution.city,
            country=resolution.country,
            source=resolution.source,
        )
        return resolution


get_location_tool = ToolDefinition(
    name="get_location",
    description=(
        "Return the user's last stored location: town (city) and country, the coordinates, the "
        "IANA timezone, the source of the town name, and resolved_at, the date of the stored "
        "position. A town from cities500 comes with distance_km (near that town). "
        "The position is the last stored position of the PWA, not a live reading: the app sends a "
        "position with each chat turn when location is on, but it can send none (no fix). "
        "position_age_seconds gives the age. A note says when the time zone of the request "
        "differs from the stored one: then the position is probably out of date. Give "
        "resolved_at when you say where the user is, and do not call the position live or "
        "current. "
        "Do not name a place that this tool did not return: use city and country as returned, "
        "and never guess a town from the coordinates. If city is null, say only that no town "
        "name is available and use the coordinates with a search tool. "
        "The Current Date & Time block of the turn already gives the local time, the time zone "
        "and, when the app sent a position, the town and country. Do not call this tool to "
        "learn them. Call it when that block says Place: unknown, or when you need the "
        "coordinates for a location-dependent request (near me, nearby places, local weather, "
        "commute, events), and never ask the user where they are before you call it. "
        "It reads a place the user named in session_notes ('I'm in Lisbon today') before the "
        "stored device location. "
        "resolved=false with reason consent_not_given means location sharing is off: tell "
        "the user they can turn it on in the PWA settings drawer. no_location_stored and "
        "no_user are answers too, not errors. "
        "Do not use it for a place the user asks about that is not where they are. "
        'Examples: get_location(), get_location(session_notes="I\'m in Lisbon today").'
    ),
    category="network",
    parameters=[
        ToolParameter(
            name="session_notes",
            type="string",
            description="Session notes or recent user text that may include an explicit location.",
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=10,
    error_codes=error_codes(LocationError),
    max_result_tokens=1_000,
)


async def get_location_executor(
    session_notes: str | None = None,
    *,
    ctx: TraceContext,
) -> dict[str, object]:
    """Execute location resolution.

    Args:
        session_notes: Session notes or recent user text to scan first.
        ctx: Trace context for logging and user scoping.

    Returns:
        Dict containing the resolved location, or ``resolved=False`` with a
        reason when no location can be returned.

    Raises:
        LocationError: When location features or memory service are unavailable.
    """
    trace_id = ctx.trace_id
    log.info("get_location_called", trace_id=trace_id)

    if not settings.location_enabled:
        log.info("get_location_disabled", trace_id=trace_id)
        raise LocationError(
            "location_disabled",
            "Location features are disabled.",
            retryable=False,
            next_action="Do not retry. Ask the user for the place if the answer needs it.",
        )

    user_id = ctx.user_id
    if user_id is None:
        log.info("get_location_no_user", trace_id=trace_id)
        return {"resolved": False, "reason": "no_user"}

    start_time = time.perf_counter()
    svc = _get_memory_service()
    if svc is None or not getattr(svc, "connected", False):
        log.warning("get_location_memory_unavailable", trace_id=trace_id)
        raise LocationError(
            "memory_unavailable",
            "Memory service unavailable or not connected.",
            retryable=True,
            next_action="Call get_location once more later; if it fails again, ask the user.",
        )

    consent = await svc.get_person_location_consent(str(user_id), trace_id)
    if not consent:
        log.info("get_location_consent_not_given", trace_id=trace_id)
        return {"resolved": False, "reason": "consent_not_given"}

    explicit = await ExplicitLocationProvider(session_notes).resolve(ctx)
    if explicit is not None:
        return _executor_output(explicit, start_time)

    stored = await svc.get_person_location(str(user_id), trace_id)
    if stored is None:
        log.info("get_location_no_location_stored", trace_id=trace_id)
        return {"resolved": False, "reason": "no_location_stored"}

    latitude = _float_or_none(stored.get("latitude"))
    longitude = _float_or_none(stored.get("longitude"))
    city = _string_or_none(stored.get("city"))
    country = _string_or_none(stored.get("country"))
    place_source = _string_or_none(stored.get("place_source"))
    distance_km = _float_or_none(stored.get("place_distance_km"))
    if city is None and latitude is not None and longitude is not None:
        # FRE-1813: a position stored before the town was saved. Name it from the local table
        # only. This read never calls a service.
        local = await nearest_local_place(latitude, longitude)
        if local is not None:
            city, country = local.city, local.country
            place_source, distance_km = local.source, local.distance_km
    resolution = LocationResolution(
        city=city,
        country=country,
        latitude=latitude,
        longitude=longitude,
        timezone=_string_or_none(stored.get("timezone")),
        source="client",
        precise=stored.get("source") == "client" and settings.location_precision != "coarse",
        distance_km=distance_km,
        place_source=place_source,
        resolved_at=_string_or_none(stored.get("resolved_at")),
    )
    log.info(
        "get_location_completed",
        trace_id=trace_id,
        resolved=True,
        city=resolution.city,
        country=resolution.country,
        source=resolution.source,
    )
    return _executor_output(resolution, start_time)


class _MemoryLocationService(Protocol):
    """Memory service methods required by get_location."""

    connected: bool

    async def get_person_location_consent(self, user_id: str, trace_id: str) -> bool:
        """Return whether the user has opted into location features."""

    async def get_person_location(self, user_id: str, trace_id: str) -> dict[str, object] | None:
        """Return the user's stored location."""


def _get_memory_service() -> _MemoryLocationService | None:
    """Resolve the global MemoryService at call time."""
    try:
        from personal_agent.service.app import memory_service as global_memory_service
    except ImportError, AttributeError:
        return None
    return cast(_MemoryLocationService | None, global_memory_service)


def _clean_city(raw_city: str) -> str | None:
    """Normalize a parsed city candidate.

    Args:
        raw_city: Raw city text from the explicit-location regex.

    Returns:
        Cleaned city, or None when empty.
    """
    city = raw_city.strip(" .,!?:;")
    for delimiter in (" today", " tomorrow", " yesterday", " right now", " this week"):
        index = city.lower().find(delimiter)
        if index != -1:
            city = city[:index]
    return city.strip() or None


def _executor_output(resolution: LocationResolution, start_time: float) -> dict[str, object]:
    """Serialize a resolution for tool output.

    Args:
        resolution: Location resolution to serialize.
        start_time: Perf-counter start time.

    Returns:
        Tool output dictionary.
    """
    output: dict[str, object] = {
        "resolved": True,
        "location": asdict(resolution),
        "latency_ms": _latency_ms(start_time),
    }
    if resolution.source == "client":
        note = "Last stored position of the PWA, dated by resolved_at. It is not a live reading."
        age = _position_age_seconds(resolution.resolved_at)
        if age is not None:
            output["position_age_seconds"] = age
        mismatch = _timezone_mismatch_note(resolution.timezone)
        if mismatch is not None:
            note = f"{note} {mismatch}"
        output["note"] = note
    return output


def _position_age_seconds(resolved_at: str | None) -> int | None:
    """Return the age of a stored position in whole seconds (FRE-1883).

    Args:
        resolved_at: ISO text of the stored position. A store may give nanoseconds.

    Returns:
        The age, or ``None`` when the text is missing or unreadable.
    """
    if resolved_at is None:
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", resolved_at.strip().replace("Z", "+00:00"))
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - stamp).total_seconds()))


def _timezone_mismatch_note(stored_timezone: str | None) -> str | None:
    """Say that the stored position is probably out of date when the zones differ (FRE-1883).

    Args:
        stored_timezone: The IANA zone stored with the position.

    Returns:
        A sentence, or ``None`` when this turn's request carried no zone or the zones agree.
    """
    place = current_turn_place.get()
    if place is None or place.timezone_source != "request" or stored_timezone is None:
        return None
    if place.timezone == stored_timezone:
        return None
    return (
        f"The time zone of this request ({place.timezone}) differs from the time zone of the "
        f"stored position ({stored_timezone}). The stored position is probably out of date."
    )


def _latency_ms(start_time: float) -> float:
    """Compute elapsed milliseconds.

    Args:
        start_time: Perf-counter start time.

    Returns:
        Elapsed milliseconds.
    """
    return (time.perf_counter() - start_time) * 1000


def _float_or_none(value: object) -> float | None:
    """Convert a stored value to float when possible."""
    if isinstance(value, int | float):
        return float(value)
    return None


def _string_or_none(value: object) -> str | None:
    """Convert a stored value to a non-empty string when possible."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
