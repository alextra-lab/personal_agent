"""FRE-1962: ``weather`` answers short by default, and "Frankfurt" is Frankfurt am Main.

A question about the weather now cost about 4,300 tokens, of which the 72 hourly lines were 80 %.
The default answer is now the present weather, one line per day, the source and the place. The
model asks for hourly lines with ``hourly=true``. The recorded answers are Open-Meteo responses
for a public place (see ``fixtures/weather/README.md``). No test reaches the network.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import weather as weather_module
from personal_agent.tools.contract import render_content
from personal_agent.tools.weather import WeatherError, weather_executor, weather_tool

_HERE = Path(__file__).parent
_FORECAST = json.loads((_HERE / "fixtures/weather/forecast_frankfurt_2026_12_23.json").read_text())
_GEOCODING = _HERE.parent / "geo" / "fixtures" / "geocoding"
_CTX = TraceContext.new_trace()

# Measured with the Qwen tokenizer of the local model on the recorded forecast (2026-12-23):
# before the change 7,634 characters, 4,193 tokens (1.82 characters per token); after it 1,579
# characters, 589 tokens (2.68 characters per token, more prose). A limit in characters stands
# for 800 tokens at the ratio of the short answer, so the test needs no tokenizer.
_BEFORE_CHARS = 7_634
_CHARS_FOR_800_TOKENS = 2_100
_BEFORE_DEFINITION_CHARS = 2_215

Handler = Callable[[httpx.Request], httpx.Response]


def _install(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Serve the recorded "Frankfurt" answers, in English and in German, and the forecast."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "geocoding-api.open-meteo.com":
            name = "frankfurt_de" if request.url.params.get("language") == "de" else "frankfurt"
            return httpx.Response(200, content=(_GEOCODING / f"{name}.json").read_bytes())
        return httpx.Response(200, json=_FORECAST)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(weather_module, "create_guarded_http_client", factory)
    return seen


def _forecast_request(seen: list[httpx.Request]) -> httpx.Request:
    (request,) = [r for r in seen if r.url.host == "api.open-meteo.com"]
    return request


def _content(out: dict[str, object]) -> str:
    """The text that the model reads, as a turn builds it."""
    return render_content(
        output=out, error_detail=None, max_result_tokens=weather_tool.max_result_tokens
    )


# ── AC-1: the default answer is short ────────────────────────────────────────


def test_the_tool_has_an_hourly_parameter() -> None:
    """The model asks for hourly lines with a parameter."""
    params = {p.name: p for p in weather_tool.parameters}
    assert params["hourly"].type == "boolean"
    assert params["hourly"].required is False


@pytest.mark.asyncio
async def test_the_default_answer_has_no_hourly_lines_and_asks_none_from_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-1: no ``Hourly:`` block, no hourly request, the present weather and one line a day."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", ctx=_CTX)
    text = str(out["text"])

    assert "hourly" not in _forecast_request(seen).url.params
    assert "Hourly" not in text
    assert "Current (2026-12-23 10:00): 5.1°C" in text
    assert [ln for ln in text.splitlines() if ln.startswith("2026-12-2")].__len__() == 3
    assert "Source: Open-Meteo." in text
    assert out["days"] == 3


@pytest.mark.asyncio
async def test_the_default_answer_costs_under_800_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-1: the answer that the model reads is under 800 tokens, not 4,300."""
    _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", ctx=_CTX)
    chars = len(_content(out))
    assert chars <= _CHARS_FOR_800_TOKENS, chars
    assert chars < _BEFORE_CHARS / 4


@pytest.mark.asyncio
async def test_the_default_answer_keeps_what_the_citation_and_the_place_need(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The citable url, the place, how it was decided and the note stay in the short answer."""
    _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", ctx=_CTX)

    assert str(out["url"]).startswith("https://api.open-meteo.com/v1/forecast?")
    assert out["matched_by"] == "population"
    assert isinstance(out["location"], dict) and out["location"]["name"] == "Frankfurt am Main"
    assert "note" in out


# ── AC-2: hourly values on request ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_hourly_true_gives_one_line_per_hour_for_one_day_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-2: ``hourly=true`` asks for the hourly fields and writes one line per hour."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", hourly=True, ctx=_CTX)
    request = _forecast_request(seen)
    text = str(out["text"])

    assert set(request.url.params["hourly"].split(",")) == {
        "temperature_2m",
        "precipitation",
        "precipitation_probability",
        "wind_speed_10m",
        "weather_code",
    }
    assert request.url.params["forecast_days"] == "1"
    assert out["days"] == 1
    assert "Hourly:" in text
    for stamp in _FORECAST["hourly"]["time"]:
        local = stamp.replace("T", " ")
        assert sum(ln.startswith(local) for ln in text.splitlines()) == 1, local


@pytest.mark.asyncio
async def test_hourly_with_days_keeps_the_days_the_model_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``days`` is not overridden."""
    seen = _install(monkeypatch)
    await weather_executor(location="Frankfurt", hourly=True, days=2, ctx=_CTX)
    assert _forecast_request(seen).url.params["forecast_days"] == "2"


# ── AC-3: the place ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_frankfurt_is_frankfurt_am_main_and_the_note_names_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-3: the forecast is for Frankfurt am Main, and the answer names the other places."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", ctx=_CTX)

    place = out["location"]
    assert isinstance(place, dict)
    assert (place["name"], place["admin1"]) == ("Frankfurt am Main", "Hesse")
    assert float(_forecast_request(seen).url.params["latitude"]) == pytest.approx(50.11552)
    note = str(out["note"])
    assert "Frankfurt (Oder)" in note
    assert "Frankfurt, Bavaria" in note
    assert "Frankfurt am Main" in str(out["text"]).splitlines()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("region", ["Hesse", "Hessen"])
async def test_frankfurt_with_the_region_in_english_or_german(
    monkeypatch: pytest.MonkeyPatch, region: str
) -> None:
    """AC-3: the region as the geocoder writes it, and the local name, both work."""
    seen = _install(monkeypatch)
    out = await weather_executor(location="Frankfurt", region=region, ctx=_CTX)

    place = out["location"]
    assert isinstance(place, dict) and place["name"] == "Frankfurt am Main"
    languages = [
        r.url.params.get("language") for r in seen if r.url.host == "geocoding-api.open-meteo.com"
    ]
    assert languages == ([None] if region == "Hesse" else [None, "de"])


@pytest.mark.asyncio
async def test_a_region_that_exists_nowhere_still_ends_in_the_error_that_lists_the_places(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-4: no wrong place without a word about it: a region that fits no place is an error."""
    _install(monkeypatch)
    with pytest.raises(WeatherError) as info:
        await weather_executor(location="Frankfurt", region="Bretagne", ctx=_CTX)
    assert info.value.code == "region_not_found"
    assert "Frankfurt am Main" in info.value.message


# ── AC-5: the tool text is not longer ────────────────────────────────────────


def test_the_definition_is_not_longer_than_before() -> None:
    """AC-5: the definition as the model gets it was 2,215 characters (FRE-1944 measure)."""
    from personal_agent.tools import get_default_registry

    registry = get_default_registry()
    (definition,) = [
        t for t in registry.get_tool_definitions_for_llm() if t["function"]["name"] == "weather"
    ]
    assert len(json.dumps(definition, ensure_ascii=False)) <= _BEFORE_DEFINITION_CHARS
