"""FRE-1962: "Frankfurt" is Frankfurt am Main, and a region in the local language works.

The geocoder lists "Frankfurt am Main" (650,000 inhabitants) under a name that is longer than the
request, and a locality named exactly "Frankfurt" in Bavaria without a population. A name match
that looked at the exact name only found the locality, and the region "Hesse" then matched
nothing. A name that starts with the request counts when the place is a settlement of a size.
The geocoder names regions in English by default ("Hesse"); the local name ("Hessen") is
one more request in the language of the country.

The answers are recorded Open-Meteo responses (``fixtures/geocoding``). No test reaches the
network. The names are well-known cities.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from personal_agent.geo.geocoding import (
    AmbiguousPlaceError,
    RegionNotFoundError,
    lookup_place,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "geocoding"


def _load(name: str) -> list[object]:
    return list(json.loads((_FIXTURES / f"{name}.json").read_text())["results"])


class _Fetch:
    """Serves one recorded answer for the name, and the German one for ``language="de"``."""

    def __init__(self, name: str, local: dict[str, str] | None = None) -> None:
        self._name = name
        self._local = local or {}
        self.calls: list[tuple[str, int, str | None]] = []

    async def __call__(self, name: str, count: int, language: str | None = None) -> object:
        self.calls.append((name, count, language))
        return _load(self._local[language] if language in self._local else self._name)


_FRANKFURT_LOCAL = {"de": "frankfurt_de"}


@pytest.mark.asyncio
async def test_frankfurt_alone_is_frankfurt_am_main_and_names_the_others() -> None:
    """The largest place wins, and the note names the other places of that name."""
    fetch = _Fetch("frankfurt")
    result = await lookup_place("Frankfurt", fetch)

    assert result.place.name == "Frankfurt am Main"
    assert result.place.admin1 == "Hesse"
    assert result.matched_by == "population"
    assert len(fetch.calls) == 1
    assert result.note is not None
    assert "Frankfurt (Oder), Brandenburg, Germany" in result.note
    assert "Frankfurt, Bavaria, Germany" in result.note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("region", "request_text"),
    [("Hesse", "Frankfurt"), ("Hessen", "Frankfurt"), (None, "Frankfurt, Hessen")],
)
async def test_frankfurt_with_the_region_in_english_or_in_german(
    region: str | None, request_text: str
) -> None:
    """AC-3: the region as the geocoder writes it, and the local name, both find Frankfurt am Main."""
    result = await lookup_place(request_text, _Fetch("frankfurt", _FRANKFURT_LOCAL), region=region)

    assert result.place.name == "Frankfurt am Main"
    assert result.place.admin1 == "Hesse"  # the label stays the English one the tool used before


@pytest.mark.asyncio
async def test_the_local_name_costs_a_second_request_only_when_the_english_one_fails() -> None:
    """One request for "Hesse"; a second, in German, for "Hessen"."""
    english = _Fetch("frankfurt", _FRANKFURT_LOCAL)
    await lookup_place("Frankfurt", english, region="Hesse")
    assert [c[2] for c in english.calls] == [None]

    local = _Fetch("frankfurt", _FRANKFURT_LOCAL)
    await lookup_place("Frankfurt", local, region="Hessen")
    assert [c[2] for c in local.calls] == [None, "de"]


@pytest.mark.asyncio
async def test_the_small_frankfurt_is_still_reachable_by_its_own_region() -> None:
    """A region that names the small place picks it: the larger one is not forced."""
    result = await lookup_place(
        "Frankfurt", _Fetch("frankfurt", _FRANKFURT_LOCAL), region="Bavaria"
    )
    assert (result.place.name, result.place.admin1) == ("Frankfurt", "Bavaria")


@pytest.mark.asyncio
async def test_a_region_that_exists_in_no_language_is_still_an_error() -> None:
    """The local-language request does not turn a wrong region into a guess."""
    with pytest.raises(RegionNotFoundError) as info:
        await lookup_place("Frankfurt", _Fetch("frankfurt", _FRANKFURT_LOCAL), region="Bretagne")
    assert "Frankfurt am Main" in {c.name for c in info.value.candidates}


# The choice for 20 more well-known towns that have a smaller namesake, with the recorded
# answers. ``before`` is what the lookup chose before this change (2026-12-23), by name alone.
_UNCHANGED = [
    ("Birmingham", "England"),
    ("Hamburg", "Free and Hanseatic City of Hamburg"),
    ("Berlin", "State of Berlin"),
    ("Manchester", "England"),
    ("Athens", "Attica"),
    ("Dublin", "Leinster"),
    ("Moscow", "Moscow"),
    ("Alexandria", "Alexandria Governorate"),
    ("Perth", "Western Australia"),
    ("Sydney", "New South Wales"),
    ("Oxford", "England"),
    ("Boston", "Massachusetts"),
    ("Vienna", "State of Vienna"),
    ("Naples", "Campania"),
    ("Halle", "Saxony-Anhalt"),
]
_STILL_ASKED = ["Newcastle", "Richmond", "Victoria", "Toledo"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "admin1"), _UNCHANGED)
async def test_a_large_town_keeps_its_choice(name: str, admin1: str) -> None:
    """The wider name match does not change a town that was decided right."""
    result = await lookup_place(name, _Fetch(name.lower()))
    assert result.place.admin1 == admin1
    assert result.matched_by == "population"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _STILL_ASKED)
async def test_a_name_without_a_clear_winner_is_still_a_question(name: str) -> None:
    """The wider name match adds no guess where the places are of a size."""
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place(name, _Fetch(name.lower()))


@pytest.mark.asyncio
async def test_freiburg_is_freiburg_im_breisgau_as_a_name_match() -> None:
    """A place whose name begins with the request is a name match, not a ``name_unmatched`` guess."""
    result = await lookup_place("Freiburg", _Fetch("freiburg"))
    assert result.place.name == "Freiburg im Breisgau"
    assert result.matched_by != "name_unmatched"


@pytest.mark.asyncio
async def test_a_district_or_an_airport_with_the_name_in_front_is_no_namesake() -> None:
    """ "Frankfurt-Flughafen" (200 inhabitants) does not join the list of places named Frankfurt."""
    result = await lookup_place("Frankfurt", _Fetch("frankfurt"))
    assert result.note is not None
    assert "Flughafen" not in result.note


@pytest.mark.asyncio
async def test_the_history_search_can_ask_for_a_region_in_the_local_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The personal history uses the same lookup. "Frankfurt, Hessen" must not crash there."""
    from personal_agent.tools import personal_history  # noqa: PLC0415

    asked: list[str] = []

    async def fake_geocode(client: object, url: str, *, trace_id: str) -> list[object]:
        asked.append(url)
        if "Hessen" in url:
            return []
        return _load("frankfurt_de" if "language=de" in url else "frankfurt")

    class _Result:
        async def data(self) -> list[dict[str, str]]:
            return []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def run(self, *args: object, **kwargs: object) -> _Result:
            return _Result()

    class _Service:
        class driver:  # noqa: N801 — the attribute name of the memory service
            session = staticmethod(lambda: _Session())

    monkeypatch.setattr(personal_history, "_geocode", fake_geocode)
    _, position, how = await personal_history._resolve_place(
        _Service(), "user", "Frankfurt, Hessen", "trace"
    )

    assert how == "geocoded"
    assert position is not None and round(position[0], 1) == 50.1
    assert any("language=de" in url for url in asked)
