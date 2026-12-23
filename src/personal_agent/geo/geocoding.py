"""Place lookup by name, with its validation built in (FRE-1940).

A place name is not one place: "Springfield" names dozens, and a geocoder returns its own
ranking, not a decision. This module turns a name (and the evidence around it) into one
place, or says why it cannot. A tool that needs a town from a name calls :func:`lookup_place`,
so every such tool gets the same checks. ``weather`` is the first user.

The module does no I/O. The caller passes ``fetch``, a coroutine that returns the candidate
list for one name (``weather`` runs it through its guarded HTTP client).

Sources, from the strongest to the weakest:

1. **The name**, with its qualifier (``"Paris, Texas"``) and the ``region`` hint. They filter
   real candidates only: ``admin1`` to ``admin4``, the country, the country code, and the
   usual short forms (US state codes, ``USA``, ``UK``). They never create a place. A hint
   that matches no candidate is tried once more in the language of the country ("Hessen" for
   "Hesse"), then it is an error that lists the candidates. A place bears the name when its
   name is the request, or the request with a locative qualifier: "Frankfurt am Main",
   "Frankfurt (Oder)" (FRE-1962).
2. **Coordinates that the caller holds** (from a tool). A candidate of the name within
   :data:`AGREE_KM` km of them is the place. Coordinates that agree with none lose: the name wins.
3. **A local place**: a person who names a small place usually means the one nearby. The
   place that is clearly nearest to the position of the turn wins when it is within
   :data:`LOCAL_MAX_KM` km (clearly: every other place is at least three times as far, and at
   least :data:`POSITION_MIN_OTHER_KM` km away), unless the population winner (step 4) is a
   large city of at least :data:`LARGE_CITY` inhabitants. Paris, London and Portland, Oregon
   keep winning from anywhere. The note names the place that was chosen and the larger one
   that was not.
4. **Population**: one place at least :data:`CLEAR_RATIO` times larger than the next. A
   missing population is not zero: when the next place has no figure, the winner must itself
   have at least :data:`MIN_WINNER_POPULATION` inhabitants. A hamlet of five does not
   "clearly" beat places without a figure.
5. **The position of the turn**, wider: the nearest place within :data:`POSITION_MAX_KM` km
   under the same distance conditions, when population did not decide. A person often asks
   about another place, so this is the weakest source.

When none decides, the lookup raises :class:`AmbiguousPlaceError` with at most five candidates.
Coordinates are private (FRE-230): this module never logs them.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from personal_agent.geo.places import haversine_km

#: Candidates of one name within this distance are one place.
AGREE_KM: Final = 25.0
#: The population of the largest place must be at least this many times the next one. The
#: recorded answers (``tests/personal_agent/geo/fixtures/geocoding``) put the cut between
#: Georgetown (3.7) and Portland (9.7): a wrong guess costs more than a question.
CLEAR_RATIO: Final = 5.0
#: A place this near the position of the turn, and clearly nearer than every other, is the
#: local one (see the module docstring, step 3).
LOCAL_MAX_KM: Final = 50.0
#: A population winner of this size is a large city: it wins from anywhere.
LARGE_CITY: Final = 100_000
#: The least population of a winner whose runner-up has no figure.
MIN_WINNER_POPULATION: Final = 15_000
POSITION_MAX_KM: Final = 100.0
POSITION_RATIO: Final = 3.0
POSITION_MIN_OTHER_KM: Final = 100.0
#: The candidates that an error lists.
MAX_LISTED: Final = 5
#: The most that Open-Meteo returns for one request.
DEFAULT_COUNT: Final = 100

MatchedBy = Literal["name", "region", "population", "nearest", "coordinates", "name_unmatched"]

#: Feature codes of a settlement or an administrative area. Airports, parks, hills and the like
#: are not places to forecast for. A candidate without a code stays.
_ELIGIBLE_PREFIXES: Final = ("PPL", "PCL", "ADM")

#: The word after the request that makes a longer name one more place of that name: "Frankfurt
#: *am* Main", "Newcastle *upon* Tyne", "Aix-*en*-Provence". "Richmond Hill" or "Santiago de
#: Cuba" are other places and do not qualify. A qualifier in parentheses ("Frankfurt (Oder)")
#: qualifies too.
_LOCATIVES: Final = frozenset(
    {"am", "an", "im", "in", "bei", "ob", "auf", "upon", "on", "sur", "sous", "en", "lez"}
)
#: The language of the names of a country's regions, where it is not the lower-case country code.
#: ``en`` means that the geocoder's default already is the local language.
_LOCAL_LANGUAGE: Final = {
    "AT": "de",
    "CH": "de",
    "LI": "de",
    "BR": "pt",
    "MX": "es",
    "AR": "es",
    "CL": "es",
    "CO": "es",
    "PE": "es",
    "UA": "uk",
    "GR": "el",
    "JP": "ja",
    "CN": "zh",
    "KR": "ko",
    "SE": "sv",
    "DK": "da",
    "CZ": "cs",
    "US": "en",
    "GB": "en",
    "CA": "en",
    "AU": "en",
    "NZ": "en",
    "IE": "en",
    "IN": "en",
}
#: At most this many extra requests in a local language for one lookup.
_MAX_LOCAL_REQUESTS: Final = 2

_SAINT: Final = {"st": "saint", "ste": "sainte"}
_GENERIC_REGION_WORDS: Final = frozenset(
    {"region", "province", "state", "county", "department", "governorate", "district", "of"}
)
_COUNTRY_ALIASES: Final = {
    "usa": "us",
    "u s a": "us",
    "u s": "us",
    "united states of america": "us",
    "america": "us",
    "uk": "gb",
    "u k": "gb",
    "great britain": "gb",
    "britain": "gb",
}
_US_STATES: Final = (
    "AL Alabama|AK Alaska|AZ Arizona|AR Arkansas|CA California|CO Colorado|CT Connecticut|"
    "DE Delaware|DC District of Columbia|FL Florida|GA Georgia|HI Hawaii|ID Idaho|IL Illinois|"
    "IN Indiana|IA Iowa|KS Kansas|KY Kentucky|LA Louisiana|ME Maine|MD Maryland|"
    "MA Massachusetts|MI Michigan|MN Minnesota|MS Mississippi|MO Missouri|MT Montana|"
    "NE Nebraska|NV Nevada|NH New Hampshire|NJ New Jersey|NM New Mexico|NY New York|"
    "NC North Carolina|ND North Dakota|OH Ohio|OK Oklahoma|OR Oregon|PA Pennsylvania|"
    "RI Rhode Island|SC South Carolina|SD South Dakota|TN Tennessee|TX Texas|UT Utah|"
    "VT Vermont|VA Virginia|WA Washington|WV West Virginia|WI Wisconsin|WY Wyoming"
)
_CA_PROVINCES: Final = (
    "AB Alberta|BC British Columbia|MB Manitoba|NB New Brunswick|NL Newfoundland and Labrador|"
    "NS Nova Scotia|NT Northwest Territories|NU Nunavut|ON Ontario|PE Prince Edward Island|"
    "QC Quebec|SK Saskatchewan|YT Yukon"
)


def normalize_name(text: str) -> str:
    """Return a place name in comparison form.

    Case, accents, hyphens and other punctuation do not count, and ``St``/``Ste`` are
    ``Saint``/``Sainte``: ``"St. Louis"`` and ``"Saint-Louis"`` compare equal.

    Args:
        text: A place name as written.

    Returns:
        Lower-case words with single spaces.
    """
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    base = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_SAINT.get(word, word) for word in re.sub(r"[\W_]+", " ", base).split())


def _region_form(text: str) -> str:
    """Return a region name in comparison form, without words like "Region" or "County"."""
    words = [w for w in normalize_name(text).split() if w not in _GENERIC_REGION_WORDS]
    return " ".join(words)


def _state_codes() -> dict[tuple[str, str], str]:
    """Return ``(country code, normalised region) -> short code`` for US states and CA provinces."""
    codes: dict[tuple[str, str], str] = {}
    for country, table in (("US", _US_STATES), ("CA", _CA_PROVINCES)):
        for entry in table.split("|"):
            code, _, name = entry.partition(" ")
            codes[(country, _region_form(name))] = code.casefold()
    return codes


_STATE_CODES: Final = _state_codes()


@dataclass(frozen=True)
class Candidate:
    """One geocoding candidate.

    Args:
        name: The place name, in the language of the geocoder.
        admin1: First-level region, for display.
        regions: The ``admin1`` to ``admin4`` names that are present.
        country: Country name.
        country_code: ISO country code.
        latitude: Degrees. Public: the place, not a person.
        longitude: Degrees.
        population: Inhabitants, or ``None`` when the geocoder has no figure.
        feature_code: GeoNames feature code, or ``None``.
    """

    name: str
    admin1: str | None
    regions: tuple[str, ...]
    country: str | None
    country_code: str | None
    latitude: float
    longitude: float
    population: int | None
    feature_code: str | None

    @property
    def label(self) -> str:
        """The place as the answer should name it: ``name, region, country``."""
        return ", ".join(p for p in (self.name, self.admin1, self.country) if p)


@dataclass(frozen=True)
class Resolution:
    """The place that a lookup decided on.

    Args:
        place: The candidate.
        matched_by: How it was decided: ``name`` (the only place of that name), ``region``,
            ``population``, ``nearest`` (the position of the turn), ``coordinates`` (the
            caller's coordinates agree with it) or ``name_unmatched`` (the geocoder returned it
            for a name that is written differently).
        latitude: Position for the forecast: the caller's coordinates when they agree, else the
            place.
        longitude: As ``latitude``.
        note: What the answer must know (why this place, a disagreement), or ``None``.
    """

    place: Candidate
    matched_by: MatchedBy
    latitude: float
    longitude: float
    note: str | None = None


class PlaceLookupError(Exception):
    """Base of the lookup failures."""


class PlaceNotFoundError(PlaceLookupError):
    """The geocoder returned no usable place for the name."""


class AmbiguousPlaceError(PlaceLookupError):
    """Several places have the name and nothing decides.

    Args:
        request: The name as the caller gave it.
        candidates: At most :data:`MAX_LISTED` places, the largest first.
    """

    def __init__(self, request: str, candidates: Sequence[Candidate]) -> None:
        """Build the error."""
        super().__init__(f"'{request}' names several places")
        self.request = request
        self.candidates = tuple(candidates)


class RegionNotFoundError(PlaceLookupError):
    """No place of the name lies in the region that was given.

    Args:
        request: The name as the caller gave it.
        hint: The region text that matched nothing.
        candidates: At most :data:`MAX_LISTED` places with the name, the largest first.
    """

    def __init__(self, request: str, hint: str, candidates: Sequence[Candidate]) -> None:
        """Build the error."""
        super().__init__(f"no '{request}' in '{hint}'")
        self.request = request
        self.hint = hint
        self.candidates = tuple(candidates)


class Fetch(Protocol):
    """``fetch(name, count, language=None)`` returns the ``results`` of one geocoding request."""

    def __call__(self, name: str, count: int, language: str | None = None) -> Awaitable[object]:
        """Return the ``results`` list. ``language`` names the regions in that language."""
        ...


def describe(candidates: Sequence[Candidate]) -> str:
    """Return a numbered list of candidates: ``1) name, region, country; 2) ...``."""
    return "; ".join(f"{i}) {c.label}" for i, c in enumerate(candidates, 1))


def _number(value: object) -> float | None:
    """Return ``value`` as a float when it is a number, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _text(value: object) -> str | None:
    """Return ``value`` as stripped text when it is non-empty text, else ``None``."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_candidates(results: object) -> list[Candidate]:
    """Parse a geocoding ``results`` list. A candidate without a valid position is dropped.

    Args:
        results: The ``results`` value of the response.

    Returns:
        The candidates, in the geocoder's order. Empty when there is none.
    """
    if not isinstance(results, list):
        return []
    parsed: list[Candidate] = []
    for node in results:
        if not isinstance(node, Mapping):
            continue
        lat, lon, name = (
            _number(node.get("latitude")),
            _number(node.get("longitude")),
            _text(node.get("name")),
        )
        if name is None or lat is None or lon is None:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        regions = tuple(
            r for k in ("admin1", "admin2", "admin3", "admin4") if (r := _text(node.get(k)))
        )
        population = _number(node.get("population"))
        parsed.append(
            Candidate(
                name=name,
                admin1=_text(node.get("admin1")),
                regions=regions,
                country=_text(node.get("country")),
                country_code=_text(node.get("country_code")),
                latitude=lat,
                longitude=lon,
                population=int(population) if population else None,
                feature_code=_text(node.get("feature_code")),
            )
        )
    return parsed


def split_request(text: str) -> tuple[str, tuple[str, ...]]:
    """Split ``"Paris, Texas"`` into the name and its qualifiers.

    Args:
        text: The place text from the caller.

    Returns:
        The name (the part before the first comma) and the parts after it.
    """
    parts = [p.strip() for p in text.split(",") if p.strip()]
    return (parts[0], tuple(parts[1:])) if parts else ("", ())


def _eligible(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Keep the settlements and administrative areas."""
    return [
        c
        for c in candidates
        if c.feature_code is None or c.feature_code.startswith(_ELIGIBLE_PREFIXES)
    ]


def _name_matches(request: str, candidate: Candidate) -> bool:
    """Say whether a candidate bears the requested name.

    The names are equal in comparison form; or the candidate is a national capital whose name
    begins with the request ("Washington" and "Washington D.C."); or it is a settlement whose
    name is the request with a qualifier in parentheses ("Frankfurt (Oder)") or a locative
    word ("Frankfurt am Main", FRE-1962). A longer name of another kind ("Richmond Hill",
    "Santiago de Cuba", a district or an airport) is another place.
    """
    name = normalize_name(candidate.name)
    if name == request:
        return True
    if candidate.feature_code == "PPLC" and name.startswith(f"{request} "):
        return True
    if candidate.feature_code is not None and (
        not candidate.feature_code.startswith("PPL") or candidate.feature_code == "PPLX"
    ):
        return False
    if "(" in candidate.name and normalize_name(candidate.name.split("(", 1)[0]) == request:
        return True
    words, wanted = name.split(), request.split()
    return (
        len(words) > len(wanted)
        and words[: len(wanted)] == wanted
        and words[len(wanted)] in _LOCATIVES
    )


def _region_matches(candidate: Candidate, hints: Sequence[str]) -> bool:
    """Say whether every hint names a region, the country or a short form of one of them."""
    forms = {_region_form(r) for r in candidate.regions}
    if candidate.country:
        forms.add(_region_form(candidate.country))
    if candidate.country_code:
        forms.add(candidate.country_code.casefold())
        if candidate.admin1:
            code = _STATE_CODES.get(
                (candidate.country_code.upper(), _region_form(candidate.admin1))
            )
            if code:
                forms.add(code)
    return all(_COUNTRY_ALIASES.get(_region_form(h), _region_form(h)) in forms for h in hints)


def _distinct(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Merge candidates that lie within :data:`AGREE_KM` km of each other, keeping the largest."""
    kept: list[Candidate] = []
    for cand in candidates:
        for i, other in enumerate(kept):
            if (
                haversine_km(cand.latitude, cand.longitude, other.latitude, other.longitude)
                <= AGREE_KM
            ):
                if (cand.population or 0) > (other.population or 0):
                    kept[i] = cand
                break
        else:
            kept.append(cand)
    return kept


def _largest_first(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Order candidates by population, the largest first (no figure counts as zero)."""
    return sorted(candidates, key=lambda c: c.population or 0, reverse=True)


def _by_population(places: Sequence[Candidate]) -> tuple[Candidate, Candidate] | None:
    """Return the largest place and the next, when the largest is clearly larger.

    A runner-up without a figure is unknown, not empty: the winner then needs
    :data:`MIN_WINNER_POPULATION` inhabitants of its own.
    """
    ranked = _largest_first(places)
    top, nxt = ranked[0], ranked[1]
    if not top.population:
        return None
    if not nxt.population:
        return (top, nxt) if top.population >= MIN_WINNER_POPULATION else None
    return (top, nxt) if top.population >= CLEAR_RATIO * nxt.population else None


def _by_position(
    places: Sequence[Candidate], position: tuple[float, float], max_km: float = POSITION_MAX_KM
) -> Candidate | None:
    """Return the place that is clearly nearest to ``position`` within ``max_km``, or ``None``."""
    ranked = sorted(
        ((haversine_km(*position, c.latitude, c.longitude), c) for c in places),
        key=lambda row: row[0],
    )
    (near, place), (other, _) = ranked[0], ranked[1]
    if near <= max_km and other >= max(POSITION_RATIO * near, POSITION_MIN_OTHER_KM):
        return place
    return None


def _figure(candidate: Candidate) -> str:
    """Return the population of a candidate as text."""
    return (
        f"{candidate.population:,} inhabitants" if candidate.population else "no population figure"
    )


async def lookup_place(
    request: str,
    fetch: Fetch,
    *,
    region: str | None = None,
    coordinates: tuple[float, float] | None = None,
    turn_position: tuple[float, float] | None = None,
    count: int = DEFAULT_COUNT,
) -> Resolution:
    """Decide which place a name means.

    Args:
        request: The place text, with an optional qualifier ("Paris, Texas").
        fetch: Returns the geocoder's ``results`` for ``(name, count)``. Its failures pass
            through to the caller.
        region: A region, state or country that the conversation made clear. It filters.
        coordinates: Coordinates that the caller holds from a tool.
        turn_position: The position that this turn carried. The weakest source.
        count: Candidates to read.

    Returns:
        The place, how it was decided, and a note when the answer needs one.

    Raises:
        PlaceNotFoundError: The geocoder returned no usable place.
        RegionNotFoundError: The region (hint or qualifier) matches no place of the name.
        AmbiguousPlaceError: Several places have the name and nothing decides.
    """
    head, qualifiers = split_request(request)
    hints = (*qualifiers, *_region_parts(region))
    candidates = _eligible(parse_candidates(await fetch(head, count)))
    if not candidates:
        raise PlaceNotFoundError(request)

    wanted = normalize_name(head)
    named = [c for c in candidates if _name_matches(wanted, c)]
    pool = named or candidates
    narrowed = [c for c in pool if _region_matches(c, hints)] if hints else pool
    if not narrowed:
        # The whole text first (the geocoder reads "Washington, D.C." itself), then the region in
        # the local language ("Hessen"), then the error.
        failure = RegionNotFoundError(
            request, ", ".join(hints), _largest_first(_distinct(pool))[:MAX_LISTED]
        )
        if qualifiers and not region:
            try:
                return await _whole_text(request, qualifiers, pool, fetch, count, coordinates)
            except RegionNotFoundError as exc:
                failure = exc
        narrowed = await _in_local_language(head, pool, hints, fetch, count)
        if not narrowed:
            raise failure

    if not named:
        return _unmatched(request, narrowed[0], coordinates)

    places = _distinct(narrowed)
    several = len(_distinct(pool)) > 1
    chosen = places[0]
    how: MatchedBy = "region" if hints and several else "name"
    note: str | None = None
    if len(places) > 1:
        chosen, how, note = _decide(head, places, coordinates, turn_position)
    return _finish(chosen, how, note, coordinates, head)


def _spot(candidate: Candidate) -> tuple[float, float]:
    """Return a position to about a kilometre, to recognise one place in two answers."""
    return round(candidate.latitude, 2), round(candidate.longitude, 2)


async def _in_local_language(
    head: str,
    pool: Sequence[Candidate],
    hints: Sequence[str],
    fetch: Fetch,
    count: int,
) -> list[Candidate]:
    """Find the places of ``pool`` whose region matches ``hints`` when written in the local language.

    The geocoder names regions in English by default ("Hesse"); a person may write "Hessen".
    When no region of ``pool`` matches, the name is requested again in the language of the
    country of each larger place (at most :data:`_MAX_LOCAL_REQUESTS` requests; none for an
    English-speaking country). The match is made on that answer, and the places that come back
    are the ones of ``pool``, so labels stay in English.

    Args:
        head: The place name, without a qualifier.
        pool: The places that bear the name.
        hints: The region texts that matched none of them.
        fetch: The geocoder request.
        count: Candidates to read.

    Returns:
        The places of ``pool`` that a local-language region matches. Empty when none does.
    """
    if not hints:
        return []
    languages: list[str] = []
    for place in _largest_first(_distinct(pool)):
        code = (place.country_code or "").upper()
        language = _LOCAL_LANGUAGE.get(code, code.lower())
        if language and language != "en" and language not in languages:
            languages.append(language)
    for language in languages[:_MAX_LOCAL_REQUESTS]:
        local = _eligible(parse_candidates(await fetch(head, count, language)))
        spots = {_spot(c) for c in local if _region_matches(c, hints)}
        found = [c for c in pool if _spot(c) in spots]
        if found:
            return found
    return []


def _region_parts(region: str | None) -> tuple[str, ...]:
    """Split the ``region`` argument into hints."""
    return tuple(p.strip() for p in (region or "").split(",") if p.strip())


def _decide(
    head: str,
    places: Sequence[Candidate],
    coordinates: tuple[float, float] | None,
    turn_position: tuple[float, float] | None,
) -> tuple[Candidate, MatchedBy, str]:
    """Choose among several distinct places of one name, or raise.

    Order: the caller's coordinates, a local place, population, the position of the turn.

    Raises:
        AmbiguousPlaceError: None of the three decides.
    """
    ask = "If the user means another place, call weather again with its region."
    if coordinates is not None:
        km, near = min(
            ((haversine_km(*coordinates, c.latitude, c.longitude), c) for c in places),
            key=lambda row: row[0],
        )
        if km <= AGREE_KM:
            return (
                near,
                "coordinates",
                (
                    f"Several places are named '{head}'. Chose {near.label}: the coordinates are "
                    f"{km:.0f} km from it."
                ),
            )
    sized = _by_population(places)
    large = sized is not None and (sized[0].population or 0) >= LARGE_CITY
    if turn_position is not None and not large:
        local = _by_position(places, turn_position, LOCAL_MAX_KM)
        if local is not None:
            larger = (
                f" The larger {sized[0].label} ({_figure(sized[0])}) was not chosen."
                if sized is not None and sized[0] is not local
                else ""
            )
            return (
                local,
                "nearest",
                (
                    f"Several places are named '{head}'. Chose {local.label}: it is the nearest "
                    f"to the position that this turn carried, and the others are much farther."
                    f"{larger} {ask}"
                ),
            )
    if sized is not None:
        top, nxt = sized
        rest = [c for c in _largest_first(places) if c is not top and c is not nxt][
            : MAX_LISTED - 2
        ]
        others = f" Others: {'; '.join(c.label for c in rest)}." if rest else ""
        return (
            top,
            "population",
            (
                f"Several places are named '{head}'. Chose {top.label} ({_figure(top)}): at least "
                f"{CLEAR_RATIO:g} times larger than the next, {nxt.label} ({_figure(nxt)}).{others} "
                f"{ask}"
            ),
        )
    if turn_position is not None:
        nearest = _by_position(places, turn_position)
        if nearest is not None:
            return (
                nearest,
                "nearest",
                (
                    f"Several places are named '{head}'. Chose {nearest.label}: it is the nearest to "
                    f"the position that this turn carried, and the others are much farther. {ask}"
                ),
            )
    raise AmbiguousPlaceError(head, _largest_first(places)[:MAX_LISTED])


def _finish(
    chosen: Candidate,
    how: MatchedBy,
    note: str | None,
    coordinates: tuple[float, float] | None,
    head: str,
) -> Resolution:
    """Build the resolution. Coordinates that agree stand. Coordinates that do not are named in the note."""
    if coordinates is None:
        return Resolution(chosen, how, chosen.latitude, chosen.longitude, note)
    km = haversine_km(*coordinates, chosen.latitude, chosen.longitude)
    if km <= AGREE_KM:
        return Resolution(chosen, how, coordinates[0], coordinates[1], note)
    lat, lon = coordinates
    disagreement = (
        f"The coordinates {lat:g}, {lon:g} are {km:.0f} km from {chosen.label}, the place that "
        f"was named ('{head}'). The forecast is for {chosen.label}, not for those coordinates."
    )
    return Resolution(
        chosen,
        how,
        chosen.latitude,
        chosen.longitude,
        f"{note} {disagreement}" if note else disagreement,
    )


def _unmatched(
    request: str, first: Candidate, coordinates: tuple[float, float] | None
) -> Resolution:
    """Resolve a name that no candidate bears: the geocoder's first hit, and say so."""
    note = (
        f"Open-Meteo matched '{request}' to {first.label}. The name differs from the request: "
        "name the place in the answer."
    )
    resolved = _finish(first, "name_unmatched", None, coordinates, request)
    return Resolution(
        resolved.place,
        "name_unmatched",
        resolved.latitude,
        resolved.longitude,
        f"{note} {resolved.note}" if resolved.note else note,
    )


async def _whole_text(
    request: str,
    qualifiers: Sequence[str],
    pool: Sequence[Candidate],
    fetch: Fetch,
    count: int,
    coordinates: tuple[float, float] | None,
) -> Resolution:
    """Ask the geocoder for the whole text, when the qualifier matched no place of the name.

    Open-Meteo reads some qualified names itself ("Washington, D.C."). The first hit is
    accepted only when every qualifier appears in its name or regions.

    Raises:
        RegionNotFoundError: The geocoder returned nothing, or a place that lacks a qualifier.
            It lists the places of the name (``pool``).
    """
    found = _eligible(parse_candidates(await fetch(request, count)))
    if found:
        words = set(
            normalize_name(
                " ".join((found[0].name, *found[0].regions, found[0].country or ""))
            ).split()
        )
        if all(set(normalize_name(q).split()) <= words for q in qualifiers):
            return _unmatched(request, found[0], coordinates)
    raise RegionNotFoundError(
        request, ", ".join(qualifiers), _largest_first(_distinct(pool))[:MAX_LISTED]
    )
