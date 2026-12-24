"""Native weather tool on Open-Meteo (FRE-1769).

A forecast is structured data, so it gets its own tool rather than a web_search category.
Open-Meteo is free and needs no key. A place name is geocoded with Open-Meteo's geocoding
API; coordinates skip that step, except when a name comes with them: then the name is geocoded
and the coordinates are checked against it (FRE-1940). The result text has the present weather
and one line per day, each with its local time and values with units; ``hourly=true`` adds one
line per hour (FRE-1962: the hourly lines were 80 % of a 4,300 token answer). The result's
``url`` is the forecast request, so grounding can cite it (``ENTRY_SOURCE_TOOLS``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import httpx

from personal_agent.config import settings
from personal_agent.geo.geocoding import (
    AmbiguousPlaceError,
    PlaceNotFoundError,
    RegionNotFoundError,
    Resolution,
    describe,
    lookup_place,
)
from personal_agent.geo.places import haversine_km
from personal_agent.geo.turn_place import current_turn_place
from personal_agent.security import EgressBlockedError, create_guarded_http_client
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

WeatherCode = Literal[
    "missing_location",
    "invalid_coordinates",
    "unknown_location",
    "ambiguous_location",
    "region_not_found",
    "http_error",
    "connect_failed",
    "upstream_timeout",
    "blocked_by_domain_guard",
    "weather_failed",
]


class WeatherError(ToolError[WeatherCode]):
    """A ``weather`` failure (ADR-0156 D6.1)."""


GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

_DEFAULT_DAYS = 3
#: Hourly lines for a day cost as much as the rest of the answer, so an hourly ask is for today.
_DEFAULT_HOURLY_DAYS = 1
_MAX_DAYS = 7
_CURRENT_FIELDS = ("temperature_2m", "precipitation", "wind_speed_10m", "weather_code")
_HOURLY_FIELDS = (
    "temperature_2m",
    "precipitation",
    "precipitation_probability",
    "wind_speed_10m",
    "weather_code",
)
_DAILY_FIELDS = ("temperature_2m_min", "temperature_2m_max", "precipitation_sum", "weather_code")

# WMO weather interpretation codes, as Open-Meteo documents them.
_WMO_CODES: Mapping[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

# Coordinates this close to the stored position of the turn are that position. The stored
# node of a position that moved under 1 km keeps its older coordinates, and the model may cut
# the digits.
_SAME_POSITION_KM = 2.0

_RETRY_LATER = (
    "Call weather once more; if it fails again, tell the user the forecast is unavailable."
)


def describe_weather_code(code: object) -> str:
    """Return the words for a WMO weather code.

    Args:
        code: The ``weather_code`` value from Open-Meteo (an int, or ``None`` when missing).

    Returns:
        The description, ``"weather code N"`` for a code not in the table, or
        ``"unknown conditions"`` when there is no code.
    """
    if isinstance(code, bool) or not isinstance(code, int | float):
        return "unknown conditions"
    return _WMO_CODES.get(int(code), f"weather code {int(code)}")


weather_tool = ToolDefinition(
    name="weather",
    description=(
        "Get the weather forecast for a place from Open-Meteo: current conditions and one line "
        "per day, in local time, with units. hourly=true adds one line per hour, only for a "
        "question about hours of the day. "
        "Use it for any weather, temperature, rain or wind question, not web_search. "
        "When the user named a place, pass it as location and nothing else: never add "
        "coordinates from memory. Pass latitude and longitude only when a tool returned them, "
        "as returned. "
        "When the user or the conversation makes clear which region, state or country is meant, "
        "pass it as region (English or local name), or write it after the name "
        "('Paris, Texas'); never invent one. If the name alone is not enough, the result is an "
        "error that lists the places: ask the user which one, then call again with region. "
        "When several places match, the note names the chosen place and the others: say which "
        "place the forecast is for. matched_by says how the place was decided. "
        "If a name and coordinates disagree by more than 25 km, the forecast is for the name and "
        "the result says so. Coordinates alone have no place name: name a place only when a "
        "tool of this turn returned its name. days is 1 to 7 (default 3, 1 with hourly). "
        "The result's url is citable. "
        'Examples: weather(location="Lyon"), weather(location="Tokyo", hourly=true), '
        'weather(location="Springfield", region="Illinois").'
    ),
    category="network",
    parameters=[
        ToolParameter(
            name="location",
            type="string",
            description=("The place name the user gave, e.g. 'Lyon'. A bare city name works best."),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="region",
            type="string",
            description=(
                "Region, state or country, only when made clear, e.g. 'Texas'. It narrows the "
                "places of that name."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="latitude",
            type="number",
            description="Degrees, only as a tool returned it. Use with longitude.",
            required=False,
            default=None,
            json_schema=None,
            private=True,
        ),
        ToolParameter(
            name="longitude",
            type="number",
            description="Degrees, only as a tool returned it. Use with latitude.",
            required=False,
            default=None,
            json_schema=None,
            private=True,
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Forecast days, 1 to 7 (default 3).",
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="hourly",
            type="boolean",
            description="One line per hour (default false).",
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    # Same footing as web_search: a fixed, operator-chosen host (Open-Meteo), not a
    # model-chosen one as with fetch_url. Only the place name or coordinates leave.
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=30,
    error_codes=error_codes(WeatherError),
    max_result_tokens=12_000,
    truncation_next_action="Call weather again with fewer days or without hourly.",
)


def _with_unit(value: object, unit: str) -> str:
    """Format one value with its unit, ``n/a`` when the value is missing.

    Args:
        value: The number from the response, or ``None``.
        unit: The unit from the response's ``*_units`` block.

    Returns:
        ``"19.6°C"`` or ``"14.0 km/h"`` style text.
    """
    if value is None:
        return "n/a"
    if unit.startswith("°") or unit == "%":
        return f"{value}{unit}"
    return f"{value} {unit}".rstrip()


def _local(stamp: object) -> str:
    """Return an Open-Meteo ISO local time (``2026-11-11T15:00``) as ``2026-11-11 15:00``."""
    return str(stamp).replace("T", " ")


def _mapping(node: object) -> Mapping[str, object]:
    """Return ``node`` when it is a JSON object, else an empty mapping."""
    return node if isinstance(node, Mapping) else {}


def _column(block: Mapping[str, object], name: str) -> Sequence[object]:
    """Return one column of an hourly or daily block, empty when absent."""
    values = block.get(name)
    return values if isinstance(values, list) else []


def _units(data: Mapping[str, object], key: str) -> dict[str, str]:
    """Return a ``*_units`` block as name -> unit text."""
    return {k: str(v) for k, v in _mapping(data.get(key)).items()}


def format_forecast(
    data: Mapping[str, object], place: str, note: str | None = None, *, hourly: bool = False
) -> str:
    """Render an Open-Meteo forecast response as text: the present weather and one line per day.

    Args:
        data: The parsed forecast response.
        place: How to name the place in the header line.
        note: A sentence for the line after the header (a correction or a caveat), if any.
        hourly: Also write one line per hour (FRE-1962: they are most of the size of an answer).

    Returns:
        The text. Times are the place's local time (the request uses ``timezone=auto``).
    """
    tz = data.get("timezone", "local time")
    abbr = data.get("timezone_abbreviation")
    zone = f"{tz} ({abbr})" if abbr and abbr != tz else str(tz)
    lines = [f"Weather for {place}. Times are local, {zone}. Source: Open-Meteo."]
    if note:
        lines.append(f"Note: {note}")

    current = _mapping(data.get("current"))
    if current:
        cu = _units(data, "current_units")
        lines.append(
            f"Current ({_local(current.get('time'))}): "
            f"{_with_unit(current.get('temperature_2m'), cu.get('temperature_2m', ''))}, "
            f"{describe_weather_code(current.get('weather_code'))}, "
            f"precipitation {_with_unit(current.get('precipitation'), cu.get('precipitation', ''))}, "
            f"wind {_with_unit(current.get('wind_speed_10m'), cu.get('wind_speed_10m', ''))}"
        )

    daily = _mapping(data.get("daily"))
    du = _units(data, "daily_units")
    cols = {name: _column(daily, name) for name in _DAILY_FIELDS}
    lines.append("Daily:")
    for i, day in enumerate(_column(daily, "time")):
        row = {name: (col[i] if i < len(col) else None) for name, col in cols.items()}
        lines.append(
            f"{day}: {describe_weather_code(row['weather_code'])}, "
            f"min {_with_unit(row['temperature_2m_min'], du.get('temperature_2m_min', ''))}, "
            f"max {_with_unit(row['temperature_2m_max'], du.get('temperature_2m_max', ''))}, "
            f"precipitation {_with_unit(row['precipitation_sum'], du.get('precipitation_sum', ''))}"
        )

    if not hourly:
        return "\n".join(lines)

    hourly_block = _mapping(data.get("hourly"))
    hu = _units(data, "hourly_units")
    cols = {name: _column(hourly_block, name) for name in _HOURLY_FIELDS}
    lines.append("Hourly:")
    for i, stamp in enumerate(_column(hourly_block, "time")):
        row = {name: (col[i] if i < len(col) else None) for name, col in cols.items()}
        probability = _with_unit(
            row["precipitation_probability"], hu.get("precipitation_probability", "")
        )
        lines.append(
            f"{_local(stamp)}: "
            f"{_with_unit(row['temperature_2m'], hu.get('temperature_2m', ''))}, "
            f"{describe_weather_code(row['weather_code'])}, "
            f"precipitation {_with_unit(row['precipitation'], hu.get('precipitation', ''))} "
            f"({probability} chance), "
            f"wind {_with_unit(row['wind_speed_10m'], hu.get('wind_speed_10m', ''))}"
        )
    return "\n".join(lines)


async def _get_json(client: httpx.AsyncClient, url: str, *, trace_id: str) -> Mapping[str, object]:
    """GET one Open-Meteo URL and return its JSON object.

    Args:
        client: The guarded client.
        url: The full request URL.
        trace_id: Trace id for logging.

    Returns:
        The parsed JSON object.

    Raises:
        WeatherError: ``http_error`` on a non-2xx status, ``weather_failed`` on a body that
            is not a JSON object.
    """
    resp = await client.get(url)
    if resp.is_error:
        reason = ""
        try:
            reason = str(_mapping(resp.json()).get("reason") or "")
        except ValueError:
            pass
        log.error(
            "weather_http_error",
            trace_id=trace_id,
            status=resp.status_code,
            url=_endpoint(url),
        )
        temporary = resp.status_code == 429 or resp.status_code >= 500
        raise WeatherError(
            "http_error",
            f"Open-Meteo returned HTTP {resp.status_code}" + (f": {reason}" if reason else "."),
            retryable=temporary,
            next_action=_RETRY_LATER if temporary else "Check the arguments; do not retry as is.",
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise WeatherError(
            "weather_failed",
            "Open-Meteo returned a body that is not JSON.",
            retryable=True,
            next_action=_RETRY_LATER,
        ) from exc
    if not isinstance(data, Mapping):
        raise WeatherError(
            "weather_failed",
            "Open-Meteo returned JSON that is not an object.",
            retryable=True,
            next_action=_RETRY_LATER,
        )
    return data


def _coordinate(value: object, name: str, bound: float) -> float:
    """Parse and range-check one coordinate.

    Args:
        value: The model's argument.
        name: ``latitude`` or ``longitude``, for the message.
        bound: 90 or 180.

    Returns:
        The coordinate as a float.

    Raises:
        WeatherError: ``invalid_coordinates`` when it is not a number in range.
    """
    try:
        number = float(str(value))
    except ValueError:
        number = float("nan")
    if not -bound <= number <= bound:
        raise WeatherError(
            "invalid_coordinates",
            f"{name} must be a number from {-bound:g} to {bound:g}, got {value!r}.",
            retryable=True,
            next_action="Call weather again with valid coordinates, or with a location name.",
        )
    return number


def _geocode_url(location: str, count: int, language: str | None = None) -> str:
    """Return the geocoding request URL for a place name, with the names in ``language``."""
    params: dict[str, str | int] = {"name": location, "count": count}
    if language:
        params["language"] = language
    return str(httpx.URL(GEOCODING_URL, params=params))


def _endpoint(url: str) -> str:
    """Return a request URL without its query, for a log record.

    The query of a forecast request holds the position of the forecast, and coordinates are
    private (FRE-230).
    """
    return str(httpx.URL(url).copy_with(query=None))


async def _geocode(client: httpx.AsyncClient, url: str, *, trace_id: str) -> list[object]:
    """Run one geocoding request and return its candidates, best first.

    Args:
        client: The guarded client.
        url: The request URL from :func:`_geocode_url`.
        trace_id: Trace id for logging.

    Returns:
        The ``results`` list, empty when the name matches no place.

    Raises:
        WeatherError: The failures of :func:`_get_json`.
    """
    results = (await _get_json(client, url, trace_id=trace_id)).get("results")
    return results if isinstance(results, list) else []


@dataclass(frozen=True)
class _Resolved:
    """The place that the forecast is for.

    Args:
        lat: Latitude of the forecast request.
        lon: Longitude of the forecast request.
        place: The result's ``location``. It holds a ``name`` only when the place is named.
        label: How the header line names the place.
        matched_by: How the place was decided (the result's ``matched_by``).
        note: A choice, a correction or a caveat for the result, or ``None``.
    """

    lat: float
    lon: float
    place: dict[str, object]
    label: str
    matched_by: str
    note: str | None = None


def _from_resolution(res: Resolution) -> _Resolved:
    """Turn the decision of :func:`lookup_place` into the place of the forecast."""
    place = res.place
    return _Resolved(
        res.latitude,
        res.longitude,
        {
            "name": place.name,
            "admin1": place.admin1,
            "country": place.country,
            "latitude": res.latitude,
            "longitude": res.longitude,
        },
        f"{place.label} ({res.latitude:g}, {res.longitude:g})",
        res.matched_by,
        res.note,
    )


def _unchecked(location: str, lat: float, lon: float) -> _Resolved:
    """The coordinates stand, because the name could not be checked against them."""
    return _Resolved(
        lat,
        lon,
        {"latitude": lat, "longitude": lon},
        f"coordinates {lat:g}, {lon:g} (not checked against '{location}')",
        "coordinates",
        f"The place name '{location}' could not be checked against the coordinates "
        "(the geocoding failed or found no match). The forecast is for the coordinates "
        f"{lat:g}, {lon:g}; it may not be for '{location}'.",
    )


def _turn_position() -> tuple[float, float] | None:
    """Return the position that this turn carried, or ``None``."""
    turn = current_turn_place.get()
    if turn is None or turn.latitude is None or turn.longitude is None:
        return None
    return turn.latitude, turn.longitude


def _ambiguous(exc: AmbiguousPlaceError) -> WeatherError:
    """Build the error for a name that several places bear and nothing decides."""
    first = exc.candidates[0]
    example = first.admin1 or first.country or ""
    return WeatherError(
        "ambiguous_location",
        f"'{exc.request}' names several places, and nothing in the request tells which one. "
        f"The largest: {describe(exc.candidates)}.",
        retryable=False,
        next_action=(
            "Do not guess. Ask the user which place they mean. Then call weather again with "
            f"the same name and region set to its region or country, e.g. "
            f'weather(location="{exc.request}", region="{example}").'
        ),
    )


def _region_missing(exc: RegionNotFoundError) -> WeatherError:
    """Build the error for a region that no place of the name lies in."""
    listed = f" Places with that name: {describe(exc.candidates)}." if exc.candidates else ""
    return WeatherError(
        "region_not_found",
        f"Open-Meteo has no place '{exc.request}' in '{exc.hint}'.{listed}",
        retryable=False,
        next_action=(
            "Do not guess. Tell the user that no such place was found in that region, and "
            "ask which place they mean. Or call weather again without the region."
        ),
    )


async def _resolve_named(
    client: httpx.AsyncClient,
    location: str,
    region: str | None,
    coordinates: tuple[float, float] | None,
    *,
    trace_id: str,
) -> _Resolved:
    """Decide which place a name means (FRE-1940), with the coordinates as one more witness.

    Args:
        client: The guarded client.
        location: The place name, with an optional qualifier.
        region: The region hint, or ``None``.
        coordinates: The model's coordinates when it gave both.
        trace_id: Trace id for logging.

    Returns:
        The place for the forecast. With coordinates, a name that cannot be looked up or checked
        gives the coordinates, with a note.

    Raises:
        WeatherError: ``unknown_location``, ``ambiguous_location``, ``region_not_found``, or an
            Open-Meteo failure (only without coordinates).
    """

    async def fetch(name: str, count: int, language: str | None = None) -> list[object]:
        return await _geocode(client, _geocode_url(name, count, language), trace_id=trace_id)

    try:
        res = await lookup_place(
            location,
            fetch,
            region=region,
            coordinates=coordinates,
            turn_position=_turn_position(),
        )
    except AmbiguousPlaceError as exc:
        raise _ambiguous(exc) from exc
    except RegionNotFoundError as exc:
        raise _region_missing(exc) from exc
    except PlaceNotFoundError as exc:
        if coordinates is not None:
            return _unchecked(location, *coordinates)
        log.info("weather_unknown_location", trace_id=trace_id, location=location)
        raise WeatherError(
            "unknown_location",
            f"Open-Meteo found no place named '{location}'.",
            retryable=False,
            next_action=(
                "Call weather again with a bare city name (no region or country "
                "words), or with latitude and longitude."
            ),
        ) from exc
    except WeatherError, httpx.HTTPError, EgressBlockedError:
        if coordinates is None:
            raise
        log.warning("weather_place_check_failed", trace_id=trace_id)
        return _unchecked(location, *coordinates)
    return _from_resolution(res)


def _resolve_coordinates(lat: float, lon: float) -> _Resolved:
    """Resolve coordinates that came without a name (FRE-1940).

    The result names a town only when the coordinates are the position that this turn carried
    and that position has a town.

    Args:
        lat: The model's latitude.
        lon: The model's longitude.

    Returns:
        The place for the forecast request.
    """
    turn = current_turn_place.get()
    if (
        turn is not None
        and turn.town
        and turn.latitude is not None
        and turn.longitude is not None
        and haversine_km(lat, lon, turn.latitude, turn.longitude) <= _SAME_POSITION_KM
    ):
        town = ", ".join(p for p in (turn.town, turn.country) if p)
        if turn.town_distance_km is not None:
            # A nearest-town name, not the commune that holds the position.
            return _Resolved(
                lat,
                lon,
                {
                    "nearest_town": turn.town,
                    "country": turn.country,
                    "latitude": lat,
                    "longitude": lon,
                },
                f"near {town} ({lat:g}, {lon:g})",
                "turn_position",
            )
        return _Resolved(
            lat,
            lon,
            {"name": turn.town, "country": turn.country, "latitude": lat, "longitude": lon},
            f"{town} ({lat:g}, {lon:g})",
            "turn_position",
        )
    return _Resolved(
        lat,
        lon,
        {"latitude": lat, "longitude": lon},
        f"coordinates {lat:g}, {lon:g} (place name not known)",
        "coordinates",
        "This tool does not know the place name of these coordinates. The forecast is for the "
        "coordinates. Name a place only if another tool of this turn returned its name.",
    )


async def weather_executor(
    location: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    days: int | None = None,
    region: str | None = None,
    hourly: bool = False,
    *,
    ctx: TraceContext,
) -> dict[str, object]:
    """Fetch a forecast from Open-Meteo for a place name or coordinates.

    A name is looked up with :func:`personal_agent.geo.geocoding.lookup_place` (FRE-1940): the
    qualifier and ``region`` filter the candidates, coordinates that the model gave are a
    witness, and the position of the turn is the weakest source.

    Args:
        location: Place name to geocode, with an optional qualifier ("Paris, Texas").
        latitude: Latitude in degrees.
        longitude: Longitude in degrees.
        days: Forecast days, clamped to 1-7 (default 3, or 1 with ``hourly``).
        region: Region, state or country that the conversation made clear. It filters the
            candidates of ``location``.
        hourly: Also return one line per hour. The default answer has the present weather and
            one line per day only.
        ctx: Trace context for logging.

    Returns:
        Dict with ``url`` (the forecast request, citable), ``location`` (a ``name`` only when
        the place is named), ``matched_by`` (how the place was decided: ``name``, ``region``,
        ``population``, ``nearest``, ``coordinates``, ``turn_position`` or ``name_unmatched``),
        ``timezone``, ``days`` and ``text`` (the present weather and one line per day, plus one
        line per hour with ``hourly``; local time, with units). ``note`` is present when a choice among several places, a correction or a
        caveat needs saying.

    Raises:
        WeatherError: No location and no coordinates, invalid coordinates, an unknown place,
            a name that several places bear (``ambiguous_location``), a region that holds no
            such place (``region_not_found``), or an Open-Meteo failure (timeout, HTTP error, connection, blocked, bad body).
    """
    trace_id = ctx.trace_id
    location = (location or "").strip()
    region = (region or "").strip() or None
    hourly = bool(hourly)
    default_days = _DEFAULT_HOURLY_DAYS if hourly else _DEFAULT_DAYS
    forecast_days = max(1, min(default_days if days is None else int(days), _MAX_DAYS))

    if latitude is None and longitude is None and not location:
        raise WeatherError(
            "missing_location",
            "Give a location name, or both latitude and longitude.",
            retryable=True,
            next_action='Call weather again with location, e.g. weather(location="Lyon").',
        )
    if (latitude is None) != (longitude is None) and not location:
        raise WeatherError(
            "invalid_coordinates",
            "latitude and longitude must be given together.",
            retryable=True,
            next_action="Call weather again with both coordinates, or with a location name.",
        )

    log.info(
        "weather_started",
        trace_id=trace_id,
        location=location or None,
        region=region,
        has_coordinates=latitude is not None or longitude is not None,
        days=forecast_days,
        hourly=hourly,
    )

    url = GEOCODING_URL if location else FORECAST_URL  # only for the log: no query
    try:
        async with create_guarded_http_client(timeout=settings.weather_timeout_seconds) as client:
            if latitude is not None and longitude is not None:
                lat = _coordinate(latitude, "latitude", 90)
                lon = _coordinate(longitude, "longitude", 180)
                if location:
                    resolved = await _resolve_named(
                        client, location, region, (lat, lon), trace_id=trace_id
                    )
                    log.info(
                        "weather_place_checked",
                        trace_id=trace_id,
                        matched_by=resolved.matched_by,
                        corrected=resolved.lat != lat or resolved.lon != lon,
                        unchecked="name" not in resolved.place,
                    )
                else:
                    resolved = _resolve_coordinates(lat, lon)
            else:
                resolved = await _resolve_named(client, location, region, None, trace_id=trace_id)
                log.info(
                    "weather_place_resolved", trace_id=trace_id, matched_by=resolved.matched_by
                )

            url = str(
                httpx.URL(
                    FORECAST_URL,
                    params={
                        "latitude": resolved.lat,
                        "longitude": resolved.lon,
                        "current": ",".join(_CURRENT_FIELDS),
                        **({"hourly": ",".join(_HOURLY_FIELDS)} if hourly else {}),
                        "daily": ",".join(_DAILY_FIELDS),
                        "timezone": "auto",
                        "forecast_days": forecast_days,
                    },
                )
            )
            data = await _get_json(client, url, trace_id=trace_id)
    except WeatherError:
        raise
    except EgressBlockedError as exc:
        log.warning("weather_blocked", trace_id=trace_id, url=_endpoint(url), reason=exc.reason)
        raise WeatherError(
            "blocked_by_domain_guard",
            f"Open-Meteo is blocked by the domain guard [{exc.reason}].",
            retryable=False,
            next_action="Do not retry. Tell the user the forecast service is blocked.",
        ) from exc
    except httpx.ConnectError as exc:
        log.error("weather_connect_failed", trace_id=trace_id, url=_endpoint(url))
        raise WeatherError(
            "connect_failed",
            "Cannot connect to Open-Meteo.",
            retryable=True,
            next_action=_RETRY_LATER,
        ) from exc
    except httpx.TimeoutException as exc:
        log.error("weather_timeout", trace_id=trace_id, url=_endpoint(url))
        raise WeatherError(
            "upstream_timeout",
            f"Open-Meteo did not answer within {settings.weather_timeout_seconds}s.",
            retryable=True,
            next_action=_RETRY_LATER,
        ) from exc
    except Exception as exc:
        log.error(
            "weather_failed", trace_id=trace_id, url=_endpoint(url), error=str(exc), exc_info=True
        )
        raise WeatherError(
            "weather_failed",
            f"The forecast request failed: {type(exc).__name__}: {exc}",
            retryable=False,
            next_action="Tell the user the forecast is unavailable.",
        ) from exc

    text = format_forecast(data, resolved.label, resolved.note, hourly=hourly)
    log.info(
        "weather_completed",
        trace_id=trace_id,
        url=_endpoint(url),
        timezone=data.get("timezone"),
        days=forecast_days,
        char_count=len(text),
    )
    result: dict[str, object] = {
        "url": url,
        "location": resolved.place,
        "matched_by": resolved.matched_by,
        "timezone": data.get("timezone"),
        "days": forecast_days,
        "text": text,
    }
    if resolved.note:
        result["note"] = resolved.note
    return result
