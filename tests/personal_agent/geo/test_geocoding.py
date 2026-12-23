"""FRE-1940: ``lookup_place`` decides which place a name means, or says why it cannot.

The geocoder answers are recorded Open-Meteo responses (``fixtures/geocoding``, see its README).
No test reaches the network. The names are well-known cities.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from personal_agent.geo import geocoding
from personal_agent.geo.geocoding import (
    CLEAR_RATIO,
    AmbiguousPlaceError,
    PlaceNotFoundError,
    RegionNotFoundError,
    describe,
    lookup_place,
    normalize_name,
    parse_candidates,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "geocoding"

# Recorded request -> file. The key is the name as the geocoder is asked.
_RECORDED = {
    "springfield": "springfield",
    "paris": "paris",
    "london": "london",
    "portland": "portland",
    "cambridge": "cambridge",
    "valencia": "valencia",
    "georgetown": "georgetown",
    "munich": "munich",
    "lisbonne": "lisbonne",
    "koln": "koeln",
    "roma": "roma",
    "rome": "rome",
    "washington": "washington",
    "washington d c": "washington_dc",
    "saint louis": "st_louis",
    "san jose": "san_jose",
    "santiago": "santiago",
}

# Points that are far from every place in the records (open ocean).
_OCEAN = (0.0, -30.0)
_SPRINGFIELD_IL = (39.80, -89.64)
_SPRINGFIELD_MO = (37.22, -93.30)


def _results(name: str) -> list[object]:
    key = normalize_name(name)
    if key not in _RECORDED:
        return []
    data = json.loads((_FIXTURES / f"{_RECORDED[key]}.json").read_text())
    return list(data["results"])


class _Fetch:
    """A ``fetch`` that serves the recorded answers and counts its calls."""

    def __init__(self, results: dict[str, list[object]] | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self._results = results

    async def __call__(self, name: str, count: int, language: str | None = None) -> object:
        # FRE-1962: a request in a local language is recorded as its own call, with the same
        # (English) records as the answer: no recorded place has a region in another language.
        self.calls.append((name, count))
        if self._results is not None:
            return self._results.get(name, [])
        return _results(name)


def _synthetic(*places: dict[str, object]) -> _Fetch:
    return _Fetch({"Dale": list(places)})


def _dale(admin1: str, lat: float, lon: float, population: int | None) -> dict[str, object]:
    return {
        "name": "Dale",
        "admin1": admin1,
        "country": "Testland",
        "country_code": "TL",
        "latitude": lat,
        "longitude": lon,
        "population": population,
        "feature_code": "PPL",
    }


# ── Normalisation ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("St. Louis", "Saint-Louis"),
        ("Ste Foy", "Sainte-Foy"),
        ("ZÜRICH", "zurich"),
        ("San José", "san jose"),
        ("Stratford-upon-Avon", "stratford upon avon"),
    ],
)
def test_names_compare_without_case_accents_hyphens_and_saint_forms(a: str, b: str) -> None:
    """Two spellings of one name have one comparison form."""
    assert normalize_name(a) == normalize_name(b)


# ── Criterion 7: a well-known city by name alone answers at once ─────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "admin1", "country"),
    [
        ("Paris", "Île-de-France Region", "France"),
        ("London", "England", "United Kingdom"),
        ("Portland", "Oregon", "United States"),
        ("Rome", "Lazio", "Italy"),
        ("Santiago", "Santiago Metropolitan", "Chile"),
        ("Munich", "Bavaria", "Germany"),
    ],
)
async def test_a_well_known_city_alone_is_decided_by_population_in_one_call(
    name: str, admin1: str, country: str
) -> None:
    """The largest place is clearly larger: one geocoding call, no question, and a note."""
    fetch = _Fetch()
    result = await lookup_place(name, fetch)

    assert (result.place.admin1, result.place.country) == (admin1, country)
    assert result.matched_by == "population"
    assert len(fetch.calls) == 1
    assert result.note is not None
    assert "Several places are named" in result.note


# ── Criterion 5: equal candidates and nothing to decide: a list, no forecast ─


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Springfield", "Valencia", "Cambridge", "Georgetown", "Roma"])
async def test_an_ambiguous_name_alone_lists_candidates_and_does_not_guess(name: str) -> None:
    """No qualifier, no position, no clear winner: at most 5 candidates with region and country."""
    with pytest.raises(AmbiguousPlaceError) as info:
        await lookup_place(name, _Fetch())

    listed = info.value.candidates
    assert 2 <= len(listed) <= 5
    assert all(c.admin1 and c.country for c in listed)
    populations = [c.population or 0 for c in listed]
    assert populations == sorted(populations, reverse=True)
    assert all(c.label in describe(listed) for c in listed)


@pytest.mark.asyncio
async def test_the_springfield_list_holds_the_three_large_ones() -> None:
    """The list is by size, so the answer can offer the likely places first."""
    with pytest.raises(AmbiguousPlaceError) as info:
        await lookup_place("Springfield", _Fetch())
    assert [c.admin1 for c in info.value.candidates[:3]] == [
        "Missouri",
        "Massachusetts",
        "Illinois",
    ]


@pytest.mark.asyncio
async def test_the_ratio_sits_between_the_recorded_cases() -> None:
    """The recorded answers justify the cut: Georgetown is below it, Portland is above it."""

    def ratio(name: str) -> float:
        places = geocoding._distinct(
            [
                c
                for c in parse_candidates(_results(name))
                if normalize_name(c.name) == normalize_name(name)
            ]
        )
        sizes = sorted((c.population or 0 for c in places), reverse=True)
        return sizes[0] / sizes[1]

    assert ratio("Georgetown") < CLEAR_RATIO < ratio("Portland")
    assert ratio("San Jose") < CLEAR_RATIO
    assert ratio("Valencia") < CLEAR_RATIO


# ── Qualifier and region hint ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_text", "region"),
    [
        ("Springfield, Illinois", None),
        ("Springfield, IL", None),
        ("Springfield", "Illinois"),
        ("Springfield", "IL"),
        ("Springfield", "Illinois, USA"),
        ("Springfield, Illinois", "United States"),
    ],
)
async def test_a_qualifier_or_region_picks_the_place(request_text: str, region: str | None) -> None:
    """A qualifier in the name and the region argument work the same way."""
    fetch = _Fetch()
    result = await lookup_place(request_text, fetch, region=region)

    assert result.place.admin1 == "Illinois"
    assert result.matched_by == "region"
    assert [name for name, _ in fetch.calls] == ["Springfield"]


@pytest.mark.asyncio
async def test_a_region_that_matches_no_place_is_an_error_with_the_candidates() -> None:
    """The hint filters real candidates only. It never creates a place."""
    with pytest.raises(RegionNotFoundError) as info:
        await lookup_place("Springfield", _Fetch(), region="Hawaii")

    assert info.value.hint == "Hawaii"
    assert 1 <= len(info.value.candidates) <= 5
    assert "Hawaii" not in {c.admin1 for c in info.value.candidates}


@pytest.mark.asyncio
async def test_a_country_hint_that_leaves_several_places_still_asks() -> None:
    """A hint that does not decide does not guess."""
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Springfield", _Fetch(), region="United States")


@pytest.mark.asyncio
async def test_a_hint_of_another_country_gives_the_place_of_that_country() -> None:
    """A hint of another country gives the place of that country."""
    result = await lookup_place("Valencia", _Fetch(), region="Venezuela")
    assert result.place.country == "Venezuela"
    assert result.matched_by in {"region", "population"}
    result = await lookup_place("Valencia", _Fetch(), region="ES")
    assert result.place.country == "Spain"
    assert result.matched_by in {"region", "population"}


@pytest.mark.asyncio
async def test_a_qualified_name_that_the_geocoder_reads_itself_still_works() -> None:
    """Washington, D.C. matches no place named Washington: the whole text is asked again."""
    fetch = _Fetch()
    result = await lookup_place("Washington, D.C.", fetch)

    assert [name for name, _ in fetch.calls] == ["Washington", "Washington, D.C."]
    assert result.place.name == "Washington D.C."
    assert result.matched_by == "name_unmatched"


@pytest.mark.asyncio
async def test_a_whole_text_hit_without_the_qualifier_is_refused() -> None:
    """The second request must not turn a wrong qualifier into a different place."""
    with pytest.raises(RegionNotFoundError):
        await lookup_place(
            "Paris, Atlantis",
            _Fetch({"Paris": _results("Paris"), "Paris, Atlantis": _results("Paris")}),
        )


@pytest.mark.asyncio
async def test_the_capital_form_counts_as_the_name() -> None:
    """Washington alone is Washington D.C.: a capital that begins with the name."""
    result = await lookup_place("Washington", _Fetch())
    assert (result.place.name, result.matched_by) == ("Washington D.C.", "population")


# ── The position of the turn ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_position_of_the_turn_decides_when_one_place_is_clearly_nearer() -> None:
    """Springfield alone, a turn near the Illinois one: that one, and the result says so."""
    result = await lookup_place("Springfield", _Fetch(), turn_position=_SPRINGFIELD_IL)

    assert result.place.admin1 == "Illinois"
    assert result.matched_by == "nearest"
    assert result.note is not None
    assert "position that this turn carried" in result.note


@pytest.mark.asyncio
async def test_a_position_far_from_every_place_does_not_decide() -> None:
    """A position far from every place does not decide."""
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Springfield", _Fetch(), turn_position=_OCEAN)


@pytest.mark.asyncio
async def test_a_position_between_two_places_does_not_decide() -> None:
    """A position between two places does not decide."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, 1000), _dale("South", 48.2, 10.0, 900))
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Dale", fetch, turn_position=(49.1, 10.0))


@pytest.mark.asyncio
async def test_a_position_near_two_places_does_not_decide() -> None:
    """The nearer place must be 3 times nearer than the next, and the next 100 km away."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, 1000), _dale("South", 49.5, 10.0, 900))
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Dale", fetch, turn_position=(49.9, 10.0))


@pytest.mark.asyncio
async def test_population_wins_over_the_position_of_the_turn() -> None:
    """The ticket's order: population first. A turn near a small place still gets the big one."""
    fetch = _synthetic(_dale("Big", 50.0, 10.0, 900_000), _dale("Small", 40.0, 10.0, 1000))
    result = await lookup_place("Dale", fetch, turn_position=(40.0, 10.0))
    assert (result.place.admin1, result.matched_by) == ("Big", "population")


@pytest.mark.asyncio
async def test_the_region_hint_wins_over_the_position_of_the_turn() -> None:
    """The region hint wins over the position of the turn."""
    result = await lookup_place(
        "Springfield", _Fetch(), region="Missouri", turn_position=_SPRINGFIELD_IL
    )
    assert (result.place.admin1, result.matched_by) == ("Missouri", "region")


# ── Coordinates that the caller holds ────────────────────────────────────────


@pytest.mark.asyncio
async def test_coordinates_near_one_of_several_places_pick_it() -> None:
    """Coordinates near one of several places pick it."""
    coordinates = (37.30, -93.20)
    result = await lookup_place("Springfield", _Fetch(), coordinates=coordinates)

    assert (result.place.admin1, result.matched_by) == ("Missouri", "coordinates")
    assert (result.latitude, result.longitude) == coordinates


@pytest.mark.asyncio
async def test_a_qualified_name_wins_over_coordinates_that_disagree_and_says_so() -> None:
    """The user's words beat the coordinates: Illinois, with a note on the disagreement."""
    result = await lookup_place("Springfield, Illinois", _Fetch(), coordinates=_SPRINGFIELD_MO)

    assert result.place.admin1 == "Illinois"
    assert (result.latitude, result.longitude) == pytest.approx(
        (result.place.latitude, result.place.longitude)
    )
    assert result.note is not None
    assert "not for those coordinates" in result.note


@pytest.mark.asyncio
async def test_coordinates_far_from_every_place_do_not_settle_an_ambiguous_name() -> None:
    """Coordinates far from every place do not settle an ambiguous name."""
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Springfield", _Fetch(), coordinates=_OCEAN)


@pytest.mark.asyncio
async def test_coordinates_far_from_the_only_place_are_corrected_with_a_note() -> None:
    """Coordinates far from the only place are corrected with a note."""
    result = await lookup_place("Munich", _Fetch(), coordinates=(48.5, 11.58))
    assert result.place.admin1 == "Bavaria"
    assert result.note is not None
    assert "not for those coordinates" in result.note


# ── Criterion 6: a name written differently ─────────────────────────────────


@pytest.mark.asyncio
async def test_a_name_in_another_language_is_used_and_the_place_is_named() -> None:
    """The geocoder returns Cologne for the German name: not a mismatch to reject."""
    result = await lookup_place("Köln", _Fetch())

    assert result.place.name == "Cologne"
    assert result.matched_by == "name_unmatched"
    assert result.note is not None
    assert "'Köln'" in result.note
    assert "Cologne" in result.note


@pytest.mark.asyncio
async def test_a_name_that_the_geocoder_does_not_translate_is_the_place_it_names() -> None:
    """Recorded fact: "Lisbonne" is a hamlet in Belgium, not Lisbon. The place is shown as it is."""
    result = await lookup_place("Lisbonne", _Fetch())
    assert result.place.label == "Lisbonne, Wallonia, Belgium"
    assert result.matched_by == "name"


# ── Eligibility and failures ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_airport_is_not_a_place() -> None:
    """An airport is not a place."""
    airport = _dale("North", 50.0, 10.0, None) | {"feature_code": "AIRP"}
    with pytest.raises(PlaceNotFoundError):
        await lookup_place("Dale", _synthetic(airport))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "results", [[], [{"name": "Dale"}], [{"name": "Dale", "latitude": 99, "longitude": 0}]]
)
async def test_no_usable_candidate_is_not_found(results: list[object]) -> None:
    """No usable candidate is not found."""
    with pytest.raises(PlaceNotFoundError):
        await lookup_place("Dale", _Fetch({"Dale": results}))


@pytest.mark.asyncio
async def test_candidates_within_25_km_are_one_place() -> None:
    """Two entries for one town (a duplicate, a district) do not make the name ambiguous."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, 5000), _dale("North", 50.1, 10.1, 300))
    result = await lookup_place("Dale", fetch)
    assert result.matched_by == "name"
    assert result.place.population == 5000


@pytest.mark.asyncio
async def test_a_fetch_failure_passes_through() -> None:
    """A fetch failure passes through."""

    async def failing(name: str, count: int) -> object:
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await lookup_place("Paris", failing)


@pytest.mark.asyncio
async def test_a_winner_of_15000_beats_a_place_without_a_figure() -> None:
    """A missing population is unknown, not zero: the winner needs a size of its own."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, 20_000), _dale("South", 45.0, 10.0, None))
    result = await lookup_place("Dale", fetch)
    assert (result.place.admin1, result.matched_by) == ("North", "population")


@pytest.mark.asyncio
@pytest.mark.parametrize("figure", [5, 12_000, 14_999])
async def test_a_small_winner_does_not_beat_a_place_without_a_figure(figure: int) -> None:
    """A hamlet of five does not clearly beat places that have no figure: the lookup asks."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, figure), _dale("South", 45.0, 10.0, None))
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Dale", fetch)


@pytest.mark.asyncio
async def test_a_small_winner_goes_on_to_the_position_of_the_turn() -> None:
    """Below the floor, the position still decides (step 5), then the lookup asks."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, 5), _dale("South", 45.0, 10.0, None))
    result = await lookup_place("Dale", fetch, turn_position=(50.1, 10.0))
    assert (result.place.admin1, result.matched_by) == ("North", "nearest")


# ── A local place before a moderately larger one ─────────────────────────────


@pytest.mark.asyncio
async def test_a_village_near_the_turn_beats_a_larger_town_far_away_and_says_so() -> None:
    """The town is 50 times larger and not a large city: the village 11 km away wins."""
    fetch = _synthetic(_dale("Village", 50.0, 10.0, 800), _dale("Town", 45.0, 10.0, 40_000))
    result = await lookup_place("Dale", fetch, turn_position=(50.1, 10.0))

    assert (result.place.admin1, result.matched_by) == ("Village", "nearest")
    assert result.note is not None
    assert "Village" in result.note
    assert "The larger Dale, Town, Testland (40,000 inhabitants) was not chosen" in result.note


@pytest.mark.asyncio
async def test_a_large_city_wins_from_anywhere() -> None:
    """A population winner of 100,000 or more wins, also over a village next to the turn."""
    fetch = _synthetic(_dale("Village", 50.0, 10.0, 800), _dale("City", 45.0, 10.0, 400_000))
    result = await lookup_place("Dale", fetch, turn_position=(50.1, 10.0))
    assert (result.place.admin1, result.matched_by) == ("City", "population")


@pytest.mark.asyncio
async def test_a_city_just_under_100000_does_not_win_over_the_local_place() -> None:
    """The line is 100,000: 99,999 is not a large city."""
    fetch = _synthetic(_dale("Village", 50.0, 10.0, 800), _dale("City", 45.0, 10.0, 99_999))
    result = await lookup_place("Dale", fetch, turn_position=(50.1, 10.0))
    assert result.place.admin1 == "Village"


@pytest.mark.asyncio
async def test_a_village_70_km_from_the_turn_is_not_local() -> None:
    """The local step stops at 50 km: the larger town decides by population."""
    fetch = _synthetic(_dale("Village", 50.0, 10.0, 800), _dale("Town", 45.0, 10.0, 40_000))
    result = await lookup_place("Dale", fetch, turn_position=(50.63, 10.0))
    assert (result.place.admin1, result.matched_by) == ("Town", "population")


@pytest.mark.asyncio
async def test_the_local_step_keeps_the_clearly_nearer_condition() -> None:
    """Two places near the turn: the lookup does not pick the nearer one."""
    fetch = _synthetic(_dale("Village", 50.0, 10.0, 800), _dale("Hamlet", 49.5, 10.0, 600))
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Dale", fetch, turn_position=(49.9, 10.0))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "admin1"),
    [("Paris", "Île-de-France Region"), ("London", "England"), ("Portland", "Oregon")],
)
async def test_the_recorded_large_cities_win_also_from_a_small_namesake(
    name: str, admin1: str
) -> None:
    """Paris, London and Portland, Oregon win for a turn in Paris, Texas / Ontario / Maine."""
    near_namesake = {
        "Paris": (33.66, -95.56),  # Paris, Texas
        "London": (42.98, -81.25),  # London, Ontario
        "Portland": (43.66, -70.26),  # Portland, Maine
    }[name]
    result = await lookup_place(name, _Fetch(), turn_position=near_namesake)
    assert (result.place.admin1, result.matched_by) == (admin1, "population")


@pytest.mark.asyncio
async def test_places_without_any_figure_do_not_decide() -> None:
    """No figure on either place: nothing decides, so the lookup asks."""
    fetch = _synthetic(_dale("North", 50.0, 10.0, None), _dale("South", 45.0, 10.0, None))
    with pytest.raises(AmbiguousPlaceError):
        await lookup_place("Dale", fetch)


@pytest.mark.asyncio
async def test_a_short_code_that_two_countries_share_asks_instead_of_guessing() -> None:
    """CA is a US state code and a country code: both places are listed, none is chosen."""
    with pytest.raises(AmbiguousPlaceError) as info:
        await lookup_place("Springfield", _Fetch(), region="CA")
    assert {c.country_code for c in info.value.candidates} == {"US", "CA"}
