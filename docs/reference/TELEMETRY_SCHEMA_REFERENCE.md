# Telemetry schema reference (FRE-1897)

One generated file lists, for each data source that the skills and tools read, the field names, the
types, and the values of the fields that hold a small closed set. A scheduled check compares the
file with the live schema.

| Item | Where |
|---|---|
| The file (never edit by hand) | `config/schema_reference/telemetry_schema_reference.yaml` |
| The rule: which fields may list values, and the personal-data screen | `src/personal_agent/observability/schema_reference/policy.py` |
| The generator | `uv run python -m scripts.monitors.generate_schema_reference` |
| The scheduled check | `BrainstemScheduler`, once a day (`AGENT_SCHEMA_REFERENCE_CHECK_*`) |
| The check's reports | `agent-monitors-schema-reference-YYYY-MM` (one document per run) |

Stage 2 (FRE-1898) tests how the model receives the reference. This stage changes no tool
description, skill or prompt.

## Sources

| Source id | Read from |
|---|---|
| `elasticsearch/<family>` | `agent-*` mappings, one source per index family (`agent-logs`, `agent-topology`, each monitor, the captures, insights) |
| `postgres/<table>` | the `public` schema of the application database |
| `neo4j/node/<Label>`, `neo4j/relationship/<TYPE>` | the schema procedures of Neo4j (read transactions) |
| `tempo/span` | the tag search of the Tempo query API, over the last 7 days (retention is 14) |
| `event_names_in_code` | the string constants of `telemetry/events.py` |

## The closed-set rule

A field lists its values only when all four conditions hold. The file header states them.

1. The field is on the allow-list of its source (`CLOSED_SET_FIELDS`). Low cardinality alone never
   admits a field: in a one-owner system the personal fields (a city, a time zone, a display name)
   have the fewest values, and a free-text field can have a handful of values too.
2. The field has at most 60 distinct values in the window (30 days). `event_type` may have 1000.
   Over the cap, the field keeps its name and type and says `values_omitted: over_cap`.
3. The value is an identifier: at most 80 characters, no white space.
4. The value does not look like personal data: an e-mail address, a path, a coordinate pair, an IP
   address, a host name, a URL or a UUID. The field counts the values that it leaves out in
   `values_dropped`.

A reader without privilege on a table leaves the field with `values_omitted: unreadable`.

To list the values of a new field: read what the field holds, add its name to `CLOSED_SET_FIELDS`,
regenerate, and read the diff of the file.

## Regenerate

Run the generator with read-only credentials where possible: the Elasticsearch user of the process
(`AGENT_ELASTICSEARCH_USERNAME`, `AGENT_ELASTICSEARCH_PASSWORD`), a Postgres DSN in the environment
variable that `--pg-dsn-env` names, the Neo4j settings and `--tempo-url`. Tempo is not published on
the host: pass the address of the Tempo container on the compose network.

The script refuses to write when a store cannot be read (exit 70) or when the personal-data scan
finds anything (exit 1). A partial file would delete that store's sources from the reference.

## The check

Each run reads the live schema, compares it with the committed file and writes one document. Its
`status` is `clean`, `drift` or `reference_unreadable`. `partial: true` means that a store could not
be read: its sources were not compared.

The document lists:

* sources, fields, types and values that the file holds and the live schema lacks, and the reverse.
  Tempo is add-only: its window moves, so a name that it no longer returns proves nothing;
* every field with two or more types in one index family (`type_clashes`), at every run;
* the names of the `search_logs` allow-list (`ALLOWED_FIELDS`) that no live mapping holds.

Lists hold at most 50 names each. The counts are complete.

## What the check cannot see

A type clash between **indices** shows in the mappings (two months map one field with two types).
A clash **inside one index** does not: Elasticsearch maps the field once, rejects the documents of
the event that writes another type, and keeps no record of the rejection. The `since`, `errors` and
`refused` faults of FRE-1896 were of this kind. Catching them needs a runtime record of each
rejected write, or a check of each event's field types in the code against the live mapping.

## How to fix a clash (FRE-1896, FRE-1904)

Rename the field in the event that holds the minority type. Do it in code only, and pick a name that no
mapping and no other event uses (check it against this reference). One name then holds one type: a
number keeps its name, a flag goes in `<name>_flag`, a text in `<name>_text`, a list in a name of its
own. An event that Elasticsearch rejects is recorded by event name and field in
`agent-monitors-es-write-failures` (FRE-1899).

The reference joins types over all monthly indices. After a rename, the old type pair stays in the
file until the old months leave under the retention policy, so a fixed clash does not vanish from the
next regeneration. Regenerate after each renamed event has written once: a live field that the file
lacks reports as drift.
