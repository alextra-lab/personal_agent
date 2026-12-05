#!/usr/bin/env python3
"""Build the compact GeoNames place table that the gateway image ships (FRE-1813).

GeoNames republishes ``cities500.zip`` every day, so the upstream file cannot be pinned by a
checksum. This script keeps the columns that ``personal_agent.geo`` needs, sorts the rows by
latitude, and writes two small files next to the code. The repository pins the output by its
SHA-256 (``EXPECTED_SHA256`` in ``personal_agent/geo/places.py``).

Source (GeoNames export, licence CC BY 4.0, https://www.geonames.org):
  ``cities500.zip`` and ``countryInfo.txt`` from the export/dump directory.
Column layout of the main table: see ``readme.txt`` in that directory (name = column 2,
latitude = 5, longitude = 6, country code = 9; one-based).

Usage:
    python scripts/build_geonames_cities500.py CITIES500_ZIP COUNTRY_INFO_TXT

Prints the SHA-256 of both inputs and of the two outputs. The gzip header time is fixed, so the
same input gives the same bytes.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import sys
import zipfile
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent.parent / "src" / "personal_agent" / "geo" / "data"
CITIES_OUT = OUT_DIR / "cities500.tsv.gz"
COUNTRIES_OUT = OUT_DIR / "countries.tsv"

_NAME, _LAT, _LON, _CC = 1, 4, 5, 8
_MIN_COLUMNS = 9


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_cities(zip_bytes: bytes) -> bytes:
    """Return the compact table: ``name<TAB>lat<TAB>lon<TAB>cc`` per line, sorted by latitude.

    Args:
        zip_bytes: Bytes of ``cities500.zip``.

    Returns:
        The uncompressed table as UTF-8.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        text = archive.read("cities500.txt").decode("utf-8")
    rows: list[tuple[float, float, str, str]] = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < _MIN_COLUMNS or not cols[_CC]:
            continue
        rows.append((float(cols[_LAT]), float(cols[_LON]), cols[_NAME].strip(), cols[_CC]))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    lines = [f"{name}\t{lat:.5f}\t{lon:.5f}\t{cc}" for lat, lon, name, cc in rows]
    return "\n".join(lines).encode("utf-8")


def build_countries(info_text: str) -> bytes:
    """Return ``cc<TAB>name`` per line from ``countryInfo.txt``.

    Args:
        info_text: Text of ``countryInfo.txt``.

    Returns:
        The table as UTF-8.
    """
    lines = []
    for line in info_text.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        lines.append(f"{cols[0]}\t{cols[4]}")
    return "\n".join(sorted(lines)).encode("utf-8")


def main(argv: list[str]) -> int:
    """Write the two output files and print the checksums.

    Args:
        argv: ``[cities500.zip path, countryInfo.txt path]``.

    Returns:
        Process exit code.
    """
    if len(argv) != 2:
        sys.stdout.write(__doc__ or "")
        return 2
    zip_bytes = Path(argv[0]).read_bytes()
    info_bytes = Path(argv[1]).read_bytes()
    cities = build_cities(zip_bytes)
    countries = build_countries(info_bytes.decode("utf-8"))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    gz = gzip.compress(cities, compresslevel=9, mtime=0)
    CITIES_OUT.write_bytes(gz)
    COUNTRIES_OUT.write_bytes(countries)
    row_count = cities.count(b"\n") + 1
    report = [
        f"upstream cities500.zip   sha256={_sha256(zip_bytes)}",
        f"upstream countryInfo.txt sha256={_sha256(info_bytes)}",
        f"{CITIES_OUT.name} sha256={_sha256(gz)} bytes={len(gz)} rows={row_count}",
        f"{COUNTRIES_OUT.name} sha256={_sha256(countries)} bytes={len(countries)}",
    ]
    sys.stdout.write("\n".join(report) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
