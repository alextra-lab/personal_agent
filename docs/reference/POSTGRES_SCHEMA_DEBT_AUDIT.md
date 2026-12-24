# Postgres Schema-Debt Audit — Residue Sweep (FRE-597)

> Source finding: `docs/superpowers/plans/the-following-information-comes-logical-pie.md` §6
> (A2 / DB-1 remainder, follow-on to FRE-591). Column-level definitions live in
> [`SCHEMA_REFERENCE.md`](../guides/SCHEMA_REFERENCE.md) §4 — this doc records the
> keep/drop/document decision per table, not the schema itself.

## `embeddings` — **DROP** (done)

Speculative pgvector table (`docker/postgres/init.sql`, comment: "for future semantic
search"), with an HNSW index, never read or written by any application code. No
SQLAlchemy model, no repository, no raw-SQL reference anywhere in `src/`. Semantic
search was built against Neo4j instead (`personal_agent.memory.embeddings`), bypassing
this table entirely.

Guaranteed empty in every environment (nothing has ever inserted a row), so dropping it
is cheap and safe. Removed from `docker/postgres/init.sql` (fresh installs) and dropped
for existing databases via `docker/postgres/migrations/0024_drop_dead_embeddings_table.sql`.
The `vector` extension itself stays enabled — `artifacts.embedding` still depends on it.

## `captains_log_captures` / `captains_log_reflections` — **DROP** (done, FRE-1351)

Live Captain's Log data goes to **Elasticsearch** and to JSON files on disk, not to these
Postgres tables. No code ever wrote a row (0 rows in production on 2026-12-24). This audit kept
them for two consumers (the joinability walk and `scripts/cleanup_eval_data.py`). Both only read
or deleted rows that did not exist, so FRE-1351 removed both consumers. The tables left
`docker/postgres/init.sql`, and existing databases drop them with
`docker/postgres/migrations/0056_drop_dead_captains_log_tables.sql`. The migration counts the rows
first and stops with an error when a table holds one.

Note for future readers: `telemetry/lifecycle.py` / `lifecycle_manager.py` / `brainstem/scheduler.py`
still use the strings `"captains_log_captures"` / `"captains_log_reflections"` as labels
for the **file-based** JSON archive (`telemetry/captains_log/**/*.json`) and for the Elasticsearch
retention. That code has no Postgres dependency and is documented in
[`DATA_LIFECYCLE.md`](DATA_LIFECYCLE.md). The names are the same, the stores are not.

## `metrics` — **KEEP**, document (write path not yet live)

Schema, SQLAlchemy model (`MetricModel`), and a full repository
(`service/repositories/metrics_repository.py`: `write`, `write_batch`, `query`,
`get_stats`) all exist, but `MetricsRepository` is never imported or instantiated
outside its own module — no live write path. Only other reference is a read from the
joinability diagnostic tool.

Decision: keep — the repository is built and ready, dropping it would discard working
code for no gain, and wiring it into the app is a feature decision (not schema debt)
that's out of this ticket's scope. Flagged here as a candidate for a future ticket if
that observability surface is wanted; not filed speculatively.

## `consolidation_attempts` — confirmed **live**, no action

Write path is real: `second_brain/attempts.py:record_consolidation_attempt` (raw
asyncpg, transactional sequence read + insert), called from four sites in
`second_brain/consolidator.py`. No debt here — included for completeness since the
ticket asked to confirm both `metrics` and `consolidation_attempts` together.

## `api_costs` / cost-gate tables (`budget_policies`, `budget_counters`,
`budget_reservations`) / `route_traces` — **KEEP**, document design intent (don't "fix")

All persist via **raw asyncpg**, deliberately **outside** `service/repositories/`
(which holds `constraint_preferences_repository.py`, `grounding_compliance_repository.py`,
`grounding_enforcement_repository.py`, `metrics_repository.py`,
`session_model_selection_repository.py`, `session_repository.py` as of 2026-10-30; the two
grounding repositories came after this audit):

- `llm_client/cost_tracker.py` (`api_costs`)
- `observability/route_trace/ledger.py` (`route_traces`)
- `cost_gate/gate.py` (`budget_policies` / `budget_counters` / `budget_reservations`)
- `second_brain/attempts.py` (`consolidation_attempts`, same lane)

Each module's own docstring already documents the rationale: the hot path needs a
single transaction with `SELECT ... FOR UPDATE` locks and bulk `UPDATE`s, where the
SQLAlchemy ORM layer adds overhead without benefit, and (for `cost_tracker`/`gate`) an
identity boundary per ADR-0074. All four share a `_normalize_asyncpg_dsn` helper
(`cost_tracker.py`) — a deliberate, parallel "raw asyncpg lane" alongside the
SQLAlchemy repository lane, not an oversight. These are also the most actively
migrated tables in the schema (`0001`, `0002`, `0004`, `0008`, `0009`, `0010`, `0013`,
`0021`, `0022`), consistent with being live and evolving. No corrective change made —
recorded here per the ticket's "document, don't fix" instruction.
