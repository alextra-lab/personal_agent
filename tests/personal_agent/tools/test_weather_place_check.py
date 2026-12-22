"""FRE-1940: ``weather`` checks the coordinates of the model against the name of the place.

A model that passes a name and coordinates can pass coordinates from memory, tens of km from the
town. The tool geocodes the name, keeps coordinates that agree with a candidate, and otherwise
forecasts the named place and says so. Coordinates alone carry no town name, except the stored
position of the turn.

Open-Meteo goes through ``httpx.MockTransport``. No test reaches the network. The towns are
large, well-known cities.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from personal_agent.geo.turn_place import TurnPlace
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import weather as weather_module
from personal_agent.tools.weather import weather_executor, weather_tool

_FIXTURES = Path(__file__).parent / "fixtures" / "weather"
_FORECAST = json.loads((_FIXTURES / "forecast_lyon_2026_11_11.json").read_text())
_CTX = TraceContext.new_trace()

# Lyon, and a point about 70 km north of it (open country, no town of that name).
_LYON = (45.74906, 4.84789)
_LYON_70_KM_NORTH = (46.38, 4.85)

# "Springfield" matches several towns. The geocoder lists Illinois first.
_SPRINGFIELD_IL = {
    "name": "Springfield",
    "latitude": 39.80172,
    "longitude": -89.64371,
    "country": "United States",
    "admin1": "Illinois",
}
_SPRINGFIELD_MO = {
    "name": "Springfield",
    "latitude": 37.21533,
    "longitude": -93.29825,
    "country": "United States",
    "admin1": "Missouri",
}
_LYON_HIT = {
    "name": "Lyon",
    "latitude": _LYON[0],
    "longitude": _LYON[1],
    "country": "France",
    "admin1": "Auvergne-Rhone-Alpes",
}

Handler = Callable[[httpx.Request], httpx.Response]


def _install(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.Request]:
    """Route the tool's HTTP client through ``handler`` and record each request."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(recording), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(weather_module, "create_guarded_http_client", factory)
    return seen


def _service(geocode: Callable[[httpx.Request], httpx.Response]) -> Handler:
    """Return a handler: ``geocode`` for the geocoding host, the Lyon forecast otherwise."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "geocoding-api.open-meteo.com":
            return geocode(request)
        return httpx.Response(200, json=_FORECAST)

    return handler


def _hits(*hits: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(200, json={"results": list(hits)})


def _forecast_at(seen: list[httpx.Request]) -> tuple[float, float]:
    forecast = [r for r in seen if r.url.host == "api.open-meteo.com"]
    assert len(forecast) == 1
    return float(forecast[0].url.params["latitude"]), float(forecast[0].url.params["longitude"])


def _place(out: dict[str, object]) -> dict[str, object]:
    place = out["location"]
    assert isinstance(place, dict)
    return place


@pytest.fixture
def turn_place(monkeypatch: pytest.MonkeyPatch) -> Callable[[TurnPlace | None], None]:
    """Return a setter for the place of the turn. The tool reads it through its module."""

    def _set(place: TurnPlace | None) -> None:
        monkeypatch.setattr(
            weather_module, "current_turn_place", SimpleNamespace(get=lambda: place)
        )

    return _set


# ── Criterion 1: a name with coordinates far from it ─────────────────────────


@pytest.mark.asyncio
async def test_coordinates_70_km_from_the_named_town_give_the_forecast_of_the_town(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The forecast request is for the geocoded town, and the result states the correction."""
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(
        location="Lyon", latitude=_LYON_70_KM_NORTH[0], longitude=_LYON_70_KM_NORTH[1], ctx=_CTX
    )

    assert _forecast_at(seen) == pytest.approx(_LYON, abs=1e-4)
    assert _place(out)["name"] == "Lyon"
    assert _place(out)["latitude"] == pytest.approx(_LYON[0], abs=1e-4)
    note = str(out["note"])
    assert "Lyon" in note
    assert "70 km" in note
    assert "46.38" in note
    assert "Weather for Lyon" in str(out["text"])
    assert "46.38" not in str(out["text"]).splitlines()[0]
    # The url is still the forecast request, and it carries the corrected position.
    assert out["url"] == str(seen[-1].url)
    assert out["url"].startswith(weather_module.FORECAST_URL)


@pytest.mark.asyncio
async def test_the_geocoding_call_asks_for_several_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name can match several towns, so the check asks for more than the first hit."""
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    await weather_executor(location="Lyon", latitude=45.75, longitude=4.85, ctx=_CTX)
    assert seen[0].url.params["count"] == "100"


# ── Ambiguity: the right candidate is not always the first ───────────────────


@pytest.mark.asyncio
async def test_coordinates_near_a_later_candidate_keep_that_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Within 25 km of a candidate that is not the first hit: that one is the place."""
    seen = _install(monkeypatch, _service(_hits(_SPRINGFIELD_IL, _SPRINGFIELD_MO)))
    lat, lon = 37.30, -93.20  # about 12 km from the Missouri town, far from the Illinois one
    out = await weather_executor(location="Springfield", latitude=lat, longitude=lon, ctx=_CTX)

    assert _forecast_at(seen) == pytest.approx((lat, lon))
    assert _place(out)["admin1"] == "Missouri"
    assert "note" not in out
    assert "Missouri" in str(out["text"]).splitlines()[0]
    assert "Illinois" not in str(out["text"])


@pytest.mark.asyncio
async def test_the_nearest_agreeing_candidate_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two candidates inside 25 km: the nearer one names the place."""
    near_far = {**_SPRINGFIELD_IL, "latitude": 39.95, "longitude": -89.64, "admin1": "Far"}
    near_close = {**_SPRINGFIELD_IL, "latitude": 39.81, "longitude": -89.64, "admin1": "Close"}
    _install(monkeypatch, _service(_hits(near_far, near_close)))
    out = await weather_executor(location="Springfield", latitude=39.80, longitude=-89.64, ctx=_CTX)
    assert _place(out)["admin1"] == "Close"


@pytest.mark.asyncio
async def test_coordinates_far_from_every_candidate_give_the_first_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No candidate within 25 km: the geocoder's first hit, and a note."""
    seen = _install(monkeypatch, _service(_hits(_SPRINGFIELD_IL, _SPRINGFIELD_MO)))
    out = await weather_executor(location="Springfield", latitude=48.85, longitude=2.35, ctx=_CTX)

    assert _forecast_at(seen) == pytest.approx(
        (_SPRINGFIELD_IL["latitude"], _SPRINGFIELD_IL["longitude"]), abs=1e-4
    )
    assert _place(out)["admin1"] == "Illinois"
    assert "Springfield" in str(out["note"])


@pytest.mark.asyncio
async def test_a_distance_just_inside_25_km_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    """24 km north of Lyon is inside the limit; 26 km is outside."""
    # One degree of latitude is about 111.2 km.
    inside = (_LYON[0] + 24 / 111.2, _LYON[1])
    outside = (_LYON[0] + 26 / 111.2, _LYON[1])

    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out_in = await weather_executor(
        location="Lyon", latitude=inside[0], longitude=inside[1], ctx=_CTX
    )
    assert "note" not in out_in
    assert _forecast_at(seen) == pytest.approx(inside)

    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out_out = await weather_executor(
        location="Lyon", latitude=outside[0], longitude=outside[1], ctx=_CTX
    )
    assert "note" in out_out
    assert _forecast_at(seen) == pytest.approx(_LYON, abs=1e-4)


# ── A failed check must not fail a call that works today ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "geocode",
    [
        pytest.param(lambda _r: httpx.Response(503, json={"reason": "down"}), id="http_503"),
        pytest.param(lambda _r: httpx.Response(200, json={"generationtime_ms": 0.1}), id="no_hit"),
        pytest.param(lambda _r: httpx.Response(200, text="not json"), id="bad_body"),
        pytest.param(
            lambda _r: httpx.Response(200, json={"results": [{"name": "X"}]}), id="no_pos"
        ),
    ],
)
async def test_a_failed_geocoding_keeps_the_coordinates_and_says_so(
    monkeypatch: pytest.MonkeyPatch, geocode: Callable[[httpx.Request], httpx.Response]
) -> None:
    """Both given, geocoding fails: the forecast is for the coordinates, with a note."""
    seen = _install(monkeypatch, _service(geocode))
    out = await weather_executor(location="Lyon", latitude=45.75, longitude=4.85, ctx=_CTX)

    assert _forecast_at(seen) == pytest.approx((45.75, 4.85))
    assert "could not be checked" in str(out["note"])
    assert "name" not in _place(out)


@pytest.mark.asyncio
async def test_a_geocoding_timeout_keeps_the_coordinates_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A geocoding timeout keeps the coordinates and says so."""

    def geocode(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    seen = _install(monkeypatch, _service(geocode))
    out = await weather_executor(location="Lyon", latitude=45.75, longitude=4.85, ctx=_CTX)
    assert _forecast_at(seen) == pytest.approx((45.75, 4.85))
    assert "could not be checked" in str(out["note"])


@pytest.mark.asyncio
async def test_invalid_coordinates_with_a_name_still_fail_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid coordinates with a name still fail as before."""
    from personal_agent.tools.weather import WeatherError

    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    with pytest.raises(WeatherError) as info:
        await weather_executor(location="Lyon", latitude=95, longitude=4.85, ctx=_CTX)
    assert info.value.code == "invalid_coordinates"


# ── Criterion 2: coordinates alone ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_coordinates_alone_carry_no_town_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """No name in the result, and the result says that the name is not known."""
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)

    assert len(seen) == 1  # no geocoding call
    assert "name" not in _place(out)
    assert "does not know" in str(out["note"])
    first_line = str(out["text"]).splitlines()[0]
    assert "45.75" in first_line
    assert "not known" in first_line


@pytest.mark.asyncio
async def test_coordinates_alone_differing_from_the_stored_position_carry_no_name(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The turn has a stored position with a town. Other coordinates do not borrow its name."""
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.75, longitude=4.85))
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=46.38, longitude=4.85, ctx=_CTX)

    assert "name" not in _place(out)
    assert "does not know" in str(out["note"])


@pytest.mark.asyncio
async def test_coordinates_equal_to_the_stored_position_use_its_town(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """Coordinates equal to the stored position use its town."""
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.75, longitude=4.85))
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)

    assert len(seen) == 1
    assert _place(out)["name"] == "Lyon"
    assert _place(out)["country"] == "France"
    assert "note" not in out
    assert "Weather for Lyon" in str(out["text"]).splitlines()[0]


@pytest.mark.asyncio
async def test_a_stored_position_that_the_model_rounded_still_matches(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The model may cut the digits. A difference under 1 km is the same position."""
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.7491, longitude=4.8479))
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)
    assert _place(out)["name"] == "Lyon"


@pytest.mark.asyncio
async def test_a_turn_without_a_position_gives_coordinates_alone_the_coordinates_forecast(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """Place: unknown. The model calls get_location, then weather with its coordinates only."""
    turn_place(TurnPlace())
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)

    assert len(seen) == 1
    assert _forecast_at(seen) == pytest.approx((45.75, 4.85))
    assert "name" not in _place(out)
    assert "another tool of this turn" in str(out["note"])


@pytest.mark.asyncio
async def test_a_stored_position_1_5_km_away_still_matches(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """A position that moved under 1 km keeps its stored coordinates: the two can differ."""
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.75, longitude=4.85))
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75 + 1.5 / 111.2, longitude=4.85, ctx=_CTX)
    assert _place(out)["name"] == "Lyon"


@pytest.mark.asyncio
async def test_a_stored_position_without_a_town_gives_no_name(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """A stored position without a town gives no name."""
    turn_place(TurnPlace(latitude=45.75, longitude=4.85))
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)
    assert "name" not in _place(out)
    assert "does not know" in str(out["note"])


@pytest.mark.asyncio
async def test_a_stored_town_from_a_table_is_called_near(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """A nearest-town name (``town_distance_km``) is not the commune: the text says near."""
    turn_place(
        TurnPlace(
            town="Lyon", country="France", town_distance_km=4.0, latitude=45.75, longitude=4.85
        )
    )
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)
    assert "near Lyon" in str(out["text"]).splitlines()[0]


# ── Criterion 3: the plain paths are unchanged ───────────────────────────────


@pytest.mark.asyncio
async def test_a_name_alone_geocodes_once_with_one_hit_and_adds_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name alone geocodes once with one hit and adds no note."""
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    out = await weather_executor(location="Lyon", ctx=_CTX)

    assert seen[0].url.params["count"] == "1"
    assert _forecast_at(seen) == pytest.approx(_LYON, abs=1e-4)
    assert "note" not in out
    assert _place(out)["name"] == "Lyon"


@pytest.mark.asyncio
async def test_get_location_then_its_coordinates_still_work(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The model reads get_location, then passes its coordinates (and town) to weather."""
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.75, longitude=4.85))
    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))

    only_coordinates = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)
    assert _forecast_at(seen) == pytest.approx((45.75, 4.85))
    assert _place(only_coordinates)["name"] == "Lyon"

    seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
    with_town = await weather_executor(location="Lyon", latitude=45.75, longitude=4.85, ctx=_CTX)
    assert _forecast_at(seen) == pytest.approx((45.75, 4.85))
    assert "note" not in with_town
    assert _place(with_town)["name"] == "Lyon"


@pytest.mark.asyncio
async def test_the_url_stays_the_forecast_request_on_every_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grounding cites ``url``. It is the forecast request, whatever the check did."""
    from personal_agent.grounding.source_registry import url_entries

    cases = [
        {"location": "Lyon"},
        {"location": "Lyon", "latitude": 46.38, "longitude": 4.85},
        {"location": "Lyon", "latitude": 45.75, "longitude": 4.85},
        {"latitude": 45.75, "longitude": 4.85},
    ]
    for args in cases:
        seen = _install(monkeypatch, _service(_hits(_LYON_HIT)))
        out = await weather_executor(ctx=_CTX, **args)  # type: ignore[arg-type]
        assert out["url"] == str(seen[-1].url)
        assert [e["url"] for e in url_entries(json.loads(json.dumps(out)))] == [out["url"]]


# ── The description tells the model what to pass ─────────────────────────────


def test_the_description_says_to_pass_the_name_and_never_coordinates_from_memory() -> None:
    """The description says to pass the name and never coordinates from memory."""
    text = weather_tool.description
    assert "named" in text
    assert "only when a tool returned them" in text
    # A turn may not hold the location tool (DEGRADED mode), so the text names no other tool.
    assert "get_location" not in text
    assert "memory" in text
    assert "they win" not in text
    assert "latitude=48.85" not in text


@pytest.mark.asyncio
async def test_the_check_logs_the_outcome_and_no_position(monkeypatch: pytest.MonkeyPatch) -> None:
    """Coordinates are private (FRE-230): the check's own log record holds no position."""
    records: list[tuple[str, dict[str, object]]] = []

    class _Recorder:
        def info(self, event: str, **fields: object) -> None:
            records.append((event, fields))

        warning = error = info

    monkeypatch.setattr(weather_module, "log", _Recorder())
    _install(monkeypatch, _service(_hits(_LYON_HIT)))
    await weather_executor(
        location="Lyon", latitude=_LYON_70_KM_NORTH[0], longitude=_LYON_70_KM_NORTH[1], ctx=_CTX
    )

    (fields,) = [f for event, f in records if event == "weather_place_checked"]
    assert fields["corrected"] is True
    assert fields["unchecked"] is False
    assert not {"latitude", "longitude", "lat", "lon"} & set(fields)
