# Data Lifecycle Management

**Version**: 1.0
**Date**: 2026-02-22
**Phase**: 2.3 (Homeostasis & Feedback)

## Purpose

Automated retention, archival, and cleanup for file-based telemetry and Captain's Log data so that storage stays bounded and the system remains maintainable without manual intervention.

## Scope

- **In scope**: Every folder and root file under the telemetry root (the table below), Elasticsearch log/captains indices, disk usage monitoring.
- **Out of scope**: Neo4j graph and PostgreSQL data are not purged by lifecycle (retention policy exists but `cold_duration=0` means "never delete").

## Retention Policy Rationale

| Data Type | Hot | Warm (archive) | Cold (delete) | Rationale |
|-----------|-----|-----------------|---------------|------------|
| File Logs | 7d | 14d | 30d | Recent logs for debugging; archive then delete to limit size. |
| Task Captures | 14d | 14d | 90d | Hot for consolidation; keep archives 2 weeks then delete after 90d. |
| Reflections | 14d | 14d | 180d | Higher value; keep 6 months then delete. |
| ES indices | — | — | per-family, 123d–365d (30d for `slm-requests`) | Governed entirely by Elasticsearch ILM per family (FRE-1036) — no client-side retention policy or sweep. |
| Neo4j Graph | 365d | 730d | Never | Knowledge graph is long-term; no automated deletion. |

Defaults are defined in `src/personal_agent/telemetry/lifecycle.py` (`RETENTION_POLICIES`). Configuration is via application settings (e.g. `AGENT_DISK_USAGE_ALERT_PERCENT`, `AGENT_DATA_LIFECYCLE_ENABLED`).

## The table of rules for the telemetry root (FRE-1994)

`src/personal_agent/telemetry/retention_table.py` (`FOLDER_RULES`) is the one table. It has one row for every folder and root file that a writer uses under `telemetry/`. Each row has a term or the words "kept on purpose", and a reason. The reason names the code that reads the files. A test (`tests/test_telemetry/test_fre1994_retention_table.py`) reads `src/` and `scripts/` with `ast`. It fails for a writer whose folder has no row. A new writer adds a row in the same change.

| Folder | Term (from the age of the data) | Applied by |
|--------|---------------------------------|------------|
| `logs` | archive after 7 days, delete after 30 days. The files are `current.jsonl` and the rotated `current.jsonl.1` to `.5`. The live file `current.jsonl` is never touched. | lifecycle |
| `captains_log` (`CL-*.json`) | archive after 14 days, delete after 180 days | lifecycle |
| `captains_log/captures` | archive after 14 days, delete after 90 days | lifecycle |
| `user_feedback` | 365 days | lifecycle |
| `graph_quality`, `freshness_review` | 180 days | lifecycle |
| `context_quality`, `error_patterns`, `tool_result_digest`, `within_session_compression` | 90 days | lifecycle |
| `archive` | follows the data type of each archive file | lifecycle |
| `prompt_debug` | 7 days, by the writer (`telemetry/prompt_debug.py`) | own code |
| `feedback_history`, `security`, `evaluation`, `captains_log/es_backfill_checkpoint.json`, `captains_log/archive`, `prefix_start_record.json`, `freshness_tier_snapshot.json` | kept on purpose (state that code reads, or owner data) | none |

### The gate: new and repaired rules only count

`AGENT_TELEMETRY_RETENTION_DELETE_ENABLED` is off by default. While it is off, the new or repaired rules only count and log the files and bytes that they would move or delete. They move and delete nothing. These rules are `logs` (rotated files), every new folder in the table, and the archive files that only the age of the data adds. The rules that work today (Captain's Log captures and reflections, and the purge of their archives by the time of the archive run) run with either value. The owner turns the setting on after the first count. The log events `lifecycle_archive` and `lifecycle_purge` carry `dry_run`, `would_archive_*` and `would_purge_*` while the setting is off.

### Count of each folder

```bash
python -m personal_agent.telemetry.retention_report [--root DIR] [--json]
```

The command prints the number of files and bytes of each folder. It splits the files that are past their term in two: the files that the next purge deletes with the setting as it is now (`deletes`), and the files that only count until the setting is on (`waits`). It prints no file name and no content. It writes nothing. It lists a folder that has no row in the table.

## Archival Process

1. **Trigger**: Daily at 2:00 UTC (scheduler).
2. **Action**: For each file-based data type with `archive_enabled`:
   - List files older than `hot_duration`.
   - Compress each with gzip and write to `telemetry/archive/<data_type>/YYYY-MM/<relative_path>.gz`. The gzip header holds the mtime of the source file: it is the age of the data. A rotated log reuses its name, so an existing archive name gets the source time as a suffix. No archive overwrites another.
   - Remove the original file.
3. **Locations**:
   - File logs: `telemetry/logs/*.jsonl` and the rotated `*.jsonl.N` (not `current.jsonl`) → `telemetry/archive/file_logs/YYYY-MM/...`
   - Captures: `telemetry/captains_log/captures/**/*.json` → `telemetry/archive/captains_log_captures/YYYY-MM/...`
   - Reflections: `telemetry/captains_log/CL-*.json` → `telemetry/archive/captains_log_reflections/YYYY-MM/...`

## Purge Process

1. **Trigger**: Weekly. The slot is Sunday 3:00 UTC. A purge that missed its slot runs at the next hourly tick, on any day. After a restart the scheduler knows no earlier run, so the purge runs at the first tick. A second run is harmless: it only looks at the age of the files.
2. **Action**: For each file-based data type with `cold_duration > 0`: delete files (and archived `.gz`) older than `cold_duration`. The age of an archive file is the age of its data (the gzip header, or the end of the `YYYY-MM` folder for an archive that the old code wrote). An archive of a Captain's Log capture is gone after 90 days from the data, not after about 104 days.
3. **Safety**: Only data past the configured cold age is removed. No purge is performed for policies with `cold_duration=0` (e.g. Neo4j).

Elasticsearch indices are **not** part of this file-based purge — see
[Alignment with Elasticsearch ILM](#alignment-with-elasticsearch-ilm) below. There is no
client-side ES deletion sweep (FRE-1036 retired the last one); every ES family's
retention is enforced entirely by its own ILM policy.

## Disk Usage Monitoring

- **Trigger**: Hourly (scheduler).
- **Action**: Compute disk usage for the telemetry root and emit a lifecycle event. If usage ≥ `disk_usage_alert_percent` (default 80%), emit a `lifecycle_disk_alert` event for alerting.

## Configuration

| Setting | Default | Description |
|---------|---------|--------------|
| `AGENT_DISK_USAGE_ALERT_PERCENT` | 80 | Alert when disk usage exceeds this percent. |
| `AGENT_DATA_LIFECYCLE_ENABLED` | true | Enable scheduled archive, purge, and disk checks. |
| `AGENT_TELEMETRY_RETENTION_DELETE_ENABLED` | false | Let the new or repaired file rules move and delete files. Off: they only count and log. |

Paths are derived from `AGENT_LOG_DIR` (e.g. `telemetry/logs`); telemetry root is the parent of that directory.

## Restoration

- **Archived files**: Stored under `telemetry/archive/<data_type>/`. To restore a file, decompress (e.g. `gunzip -k file.jsonl.gz`) and place back under the original path if needed.
- **Purged data**: Not recoverable; ensure cold durations align with your compliance and debugging needs.

## Observability

All lifecycle operations emit structured telemetry events:

- `lifecycle_disk_check` – disk usage snapshot
- `lifecycle_disk_alert` – usage above threshold
- `lifecycle_archive` – archive run per data type (counts, bytes)
- `lifecycle_purge` – purge run per data type
- `lifecycle_report` – report generation (would-archive/purge counts)

`lifecycle_archive` and `lifecycle_purge` add `dry_run`, `would_archive_count`, `would_archive_bytes`, `would_purge_count` and `would_purge_bytes` for a rule that only counts.

See `personal_agent.telemetry.events` for event name constants.

## Alignment with Elasticsearch ILM

Elasticsearch retention is governed **entirely** by ILM (FRE-1036) — there is no
client-side retention policy or sweep for any ES family. Every in-scope family (`agent-logs`,
`agent-captains-captures[-subagents]`, `agent-captains-reflections`, `agent-monitors-*`,
`agent-topology`, `agent-captains-funnel-events`, `agent-insights`, `user-turn-ratings`) writes a
monthly, dash-separated index (`<family>-YYYY-MM`) directly — the client picks the bucket name,
not a rollover alias. Each family has its own ILM policy under `docker/elasticsearch/
<family>-ilm-policy.json` (`docker/elasticsearch/ilm-policy.json` for `agent-logs` specifically),
wired to its index template in `scripts/setup-elasticsearch.sh`. Policies are retention-only:
`warm` (min_age 32d, forcemerge — chosen so a still-open monthly index is never merged; skipped
for `agent-logs` and `slm-requests`, which have no warm phase) then `delete` (min_age = the family's
retention, 123d–365d depending on family, and 30d for `slm-requests`). No policy has a `rollover` action.

Captain's Log **files** on disk use longer retention (90d / 180d) than they used to be paired
with in ES — `agent-captains-captures` has ES retention of 123d and `agent-captains-reflections` has 180d
(FRE-1036; the 123d floor is the owner rule of 2026-10-03), since the two stores are not interchangeable
copies of the same data (ES is the durable source of truth; the disk copy is not authoritative
alone).

## References

- Implementation: `src/personal_agent/telemetry/lifecycle.py`, `lifecycle_manager.py`
- Scheduler integration: `src/personal_agent/brainstem/scheduler.py` (`_lifecycle_loop`)
- Elastic ILM: `docker/elasticsearch/ilm-policy.json`, `scripts/setup-elasticsearch.sh`
- Plan: `docs/plans/PHASE_2.3_PLAN.md` (Part 2: Data Lifecycle Management)
