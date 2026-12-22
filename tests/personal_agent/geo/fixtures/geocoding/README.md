Recorded answers of the Open-Meteo geocoding API (`/v1/search?name=<name>&count=100`), taken on
2026-12-22 for FRE-1940. One request per name, sequential. The files keep every result and the
fields that `personal_agent.geo.geocoding` reads (`name`, `admin1` to `admin4`, `country`,
`country_code`, `latitude`, `longitude`, `population`, `feature_code`). The names are well-known
cities. Do not add a name from a person's own area.

What the records show (the numbers behind `CLEAR_RATIO`):

| Request | Largest | Next with the same name | Ratio |
|---|---|---|---|
| Paris | Paris, Ile-de-France, 2,138,551 | Paris, Texas, 24,782 | 86 |
| London | London, England, 8,961,989 | London, Ontario, 422,324 | 21 |
| Portland | Portland, Oregon, 652,503 | Portland, Maine, 66,881 | 9.8 |
| Georgetown | Georgetown, Guyana, 235,017 | Georgetown, Texas, 63,716 | 3.7 |
| San Jose | San Jose, California, 997,368 | San Jose, Costa Rica, 335,007 | 3.0 |
| Valencia | Valencia, Venezuela, 1,619,470 | Valencia, Spain, 824,340 | 2.0 |
| Cambridge | Cambridge, England, 145,674 | Cambridge, Ontario, 129,920 | 1.1 |
| Springfield | Springfield, Missouri, 170,188 | Springfield, Massachusetts, 154,341 | 1.1 |

Other facts that the code relies on:

- The first hit is not the largest place (Valencia: Spain first, Venezuela larger).
- `population` is missing for many places (Munich: Germany and North Dakota have it, most of the others do not).
- `name` can differ from the request: "Köln" (written with the umlaut) returns "Cologne"
  first, and "Washington" returns "Washington D.C." first (feature code `PPLC`).
- "Lisbonne" is not translated: it returns a hamlet of that name in Belgium.
- Feature codes other than settlements and areas occur in the list (airports, hills, parks).
