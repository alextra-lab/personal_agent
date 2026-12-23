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

How the rules use them (`personal_agent.geo.geocoding`):

- **Large city.** A population winner of at least 100,000 inhabitants wins from anywhere: Paris,
  London and Portland, Oregon (and Rome, Santiago, Munich). Below that line, a place that is
  clearly nearest to the position of the turn (within 50 km) wins first, so a person who names a
  small place gets the one nearby.
- **Clearly larger.** At least 5 times the next place. The cut sits between Georgetown (3.7) and
  Portland (9.8).
- **No figure.** A missing population is not zero. When the next place has no figure, the
  winner needs at least 15,000 inhabitants of its own. Munich is decided (1,505,005 against
  202 and unknown figures). "Roma" is not (14,259 against 10,223, and many places without a
  figure): the lookup asks.

Other facts that the code relies on:

- The first hit is not the largest place (Valencia: Spain first, Venezuela larger).
- `population` is missing for many places (Munich: Germany and North Dakota have it, most of the others do not).
- `name` can differ from the request: "Köln" (written with the umlaut) returns "Cologne"
  first, and "Washington" returns "Washington D.C." first (feature code `PPLC`).
- "Lisbonne" is not translated: it returns a hamlet of that name in Belgium.
- Feature codes other than settlements and areas occur in the list (airports, hills, parks).

## FRE-1962: "Frankfurt" and 20 more towns with a smaller namesake

Taken on 2026-12-23: one request per name (`count=100`, default language, generic user agent), and
one for "Frankfurt" with `language=de`. The files keep the eligible settlements (the feature codes
that the lookup reads) whose name is the request or begins with it, and the same fields as above.
The names are well-known cities.

The geocoder lists Frankfurt am Main under a longer name than the request, next to a locality
named exactly "Frankfurt" in Bavaria without a population. A match on the exact name found only
the locality, and the region "Hesse" matched nothing. A longer name now counts when the request
is followed by a parenthesis or a locative word ("am", "an", "im", "upon", "sur" and the like).
"Richmond Hill", "Santiago de Cuba", a district or an airport do not count. The region
"Hessen" is the local name: the lookup asks again in the language of the country, and only when
the English region matched nothing. The geocoder writes regions in English by default.

Choice by name alone, before and after (no position, no region):

| Request | Before | After |
|---|---|---|
| Frankfurt | Frankfurt, Bavaria (no population) | Frankfurt am Main, Hesse (650,000), names Frankfurt (Oder) and Frankfurt, Bavaria |
| Freiburg | Freiburg im Breisgau, matched as "name differs" | Freiburg im Breisgau, by population |
| Newcastle | asks: NSW, KwaZulu-Natal, Washington | asks: NSW, KwaZulu-Natal, Newcastle upon Tyne |
| Birmingham, Hamburg, Berlin, Manchester, Athens, Dublin, Moscow, Alexandria, Perth, Sydney, Oxford, Boston, Vienna, Naples, Halle | the largest place, by population | the same |
| Richmond, Victoria, Toledo | asks | asks |
