# Place data

`cities500.tsv.gz` and `countries.tsv` come from the GeoNames export (`cities500.zip` and
`countryInfo.txt`), fetched on 2026-12-05.

**Credit:** this product includes data from GeoNames, https://www.geonames.org, licensed under
Creative Commons Attribution 4.0 (CC BY 4.0), https://creativecommons.org/licenses/by/4.0/.
GeoNames provides the data "as is", without warranty of accuracy, timeliness or completeness.

`cities500.tsv.gz` keeps four columns of the GeoNames table: name, latitude, longitude and
country code. The rows are sorted by latitude. `countries.tsv` maps a country code to its name.

GeoNames republishes the source file every day, so the repository pins these two derived files,
not the download. `scripts/build_geonames_cities500.py` writes them from the two source files.
The SHA-256 of each file is in `personal_agent/geo/places.py` (`EXPECTED_SHA256`) and in
`config/third_party_inventory.yaml`. The loader and a test check it.

To refresh the data: download the two source files, run the script, copy the printed checksums
into `places.py` and the inventory, and run the tests.
