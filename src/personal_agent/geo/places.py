"""Name a town for a stored position (FRE-1813).

Two sources, both checked once, when the PWA stores a position:

* France: ``GET https://geo.api.gouv.fr/communes?lat=..&lon=..`` (API Découpage Administratif,
  free, no key). It returns the commune that contains the point, from the official boundaries.
  Fields used: ``nom`` (the commune name). Parameters used: ``lat``, ``lon``, ``fields=nom``
  and ``format=json``. A point that is in no commune gets ``[]``.
* Everywhere else, and when the API fails: the nearest place in GeoNames ``cities500``
  (licence CC BY 4.0, credit: GeoNames, https://www.geonames.org). The table ships in the
  image as ``data/cities500.tsv.gz`` (name, latitude, longitude, country code; sorted by
  latitude). ``scripts/build_geonames_cities500.py`` builds it. Its SHA-256 is pinned below
  and checked on every load.

The API gets a position only when the nearest local place is in France. The call has a short
timeout. Any failure falls back to the local place. ``get_location`` never calls the API: for
a position that was stored before this change it may name the town from the local table only.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import math
from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import httpx

from personal_agent.security import create_guarded_http_client
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

PlaceSource = Literal["geo.api.gouv.fr", "geonames_cities500"]

#: GeoNames snapshot of 2026-12-05. The upstream file changes every day, so the repository pins
#: the compact files that the build script writes, not the download.
CITIES_FILE: Final = "cities500.tsv.gz"
COUNTRIES_FILE: Final = "countries.tsv"
EXPECTED_SHA256: Final[dict[str, str]] = {
    CITIES_FILE: "fd421aa0d2697eb431be773e1818e60267075b2b33b297af131e67abbb9a3586",
    COUNTRIES_FILE: "e7994815e84024e9d933bd0f18f865892985cc7747d4eb7926cf60b2d56888c4",
}
DATA_DIR: Final = Path(__file__).resolve().parent / "data"

COMMUNES_URL: Final = "https://geo.api.gouv.fr/communes"
API_TIMEOUT_SECONDS: Final = 3.0

#: A place farther than this from the point is not "near" it (open sea, polar regions).
MAX_DISTANCE_KM: Final = 100.0
_FIRST_RADIUS_KM: Final = 10.0
#: One degree of latitude is at least this long, so a band of radius/this degrees holds every
#: point within the radius.
_MIN_KM_PER_DEGREE_LAT: Final = 110.0
_EARTH_RADIUS_KM: Final = 6371.0088
_FRANCE: Final = "FR"


@dataclass(frozen=True)
class Place:
    """A named place for a position.

    Args:
        city: Place or commune name.
        country: Country name, when known.
        country_code: ISO 3166 country code, when known.
        source: Where the name came from.
        distance_km: Distance from the position to the place, in km. ``None`` for a commune
            from the API, because the position is inside it.
    """

    city: str
    country: str | None
    country_code: str | None
    source: PlaceSource
    distance_km: float | None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance between two points in km.

    Args:
        lat1: Latitude of the first point, in degrees.
        lon1: Longitude of the first point, in degrees.
        lat2: Latitude of the second point, in degrees.
        lon2: Longitude of the second point, in degrees.

    Returns:
        Distance in km.
    """
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


class PlaceIndex:
    """The cities500 rows, sorted by latitude, with a nearest-place search.

    The search takes the rows inside a latitude band and scans them with the haversine
    distance. The band grows until it holds a place that is closer than the band radius, so the
    answer is the true nearest place. A latitude band has no wrap-around at +-180 degrees of
    longitude.

    Args:
        names: Place names, in latitude order.
        lats: Latitudes, ascending.
        lons: Longitudes, in the same order.
        codes: Country codes, in the same order.
        countries: Country name by country code.
    """

    def __init__(
        self,
        names: list[str],
        lats: array[float],
        lons: array[float],
        codes: list[str],
        countries: dict[str, str],
    ) -> None:
        """Hold the parallel columns."""
        self._names = names
        self._lats = lats
        self._lons = lons
        self._codes = codes
        self._countries = countries

    def __len__(self) -> int:
        """Return the number of places."""
        return len(self._names)

    def country_name(self, code: str | None) -> str | None:
        """Return the country name for a code.

        Args:
            code: ISO 3166 country code.

        Returns:
            The name, or ``None`` when the code is unknown.
        """
        return self._countries.get(code) if code else None

    def nearest(
        self, latitude: float, longitude: float, max_km: float = MAX_DISTANCE_KM
    ) -> Place | None:
        """Return the nearest place within ``max_km``.

        Args:
            latitude: Latitude in degrees.
            longitude: Longitude in degrees.
            max_km: Largest distance that counts as near.

        Returns:
            The nearest place, or ``None`` when no place is within ``max_km``.
        """
        if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
            return None
        radius = min(_FIRST_RADIUS_KM, max_km)
        while True:
            band = radius / _MIN_KM_PER_DEGREE_LAT
            lo = bisect_left(self._lats, latitude - band)
            hi = bisect_right(self._lats, latitude + band)
            best_index = -1
            best_km = math.inf
            for i in range(lo, hi):
                km = haversine_km(latitude, longitude, self._lats[i], self._lons[i])
                if km < best_km:
                    best_km, best_index = km, i
            if best_index >= 0 and best_km <= radius:
                code = self._codes[best_index]
                return Place(
                    city=self._names[best_index],
                    country=self.country_name(code),
                    country_code=code,
                    source="geonames_cities500",
                    distance_km=round(best_km, 1),
                )
            if radius >= max_km:
                return None
            radius = min(radius * 3, max_km)


def _checked_bytes(name: str, directory: Path) -> bytes:
    """Read a data file and check its SHA-256.

    Args:
        name: File name in ``directory``.
        directory: The data directory.

    Returns:
        The file bytes.

    Raises:
        ValueError: When the checksum differs from the pinned one.
    """
    data = (directory / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != EXPECTED_SHA256[name]:
        raise ValueError(f"checksum mismatch for {name}")
    return data


def load_index(directory: Path = DATA_DIR) -> PlaceIndex:
    """Load and check the place table. This blocks, so call it off the event loop.

    Args:
        directory: The directory that holds the two data files.

    Returns:
        The place index.

    Raises:
        ValueError: When a file differs from its pinned checksum.
        OSError: When a file cannot be read.
    """
    cities = gzip.decompress(_checked_bytes(CITIES_FILE, directory)).decode("utf-8")
    country_lines = _checked_bytes(COUNTRIES_FILE, directory).decode("utf-8").splitlines()
    countries = dict(line.split("\t", 1) for line in country_lines if line)
    names: list[str] = []
    codes: list[str] = []
    lats = array("d")
    lons = array("d")
    interned: dict[str, str] = {}
    for line in cities.split("\n"):
        name, lat, lon, code = line.split("\t")
        names.append(name)
        lats.append(float(lat))
        lons.append(float(lon))
        codes.append(interned.setdefault(code, code))
    return PlaceIndex(names, lats, lons, codes, countries)


_index: PlaceIndex | None = None
_index_lock: asyncio.Lock | None = None


async def get_place_index() -> PlaceIndex | None:
    """Return the process-wide place index, loading it on first use.

    Returns:
        The index, or ``None`` when the files are missing or fail the checksum.
    """
    global _index, _index_lock
    if _index is not None:
        return _index
    if _index_lock is None:
        _index_lock = asyncio.Lock()
    async with _index_lock:
        if _index is None:
            try:
                _index = await asyncio.to_thread(load_index)
            except (OSError, ValueError) as exc:
                log.error("place_index_unavailable", error=str(exc))
                return None
    return _index


async def lookup_commune(
    latitude: float,
    longitude: float,
    *,
    trace_id: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Ask the API Découpage Administratif for the commune that contains a point.

    Args:
        latitude: Latitude in degrees.
        longitude: Longitude in degrees.
        trace_id: Trace id for log correlation.
        client: Client to use. By default a guarded client with a short timeout.

    Returns:
        The commune name, or ``None`` on any failure or when the point is in no commune.
    """
    params = {
        "lat": f"{latitude:.6f}",
        "lon": f"{longitude:.6f}",
        "fields": "nom",
        "format": "json",
    }
    try:
        if client is not None:
            response = await client.get(COMMUNES_URL, params=params)
        else:
            async with create_guarded_http_client(timeout=API_TIMEOUT_SECONDS) as guarded:
                response = await guarded.get(COMMUNES_URL, params=params)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning(
            "place_commune_lookup_failed",
            trace_id=trace_id,
            error_type=type(exc).__name__,
        )
        return None
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        name = payload[0].get("nom")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


async def nearest_local_place(latitude: float, longitude: float) -> Place | None:
    """Name the nearest place from the local table only. It never uses the network.

    Args:
        latitude: Latitude in degrees.
        longitude: Longitude in degrees.

    Returns:
        The nearest place, or ``None``.
    """
    index = await get_place_index()
    if index is None:
        return None
    return index.nearest(latitude, longitude)


async def resolve_place(
    latitude: float,
    longitude: float,
    *,
    trace_id: str,
    client: httpx.AsyncClient | None = None,
) -> Place | None:
    """Name the place of a position that the PWA stores. It never raises.

    The nearest local place comes first. Only when it is in France does the API get the
    position. The commune from the API wins. When the API fails, the local place stands.

    Args:
        latitude: Latitude in degrees.
        longitude: Longitude in degrees.
        trace_id: Trace id for log correlation.
        client: Client for the API call, for tests. By default a guarded client.

    Returns:
        The place, or ``None`` when nothing is near.
    """
    try:
        index = await get_place_index()
        local = index.nearest(latitude, longitude) if index is not None else None
        if local is None or local.country_code != _FRANCE:
            return local
        commune = await lookup_commune(latitude, longitude, trace_id=trace_id, client=client)
        if commune is None:
            return local
        return Place(
            city=commune,
            country=local.country,
            country_code=_FRANCE,
            source="geo.api.gouv.fr",
            distance_km=None,
        )
    except Exception as exc:
        log.warning("place_resolution_failed", trace_id=trace_id, error_type=type(exc).__name__)
        return None
