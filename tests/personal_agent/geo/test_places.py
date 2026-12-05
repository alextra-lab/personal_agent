"""FRE-1813 item 1: name a town for a stored position.

The local path runs against the real baked file. The API is stubbed with ``httpx.MockTransport``:
no test makes a network call. The point is the GeoNames centre of a small French town, moved
about 1 km west.
"""

from __future__ import annotations

import gzip
import hashlib
from pathlib import Path

import httpx
import pytest

from personal_agent.geo import places
from personal_agent.geo.places import (
    COMMUNES_URL,
    DATA_DIR,
    EXPECTED_SHA256,
    PlaceIndex,
    load_index,
    lookup_commune,
    resolve_place,
)

# GeoNames centre of Mane (43.93795, 5.76718), moved west by about 1 km.
_MANE_LAT, _MANE_LON = 43.9380, 5.7555
_NEW_YORK = (40.7128, -74.0060)
_OPEN_SEA = (0.0, -30.0)


@pytest.fixture(scope="module")
def index() -> PlaceIndex:
    return load_index()


@pytest.fixture(autouse=True)
def _reset_singleton(monkeypatch: pytest.MonkeyPatch, index: PlaceIndex) -> None:
    """Share the loaded index and never read a guard singleton or the network."""
    monkeypatch.setattr(places, "_index", index)


def _client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler)


class TestBakedFile:
    @pytest.mark.parametrize("name", sorted(EXPECTED_SHA256))
    def test_the_file_matches_its_pinned_checksum(self, name: str) -> None:
        digest = hashlib.sha256((DATA_DIR / name).read_bytes()).hexdigest()
        assert digest == EXPECTED_SHA256[name]

    def test_a_changed_file_is_refused(self, tmp_path: Path) -> None:
        for name in EXPECTED_SHA256:
            (tmp_path / name).write_bytes((DATA_DIR / name).read_bytes())
        (tmp_path / "cities500.tsv.gz").write_bytes(gzip.compress(b"X\t1.0\t1.0\tFR"))
        with pytest.raises(ValueError, match="checksum"):
            load_index(tmp_path)

    def test_the_rows_are_sorted_by_latitude(self, index: PlaceIndex) -> None:
        lats = list(index._lats)
        assert lats == sorted(lats)
        assert len(index) > 200_000

    def test_the_credit_sits_with_the_file(self) -> None:
        readme = (DATA_DIR / "README.md").read_text(encoding="utf-8")
        assert "GeoNames" in readme
        assert "CC BY 4.0" in readme


class TestNearestPlace:
    def test_the_point_near_mane_gets_mane_with_a_distance(self, index: PlaceIndex) -> None:
        place = index.nearest(_MANE_LAT, _MANE_LON)
        assert place is not None
        assert (place.city, place.country, place.country_code) == ("Mane", "France", "FR")
        assert place.source == "geonames_cities500"
        assert place.distance_km is not None
        assert 0.5 <= place.distance_km <= 1.5

    def test_a_neighbour_wins_when_the_point_is_at_its_centre(self, index: PlaceIndex) -> None:
        forcalquier = index.nearest(43.95927, 5.77945)
        apt = index.nearest(43.87638, 5.39635)
        marseille = index.nearest(43.29695, 5.38107)
        assert forcalquier is not None and forcalquier.city == "Forcalquier"
        assert apt is not None and apt.city == "Apt"
        assert marseille is not None and marseille.city == "Marseille"

    def test_a_point_far_from_any_place_gets_none(self, index: PlaceIndex) -> None:
        assert index.nearest(*_OPEN_SEA) is None

    def test_the_search_finds_the_true_nearest_by_brute_force(self, index: PlaceIndex) -> None:
        for lat, lon in [(_MANE_LAT, _MANE_LON), (48.2, 2.1), (-33.9, 151.2), (64.1, -21.9)]:
            distances = [
                places.haversine_km(lat, lon, index._lats[i], index._lons[i])
                for i in range(len(index))
            ]
            best = distances.index(min(distances))
            found = index.nearest(lat, lon)
            assert found is not None
            assert found.city == index._names[best]

    def test_a_point_next_to_the_date_line_finds_a_place_across_it(self, index: PlaceIndex) -> None:
        east = index.nearest(-16.5, 179.9)
        west = index.nearest(-16.5, -179.9)
        assert east is not None and west is not None
        assert east.country_code == "FJ" and west.country_code == "FJ"

    def test_an_invalid_point_gets_none(self, index: PlaceIndex) -> None:
        assert index.nearest(95.0, 0.0) is None
        assert index.nearest(0.0, 200.0) is None


class TestCommuneApi:
    @pytest.mark.asyncio
    async def test_the_request_and_the_response_fields(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[{"nom": "Mane"}])

        name = await lookup_commune(
            _MANE_LAT, _MANE_LON, trace_id="t", client=_client(httpx.MockTransport(handler))
        )

        assert name == "Mane"
        (request,) = seen
        assert str(request.url).startswith(COMMUNES_URL + "?")
        assert request.url.params["lat"] == "43.938000"
        assert request.url.params["lon"] == "5.755500"
        assert request.url.params["fields"] == "nom"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"nom": "Mane"}),
            httpx.Response(200, text="not json"),
            httpx.Response(500, json=[{"nom": "Mane"}]),
            httpx.Response(429),
        ],
    )
    async def test_a_bad_answer_gets_none(self, response: httpx.Response) -> None:
        transport = httpx.MockTransport(lambda request: response)
        assert await lookup_commune(1.0, 1.0, trace_id="t", client=_client(transport)) is None

    @pytest.mark.asyncio
    async def test_a_timeout_gets_none(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("slow", request=request)

        transport = httpx.MockTransport(handler)
        assert await lookup_commune(1.0, 1.0, trace_id="t", client=_client(transport)) is None


class TestResolvePlace:
    @pytest.mark.asyncio
    async def test_a_french_point_gets_the_commune_from_the_api(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"nom": "Mane"}])

        place = await resolve_place(
            _MANE_LAT, _MANE_LON, trace_id="t", client=_client(httpx.MockTransport(handler))
        )

        assert place is not None
        assert (place.city, place.country, place.source) == ("Mane", "France", "geo.api.gouv.fr")
        assert place.distance_km is None

    @pytest.mark.asyncio
    async def test_seeded_negative_an_api_failure_falls_back_to_cities500(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ConnectError("down", request=request)

        place = await resolve_place(
            _MANE_LAT, _MANE_LON, trace_id="t", client=_client(httpx.MockTransport(handler))
        )

        assert len(calls) == 1
        assert place is not None
        assert (place.city, place.country, place.source) == (
            "Mane",
            "France",
            "geonames_cities500",
        )
        assert place.distance_km is not None and place.distance_km < 2

    @pytest.mark.asyncio
    async def test_a_point_outside_france_never_calls_the_api(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=[{"nom": "Wrong"}])

        place = await resolve_place(
            *_NEW_YORK, trace_id="t", client=_client(httpx.MockTransport(handler))
        )

        assert calls == []
        assert place is not None
        assert (place.city, place.country_code, place.source) == (
            "New York City",
            "US",
            "geonames_cities500",
        )

    @pytest.mark.asyncio
    async def test_the_default_client_is_the_guarded_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No client given: the call goes through ``create_guarded_http_client``."""
        built: list[dict[str, object]] = []

        def fake_factory(**kwargs: object) -> httpx.AsyncClient:
            built.append(kwargs)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[{"nom": "Mane"}]))
            )

        monkeypatch.setattr(places, "create_guarded_http_client", fake_factory)
        place = await resolve_place(_MANE_LAT, _MANE_LON, trace_id="t")

        assert place is not None and place.source == "geo.api.gouv.fr"
        assert built == [{"timeout": places.API_TIMEOUT_SECONDS}]

    @pytest.mark.asyncio
    async def test_a_blocked_host_falls_back_to_cities500(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A guard refusal is an ``httpx.RequestError``: the local place stands."""
        from personal_agent.security import DomainGuard, GuardMode, create_guarded_http_client

        guard = DomainGuard(
            cache_path=Path("unused.json"), mode=GuardMode.ALLOWLIST, allowlist=frozenset()
        )
        monkeypatch.setattr(
            places,
            "create_guarded_http_client",
            lambda **kw: create_guarded_http_client(guard=guard, **kw),
        )

        place = await resolve_place(_MANE_LAT, _MANE_LON, trace_id="t")

        assert place is not None and place.source == "geonames_cities500"

    @pytest.mark.asyncio
    async def test_a_missing_index_gets_none_and_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(places, "_index", None)

        def broken(*_: object) -> PlaceIndex:
            raise OSError("no file")

        monkeypatch.setattr(places, "load_index", broken)
        assert await resolve_place(_MANE_LAT, _MANE_LON, trace_id="t") is None
