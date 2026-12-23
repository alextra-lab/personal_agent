Recorded Open-Meteo answers for the `weather` tests.

- `forecast_lyon_2026_11_11.json`, `geocode_lyon.json`: FRE-1769, 2026-11-11. Two forecast days.
- `forecast_frankfurt_2026_12_23.json`: FRE-1962, 2026-12-23. The forecast request of the tool
  (current, hourly and daily fields, `timezone=auto`, `forecast_days=3`) for 50.11552, 8.68417
  (Frankfurt am Main, a public place). Three days, 72 hourly rows. It sizes the answer of a
  question about the weather now. The geocoding answers for "Frankfurt" are in
  `tests/personal_agent/geo/fixtures/geocoding` (`frankfurt.json`, `frankfurt_de.json`).

Each file came from one request with a generic user agent. No file holds a personal position.
