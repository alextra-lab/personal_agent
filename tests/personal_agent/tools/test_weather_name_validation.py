"""FRE-1940 part 2: ``weather`` validates a name through ``geo.geocoding.lookup_place``.

The geocoder answers are the recorded Open-Meteo responses of
``tests/personal_agent/geo/fixtures/geocoding``. The forecast is the Lyon fixture. No test reaches
the network. The names are well-known cities.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from personal_agent.geo.geocoding import normalize_name
from personal_agent.geo.turn_place import TurnPlace
from personal_agent.grounding.source_registry import url_entries
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import weather as weather_module
from personal_agent.tools.weather import WeatherError, weather_executor, weather_tool

_HERE = Path(__file__).parent
_GEO = _HERE.parent / "geo" / "fixtures" / "geocoding"
_FORECAST = json.loads(
    (_HERE / "fixtures" / "weather" / "forecast_lyon_2026_11_11.json").read_text()
)
_CTX = TraceContext.new_trace()

_RECORDED = {
    "springfield": "springfield",
    "paris": "paris",
    "london": "london",
    "portland": "portland",
    "valencia": "valencia",
    "munich": "munich",
    "koln": "koeln",
    "washington": "washington",
    "washington d c": "washington_dc",
    "roma": "roma",
    "rome": "rome",
}
_SPRINGFIELD_IL = (39.80, -89.64)


def _install(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Serve the recorded geocoding answers and the Lyon forecast. Record each request."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "geocoding-api.open-meteo.com":
            key = normalize_name(request.url.params["name"])
            if key not in _RECORDED:
                return httpx.Response(200, json={"generationtime_ms": 0.1})
            return httpx.Response(200, text=(_GEO / f"{_RECORDED[key]}.json").read_text())
        return httpx.Response(200, json=_FORECAST)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(weather_module, "create_guarded_http_client", factory)
    return seen


def _forecasts(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in seen if r.url.host == "api.open-meteo.com"]


def _geocodes(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in seen if r.url.host == "geocoding-api.open-meteo.com"]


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


# ── Criterion 7: a well-known city by name alone answers at once ─────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "admin1"),
    [("Paris", "Île-de-France Region"), ("London", "England"), ("Portland", "Oregon")],
)
async def test_a_well_known_city_answers_in_one_call_with_no_question(
    monkeypatch: pytest.MonkeyPatch, name: str, admin1: str
) -> None:
    """One geocoding call and one forecast. The result names the place and says why."""
    seen = _install(monkeypatch)
    out = await weather_executor(location=name, ctx=_CTX)

    assert len(_geocodes(seen)) == 1
    assert len(_forecasts(seen)) == 1
    assert _place(out)["admin1"] == admin1
    assert out["matched_by"] == "population"
    assert "Several places are named" in str(out["note"])
    assert admin1 in str(out["text"]).splitlines()[0]  # the header shows town, region, country


@pytest.mark.asyncio
async def test_the_url_is_still_the_forecast_request_after_a_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grounding cites ``url``: the forecast request, with the chosen place."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Paris", ctx=_CTX)

    assert out["url"] == str(_forecasts(seen)[0].url)
    assert float(_forecasts(seen)[0].url.params["latitude"]) == pytest.approx(48.85, abs=0.1)
    assert [e["url"] for e in url_entries(json.loads(json.dumps(out)))] == [out["url"]]


# ── Criterion 5: no decision: a list, no forecast ────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Springfield", "Valencia", "Roma"])
async def test_an_ambiguous_name_is_an_error_with_a_short_list_and_no_forecast(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The ToolError contract (ADR-0156 D6): a code, a message with the list, a next action."""
    seen = _install(monkeypatch)
    with pytest.raises(WeatherError) as info:
        await weather_executor(location=name, ctx=_CTX)

    error = info.value
    assert error.code == "ambiguous_location"
    assert error.retryable is False
    assert error.message.count(") ") <= 5  # at most 5 entries
    assert "1) " in error.message
    assert "ask the user" in error.next_action.lower()
    assert f'location="{name}"' in error.next_action
    assert 'region="' in error.next_action
    assert not _forecasts(seen)
    assert error.code in weather_tool.error_codes


@pytest.mark.asyncio
async def test_the_ambiguous_error_reaches_the_model_as_a_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the execution layer the error is a ToolResult with its code and next action."""
    from personal_agent.brainstem.mode_manager import ModeManager
    from personal_agent.config.governance_loader import load_governance_config
    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import ToolExecutionLayer
    from personal_agent.tools.registry import ToolRegistry

    _install(monkeypatch)
    reg = ToolRegistry()
    reg.register(weather_tool, weather_module.weather_executor)
    gov = load_governance_config()
    mode_mgr = ModeManager(governance_config=gov)
    monkeypatch.setattr(mode_mgr, "get_current_mode", lambda: Mode.NORMAL)
    layer = ToolExecutionLayer(registry=reg, governance_config=gov, mode_manager=mode_mgr)

    result = await layer.execute_tool(
        "weather", {"location": "Springfield"}, TraceContext.new_trace()
    )

    assert result.success is False
    assert result.error_detail is not None
    assert result.error_detail.code == "ambiguous_location"
    assert "Missouri" in result.error_detail.message
    assert result.error_detail.next_action


# ── Qualifier and region ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "region"),
    [("Springfield, Illinois", None), ("Springfield", "Illinois"), ("Springfield", "IL, USA")],
)
async def test_a_qualifier_or_the_region_argument_gives_the_right_place(
    monkeypatch: pytest.MonkeyPatch, location: str, region: str | None
) -> None:
    """Criterion 5: the same name with a qualifier gives a forecast of that place."""
    seen = _install(monkeypatch)
    out = await weather_executor(location=location, region=region, ctx=_CTX)

    assert _place(out)["admin1"] == "Illinois"
    assert out["matched_by"] == "region"
    assert len(_forecasts(seen)) == 1
    assert float(_forecasts(seen)[0].url.params["latitude"]) == pytest.approx(39.8, abs=0.1)


@pytest.mark.asyncio
async def test_a_region_without_such_a_place_is_an_error_with_the_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hint never creates a place, and is never dropped without a word."""
    seen = _install(monkeypatch)
    with pytest.raises(WeatherError) as info:
        await weather_executor(location="Springfield", region="Hawaii", ctx=_CTX)

    assert info.value.code == "region_not_found"
    assert "Hawaii" in info.value.message
    assert "Missouri" in info.value.message
    assert not _forecasts(seen)


@pytest.mark.asyncio
async def test_a_qualified_name_that_the_geocoder_reads_itself_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that worked before keeps working: "Washington, D.C."."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Washington, D.C.", ctx=_CTX)

    assert _place(out)["name"] == "Washington D.C."
    assert len(_forecasts(seen)) == 1


# ── Region, coordinates and the position of the turn: precedence ─────────────


@pytest.mark.asyncio
async def test_the_name_with_its_region_wins_over_coordinates_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinates of the Missouri town, a request for Illinois: Illinois, and a note."""
    seen = _install(monkeypatch)
    out = await weather_executor(
        location="Springfield", region="Illinois", latitude=37.22, longitude=-93.30, ctx=_CTX
    )

    assert _place(out)["admin1"] == "Illinois"
    assert float(_forecasts(seen)[0].url.params["longitude"]) == pytest.approx(-89.64, abs=0.1)
    assert "not for those coordinates" in str(out["note"])


@pytest.mark.asyncio
async def test_the_region_wins_over_the_position_of_the_turn(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The region wins over the position of the turn."""
    turn_place(TurnPlace(latitude=_SPRINGFIELD_IL[0], longitude=_SPRINGFIELD_IL[1]))
    _install(monkeypatch)
    out = await weather_executor(location="Springfield", region="Missouri", ctx=_CTX)
    assert _place(out)["admin1"] == "Missouri"
    assert out["matched_by"] == "region"


@pytest.mark.asyncio
async def test_the_position_of_the_turn_decides_a_name_that_is_otherwise_ambiguous_and_says_so(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The position of the turn decides a name that is otherwise ambiguous and says so."""
    turn_place(TurnPlace(latitude=_SPRINGFIELD_IL[0], longitude=_SPRINGFIELD_IL[1]))
    _install(monkeypatch)
    out = await weather_executor(location="Springfield", ctx=_CTX)

    assert _place(out)["admin1"] == "Illinois"
    assert out["matched_by"] == "nearest"
    assert "position that this turn carried" in str(out["note"])


@pytest.mark.asyncio
async def test_the_position_of_the_turn_is_not_a_hint_for_a_place_that_is_named_clearly(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """A person often asks about another place: London stays London for a turn near Illinois."""
    turn_place(TurnPlace(latitude=_SPRINGFIELD_IL[0], longitude=_SPRINGFIELD_IL[1]))
    _install(monkeypatch)
    out = await weather_executor(location="London", ctx=_CTX)
    assert _place(out)["admin1"] == "England"


# ── Criterion 6: a name written differently ──────────────────────────────────


@pytest.mark.asyncio
async def test_a_name_in_another_language_gives_the_place_and_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name in another language gives the place and says which."""
    _install(monkeypatch)
    out = await weather_executor(location="Köln", ctx=_CTX)

    assert _place(out)["name"] == "Cologne"
    assert out["matched_by"] == "name_unmatched"
    assert "'Köln'" in str(out["note"])
    assert "Cologne" in str(out["text"]).splitlines()[0]


@pytest.mark.asyncio
async def test_a_name_with_no_candidate_is_still_an_unknown_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name with no candidate is still an unknown location."""
    _install(monkeypatch)
    with pytest.raises(WeatherError) as info:
        await weather_executor(location="Xyzzyplughville", ctx=_CTX)
    assert info.value.code == "unknown_location"


# ── matched_by on the other paths ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_matched_by_names_the_source_on_every_path(
    monkeypatch: pytest.MonkeyPatch, turn_place: Callable[[TurnPlace | None], None]
) -> None:
    """The answer and the log can tell how the place was decided."""
    _install(monkeypatch)
    assert (await weather_executor(location="Munich", ctx=_CTX))["matched_by"] == "population"
    assert (await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX))[
        "matched_by"
    ] == "coordinates"
    near = await weather_executor(
        location="Springfield", latitude=39.80, longitude=-89.64, ctx=_CTX
    )
    assert near["matched_by"] == "coordinates"
    turn_place(TurnPlace(town="Lyon", country="France", latitude=45.75, longitude=4.85))
    stored = await weather_executor(latitude=45.75, longitude=4.85, ctx=_CTX)
    assert stored["matched_by"] == "turn_position"


# ── Privacy: no coordinates in the log (FRE-230) ─────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, object]]] = []

    def info(self, event: str, **fields: object) -> None:
        self.records.append((event, fields))

    warning = error = info


def _assert_no_position(records: list[tuple[str, dict[str, object]]]) -> None:
    assert records
    for event, fields in records:
        assert not {"latitude", "longitude", "lat", "lon"} & set(fields), event
        for value in fields.values():
            text = str(value)
            assert "latitude=" not in text, event
            assert "longitude=" not in text, event


@pytest.mark.asyncio
async def test_no_log_record_holds_a_position_on_a_good_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No log record holds a position on a good call."""
    recorder = _Recorder()
    monkeypatch.setattr(weather_module, "log", recorder)
    _install(monkeypatch)
    await weather_executor(location="Paris", latitude=48.9, longitude=2.4, ctx=_CTX)
    await weather_executor(latitude=45.123, longitude=4.567, ctx=_CTX)

    _assert_no_position(recorder.records)
    started = [f for e, f in recorder.records if e == "weather_started"]
    assert [f["has_coordinates"] for f in started] == [True, True]
    assert any(e == "weather_completed" for e, _ in recorder.records)


@pytest.mark.asyncio
async def test_no_log_record_holds_a_position_when_the_forecast_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No log record holds a position when the forecast fails."""
    recorder = _Recorder()
    monkeypatch.setattr(weather_module, "log", recorder)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"reason": "down"})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(weather_module, "create_guarded_http_client", factory)
    with pytest.raises(WeatherError):
        await weather_executor(latitude=45.123, longitude=4.567, ctx=_CTX)

    assert any(e == "weather_http_error" for e, _ in recorder.records)
    _assert_no_position(recorder.records)


# ── The description ──────────────────────────────────────────────────────────


def test_the_description_and_the_region_parameter_tell_the_model_when_to_use_it() -> None:
    """The description and the region parameter tell the model when to use it."""
    text = weather_tool.description
    region = next(p for p in weather_tool.parameters if p.name == "region")
    assert region.required is False
    assert "never invent" in text
    assert "ask the user" in text
    assert "Paris, Texas" in text
