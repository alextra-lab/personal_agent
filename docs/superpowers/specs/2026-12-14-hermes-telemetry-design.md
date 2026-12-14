# Hermes telemetry, phase 1: logs and usage into Seshat's telemetry backend — design

Date: 2026-12-14 · Status: proposed (design spike of FRE-1854, step 1; no code, no config change) · Author: builder of FRE-1854 · Next: the `second-opinion` review by master, then the build (step 2).

Related: `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md`, `docs/superpowers/specs/2026-12-13-hermes-webapp-design.md`, `docs/guides/ES_SECURITY.md` (FRE-361), `docs/reference/LIBRARY_UPDATES.md`.

## Intent

The owner compares Hermes with Seshat. The comparison needs the Hermes logs and the Hermes usage in the shared stack, with no identifiers. The gate of phase 1 (strategy "Seshat and Hermes", Decided list, 2026-12-13): "Hermes turns appear in Grafana with no identifiers."

Out of scope (phase 3): traces, the comparison dashboard, a Hermes rating.

Pinned versions that this design uses: Hermes `seshat-hermes:1.0.3` (v1.0.3), Filebeat 8.19.0 (`Dockerfile.filebeat`), Elasticsearch 8.19.25, Grafana 13.1.10, Docker Engine 29.8.2, Docker Compose 5.5.1.

## Summary

```
hermes container (project `hermes`)                        project `seshat` (docker-compose.cloud.yml)
  Python logging  -> /opt/data/logs/agent.log   ─┐
  usage hook (new) -> /opt/data/logs/usage/       │  volume hermes_hermes_data,
                      usage.jsonl                 ├─ subpath `logs`, read-only ─►  filebeat-hermes (new, profile `hermes-telemetry`)
  /opt/data/sessions, .env, config, keys   ◄── NOT mounted                          1. replace: UUID, phone, group id
                                                                                    2. guard: drop the event if one still matches
                                                                                    3. parse, drop all Filebeat metadata
                                                                                    4. user `filebeat_hermes`, create_doc only
                                                                                       ▼
                                                                          hermes-telemetry-YYYY-MM  (ILM 123 d, dynamic: strict)
                                                                                       ▼  user `grafana_es` (read)
                                                                          Grafana: datasource + one "Hermes turns" dashboard
```

Hermes only writes files. It reaches no Seshat datastore. The anti-goal of the Hermes design stays true.

## Measured facts

Each fact below was measured on 2026-12-14. Nothing was read from a live Hermes log or from the live Hermes volume. Hermes was inspected with `docker run --rm --network none` on the pinned image. The volume tests used scratch volumes and scratch project names, and all of them were removed (see "Measurement log").

| # | Fact | How measured |
|---|------|--------------|
| M1 | Hermes writes `agent.log` (INFO+, everything), `errors.log` (WARNING+), `gateway.log` (gateway loggers) in `$HERMES_HOME/logs`. Rotation is stdlib `RotatingFileHandler`, 5 MB and 3 backups by default (`hermes_logging.py:381-440`). `errors.log` and `gateway.log` hold only lines that `agent.log` holds too. | Source, and a scratch run of `setup_logging(mode="gateway")` |
| M2 | The line format is `%(asctime)s %(levelname)s[ <session>] %(name)s: %(message)s`. `asctime` has milliseconds and no zone. The `[session]` part exists only inside a conversation. | Scratch run of the real logging code |
| M3 | `asctime` is UTC, also with `timezone: "Europe/Paris"` in `config.yaml`. The image has no `TZ` and `/etc/localtime` is UTC. The compose file sets no `TZ`. | Scratch run with that config |
| M4 | Files are uid 10001, mode 0644. Directories are mode 0755. | `ls -ln` in the scratch run |
| M5 | Hermes already redacts. `RedactingFormatter` masks a phone number to its first 4 and last 4 characters (`+155****4567`). It does **not** touch a UUID, an `ACI:`/`PNI:` prefixed id, a group id, or a session key. | Scratch run; `agent/redact.py:750,1477` |
| M6 | Identifiers reach the INFO+ lines. 71 call sites at INFO or above format a `session_key`, `chat_id`, `user_id`, `sender` or similar. One example is `logger.warning("Unauthorized user: %s on %s", source.user_id, ...)` (`gateway/run_inbound.py:244`). A session key has the form `agent:<ns>:signal:dm:<number or UUID>`. A group id is a 44-character base64 string. | Source (`grep`, single-line calls only, so a lower bound) |
| M7 | Free text also reaches INFO+ lines. 134 call sites format a `[:N]` slice or `%r`. 10 of them print error text, for example `Detail: %s` with 500 characters (`gateway/run.py:2880`). At DEBUG, one line prints 50 characters of a message (`plugins/platforms/signal/adapter.py:502`) and one prints the first 8 characters of a group id (`:512`). | Source (lower bound) |
| M8 | A processor that fails does not drop the event. Filebeat 8.19.0 passes the **original, unredacted** event on. Test: a `replace` with `fail_on_error: true` on a missing field let 12 of 12 lines out, with the UUID in them. The same chain with a final `drop_event` on the UUID pattern let 0 of 12 out. | Filebeat 8.19.0 in a scratch container, `output.console` |
| M9 | `replace` is global (every match in the line). `dissect` and `multiline` parse the Hermes format, also with a traceback. `timestamp` with `timezone: UTC` gives the right `@timestamp`. `decode_json_fields` works for the usage file. A float epoch loses its fraction in `decode_json_fields` (`1.7657064e+09`). An integer in milliseconds with layout `UNIX_MS` keeps it. | Same scratch container |
| M10 | Filebeat adds `agent.id` and `agent.ephemeral_id`, which are UUIDs, and `host.*`, `input.*`, `log.*`, `ecs.*`. `drop_fields` removes all of them. | Same scratch container |
| M11 | A volume `subpath` mount of the `logs` folder works with Docker 29.8.2. The container sees only that folder. `..` is not the volume root. `.env` and `sessions/` of the volume are not reachable. A write fails with "Read-only file system". A missing subpath stops the container start with an error that names the path. | Scratch volume, Filebeat 8.19.0 image |
| M12 | A Compose file may name a volume of another project (`external: true`, `name:`). With the volume **missing**: `docker compose config` exits 0, with and without a profile on the service. `docker compose up -d` (all services) **fails** ("external volume ... not found") when the service has no profile. It **works** when the service has a profile that is not enabled. `up -d <service>` and `--profile <p> up -d` fail fast and name the volume. Naming a profiled service enables its profile. `config --services` does not list a profiled service. A `up -d` without the profile leaves a running profiled container alone. `up -d --dry-run` shows the same difference, so it is a CI-safe proof. | Scratch projects, missing and present volume |
| M13 | `make up` with no `SERVICE` runs `docker compose up -d` for all services and then `scripts/setup-elasticsearch.sh`. The eval stack uses the same file (`-p seshat-eval -f docker-compose.cloud.yml -f docker-compose.eval.yml`). `docker-compose.cloud.yml` has no `profiles:` today. | `Makefile`, compose files |
| M14 | The ES roles are in `docker/elasticsearch/security-roles.json`. `seshat_gateway`, `grafana_es` and `seshat_tools_ro` all cover `agent-*` and `user-turn-ratings-*`. `filebeat_caddy` covers `caddy-access-*` with `create_doc` and `auto_configure`. A `create_doc` user cannot set a document id (403). | Source, `docs/guides/ES_SECURITY.md` |
| M15 | The Hermes session store holds, per session, `source` (platform), `model`, `billing_provider`, input, output, cache read, cache write and reasoning tokens, `api_call_count`, estimated and actual cost, and also `user_id`, `chat_id`, `display_name`, `title`, `origin_json`. | `persistence/sqlite/_schema_ddl.py` |
| M16 | A Filebeat container read the scratch logs with about 60 MB of cgroup memory and 140 MB of process RSS in a 15-second run. Host memory was 9.4 GB available. | `docker run` metrics |
| M17 | A shell hook runs synchronously. `_callback` calls `_spawn` and waits for the process (`agent/shell_hooks.py:546`). The hook runs in the gateway process tree, outside the Podman sandbox. A Python script that reads one payload and appends one line takes 24 to 29 ms per call (`python -I -S`, `python -I`; 20 calls each). | Scratch container |

## Decisions

### D1. The shipper

**Decision.** A new service `filebeat-hermes` in `docker-compose.cloud.yml`. It is a **separate** Filebeat process. It sits behind the Compose profile `hermes-telemetry`.

- **Why a separate process.** Filebeat has one output, so it has one credential. Acceptance criterion 3 needs a user that writes only the Hermes index. A second input in the Caddy Filebeat would use `filebeat_caddy`, so that user would need the Hermes index too. That makes `filebeat_caddy` wider, which the ticket forbids.
- **One image, two baked configs.** `Dockerfile.filebeat` copies a second file, `config/filebeat/filebeat-hermes.yml`. The new service sets `entrypoint: ["filebeat","-e","-c","/usr/share/filebeat/filebeat-hermes.yml"]`. The base image keeps its one tag and one digest. A change in either file needs `make rebuild SERVICE=filebeat` or `SERVICE=filebeat-hermes`.
- **Mount.** Exactly one Hermes mount:

  ```yaml
  - type: volume
    source: hermes_data            # external, name ${HERMES_DATA_VOLUME:-hermes_hermes_data}
    target: /var/log/hermes
    read_only: true
    volume:
      subpath: logs
  ```

  This is the pattern that `hermes-signal` already uses (M11). `sessions/` (request dumps with full prompts), `.env`, `config.yaml`, the key store and `cache/` are not reachable.
- **Network.** `cloud-sim` only (it must reach Elasticsearch). It does not join `hermes-net` or `hermes-private`. Hermes does not join `cloud-sim`. No `docker.sock`, no published port.
- **Hardening to try at build time.** `read_only: true` root file system with a `tmpfs` for `/tmp`, `cap_drop: [ALL]`, `no-new-privileges`, `mem_limit: 256m`, `pids_limit`. The logs are world-readable (M4), so Filebeat needs no capability to read them. If a setting stops Filebeat, the build drops that one setting and records why.
- **Registry.** A new named volume `filebeat_hermes_registry_cloud`, so offsets survive a restart. `file_identity` stays `fingerprint` (the 8.19 default). A file smaller than 1024 bytes is not read until it grows. A rotated file is not read twice.
- **What it reads.** `agent.log` and `agent.log.[0-9]` (a rotated file, in case Filebeat was down across a rotation), and `usage/usage.jsonl` with `usage.jsonl.[0-9]`. It does **not** read `gateway.log` and `errors.log` (subsets of `agent.log`, M1: shipping them would store each line two or three times), `gateway-stdio.log`, or `curator/` (skill text).
- **Missing volume (acceptance criterion 4).** The volume belongs to project `hermes`. The profile is what keeps every Seshat command working when it is missing (M12). The variable has a default and no `:?`: `name: ${HERMES_DATA_VOLUME:-hermes_hermes_data}`.
- **Start.** `docker compose -f docker-compose.cloud.yml up -d --no-deps filebeat-hermes` (naming the service enables the profile). Master runs it once after the setup and the bootstrap (see "Deploy order"). The container has `restart: unless-stopped`, so a reboot starts it again. A full `make up` never starts or stops it.

**Rejected.**

1. A second `filestream` input in the existing Filebeat: see above (one credential).
2. The shipper in the Hermes compose project, on `seshat_cloud-sim`: the Hermes compose header says Hermes must not join `cloud-sim`, and the ES password would need a new path into project `hermes` (today only `hermes` reads `.env.hermes`). It would also make the Hermes project depend on a second Seshat network.
3. The service without a profile: `make up` and every `docker compose up -d` fail while the Hermes volume does not exist (M12, measured).
4. Compose creates the volume itself, or a bind mount of the Docker volume path on the host: a second owner for the Hermes data, or a mount outside Docker's control. Neither is needed.
5. `gateway.log` and `errors.log` as extra inputs: duplicates (M1).

### D2. The index

**Decision.** One family `hermes-telemetry-YYYY-MM`, client-chosen monthly name (FRE-1036 convention). Events carry `hermes.kind` = `log` or `usage`.

- **Name outside `agent-*`.** `seshat_gateway`, `grafana_es` and `seshat_tools_ro` match `agent-*` (M14). A name like `agent-hermes-*` would let the gateway write the Hermes index, and would let the Seshat model read Hermes data through `es-read`. That breaks the rule that Seshat and Hermes share no data. `hermes-telemetry-*` matches none of the existing role patterns.
- **Template and ILM, through `scripts/setup-elasticsearch.sh` only (ADR-0128).** New files `docker/elasticsearch/hermes-telemetry-index-template.json` and `docker/elasticsearch/hermes-telemetry-ilm-policy.json`. The policy copies `caddy-access-ilm-policy.json`: warm forcemerge at 32 d, delete at **123 d** (the monthly floor, `tests/scripts/test_es_templates.py` line 671). The script gets a `put_resource` for the policy and a `put_and_apply_template` for the template, after the Caddy block. `tests/scripts/test_es_templates.py` already globs `*-index-template.json` and `*ilm-policy.json`, so its tables get one row each.
- **Mapping.** `dynamic: strict`. A field that nobody mapped makes Elasticsearch reject the event (HTTP 400, Filebeat drops it). This is a second net behind the filter: a new field cannot carry an identifier into the index. Fields: `@timestamp` (date); `hermes.kind`, `.level`, `.logger`, `.session`, `.turn`, `.platform`, `.model`, `.provider`, `.finish_reason`, `.aux_task` (keyword); `hermes.message` (`text`, with a sub-field `raw` of type `wildcard`); `hermes.ts_ms` (long); `hermes.api_duration` (float); `hermes.input_tokens`, `.output_tokens`, `.cache_read_tokens`, `.cache_write_tokens`, `.reasoning_tokens`, `.api_call_count` (integer). The `raw` sub-field exists so that the check "UUID pattern returns 0 hits" can use a `regexp` query over the whole message (a `text` field splits a UUID at the hyphens, so a regexp on it proves nothing).
- **User and role.** User and role `filebeat_hermes`: cluster `monitor`; index `hermes-telemetry-*` with `create_doc` and `auto_configure` only (the pattern of `filebeat_caddy`). The password is `ES_FILEBEAT_HERMES_PASSWORD` in `/opt/seshat/.env`. The compose entry reads it with `${ES_FILEBEAT_HERMES_PASSWORD:-}` (never `:?`). An empty value gives a 401. Filebeat keeps its offset and retries (`docs/guides/ES_SECURITY.md`).
- **Read grant.** `grafana_es` gets `read`, `view_index_metadata`, `monitor` on `hermes-telemetry-*`. No other role changes. A static test checks that every role other than `filebeat_hermes` and `grafana_es` matches no `hermes-telemetry-*` name (with `fnmatch`). `seshat_tools_ro` has no grant, so the Caddy `es-read` proxy cannot reach the index even if a route allowed it.
- **Order.** The template must exist before the first write. `auto_configure` lets the user create the index, and an index created before the template gets default mappings. So the order is: setup script, bootstrap script, then the shipper.

**Rejected.**

1. `agent-hermes-*` (shared wildcard, see above).
2. `hermes-*` with no change to `grafana_es`: Grafana cannot read it, so criterion 5 fails.
3. Two families (`hermes-logs`, `hermes-usage`): two templates, two policies and two grants for data of the same age and retention. One family with `hermes.kind` is simpler. Revisit if the log volume grows far beyond the usage volume.
4. Widen `filebeat_caddy`: forbidden by the ticket, and it would break the one-user-per-client rule.
5. `dynamic: true` (like `caddy-access-*`): it has a guard for header keys. Hermes has no such need, and strict mapping is the safer default here.

### D3. The identifier filter

**Decision.** The filter runs **in the Filebeat config**, before the output, on the raw line. It has four layers.

1. **Scrub (`replace`, global, on `message`, before any parse).** Patterns (RE2, no lookbehind):
   - UUID, case-insensitive: `(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}` → `<uuid>`. This also removes the id behind an `ACI:` or `PNI:` prefix, and a UUID inside a session key or inside a usage `session` value.
   - Phone number: `\+[0-9][0-9*]{5,}` → `<phone>`. This covers E.164 and the partly masked form that Hermes writes (M5). It also removes a version suffix such as `+20260901`. That loss is accepted.
   - Signal group id: `[A-Za-z0-9+/_-]{43}=` → `<groupid>` (32 bytes in base64, standard or URL-safe).
2. **Guard (`drop_event`, right after the scrub).** The event is dropped if `message` still matches any of the three patterns. M8 shows why this layer exists: a failing processor lets the original line through. The guard is also the target of the seeded negative.
3. **Parse, then drop everything else.** `dissect` splits the line into `hermes.ts`, `hermes.level`, `hermes.session`, `hermes.logger`, `hermes.message`. `timestamp` sets `@timestamp` from `hermes.ts` (`timezone: UTC`, M3). An event that did not parse (no `hermes.level` for a log, no `hermes.model` for a usage row) is dropped. `drop_fields` removes `agent`, `ecs`, `host`, `input`, `log`, `fields` and the raw `message` (M10). Only the scrubbed `hermes.*` text can reach Elasticsearch.
4. **Strict mapping** (D2) rejects any field that the filter did not plan.

**Session id.** Hermes mints `YYYYMMDD_HHMMSS_<hex>` ids for a gateway session. This is not a UUID and not a person's identifier. It stays as `hermes.session`, because "usage per session" needs it. An id of another shape (for example a UUID of a client session) is scrubbed by layer 1.

**Level pin.** The managed overlay pins `logging.level: INFO`. Hermes reads `logging.*` through the effective config, so the overlay applies (`hermes_logging.py:1057`). It keeps the DEBUG lines of M7 (message text, group id prefixes) off the disk.

**Residual risk (to be accepted by the owner, or reduced).** The filter is a deny list. It removes the three identifier shapes. It does **not** remove: contact display names; the free text that INFO+ lines print (M7: error excerpts of up to 500 characters, `%r` of values); a partial group id that is shorter than 43 characters. These lines are in the local Hermes logs today. They would now also be in `hermes-telemetry-*`, which only `filebeat_hermes` and `grafana_es` can read. The build must not claim "no personal data", only "no UUID, phone number or Signal group id". See open question O1.

**Tests (acceptance criterion 1).**

- **L1, CI-safe, always runs.** A Python test loads the `replace` and guard patterns from `config/filebeat/filebeat-hermes.yml` (so the config is the single source), applies them to seeded lines, and asserts that none of the three seeded values remains. Seeded values: `123e4567-e89b-42d3-a456-426614174000` (also upper case, and with `ACI:` and `PNI:`), `+15551234567`, `+155****4567`, `agent:main:signal:dm:+15551234567`, `ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd012=`. **Seeded negative:** the same test runs with the `replace` block removed and asserts that the guard pattern **does** match every seeded line (so the guard would drop it), and with both removed it asserts that every seeded value is still present. A test that cannot fail is not a test. It fails on `main` because the file does not exist.
- **L2, static.** The config has the processors in the right order (scrub, guard, parse, drop_fields), `fail_on_error: true`, and no `agent.id` path.
- **L3, end to end, skips when `docker` or the pinned image is missing (never pulls).** The test runs Filebeat 8.19.0 with `output.console` on a fixture folder, as in M8 and M9. It uses a fixture that real Hermes logging wrote in a scratch run (seeded identifiers only). It asserts: zero identifier shapes in the output; `@timestamp` equals the line time; a traceback is one event; the event has no `agent`, `host`, `log` or `input` field; and the control config without the scrub lets the seeded values through.

**Rejected.**

1. **A Python tail-and-clean service before Filebeat.** One more process with file access, and a second place to keep the patterns. Filebeat can do it (M8, M9).
2. **Filtering in Elasticsearch** (ingest pipeline). The identifier would already have crossed the boundary. It would also need `manage_pipeline` rights, which no client role has.
3. **Relying on Hermes redaction** (`security.redact_secrets`). It keeps part of a phone number and ignores UUIDs and group ids (M5).
4. **Redaction without the guard.** M8: a processor error leaks the line.
5. **An allow list of loggers** (ship only lines from chosen loggers). Safer for free text, but it hides the errors that the comparison wants. It is the fallback in O1.

### D4. Usage

**Decision.** A Hermes **shell hook** on `post_api_request` (and on `post_auxiliary_call`, see below) writes one JSON line per model call to `/opt/data/logs/usage/usage.jsonl`. The same shipper reads it (D1). This is the "log path into ES" that the ticket prefers, and it meets the gate. It needs no new credential and no write path into Postgres.

**What I checked first: Hermes's own ways to export usage.**

| Route | What it gives | Verdict |
|-------|---------------|---------|
| `hermes insights --days N --source S` | Human text. Aggregate over a period. | No per-session data, no machine format |
| `hermes usage --json` | Account limits of a provider (Codex, Anthropic, OpenRouter). | Not Hermes's own usage |
| Webapp `GET /api/analytics/usage`, `/api/analytics/models` | `daily` and `by_model` totals, `skills`, `tools`. | Aggregates per day and model. No session, no platform |
| Webapp `GET /api/sessions` | One row per session with the token counters and the model. | The rows also carry `user_id`, `chat_id`, `display_name`, `title`, `origin_json` (only `system_prompt` and `model_config` are stripped; `_SESSION_LIST_HEAVY_FIELDS`). It needs a signed-in Webapp session, and a route from the exporter into `hermes-net`. The counters are cumulative, so an exporter would need state, and a `create_doc` user cannot update a document |
| `hermes sessions export` | JSONL, Markdown, HTML, trace. | Holds the transcripts |
| `hermes monitoring` (OTLP) | Gateway health and redacted diagnostics. | Its own help says: no usage analytics. It belongs to phase 3 (traces) |
| Direct read of the session store | Everything in M15. | A private store, and it needs the whole `hermes_data` volume (with the keys). Forbidden |
| **Shell hook `post_api_request` / `post_auxiliary_call`** | One event per model call: `session_id`, `platform`, `model`, `provider`, `usage` (input, output, cache read, cache write, reasoning tokens), `api_duration`, `started_at`, `finish_reason`, `api_call_count`. | **Chosen.** A documented extension point (`VALID_HOOKS`, `hooks:` in `config.yaml`, `hermes hooks`) |

`hermes hooks test` sends a synthetic payload. It showed `extra.usage`, `extra.platform`, `extra.model`, `extra.started_at`, `extra.api_duration`, `extra.finish_reason` and `extra.api_call_count`. It is partial: it has no `turn_id`, `response` or `assistant_message`. The real payload comes from `agent/turn_response_intake.py:80-115`. It **does** carry `response` and `assistant_message` (the reply text), `base_url` (a deployment address) and a `turn_id` of the form `<session>:<uuid4>:<hex8>`. So the script must copy only what it needs.

**The script (`docker/hermes/usage-hook.py`, mounted read-only at `/opt/usage-hook.py`).**

- **Allow-list projection.** It builds the row from named fields and nothing else. It never reads `response`, `assistant_message`, `base_url`, `tool_input`, `cwd`. Fields: `session`, `turn`, `platform`, `model`, `provider`, `ts_ms` (integer ms, M9), `api_duration`, `finish_reason`, the five token counters, `api_call_count`, and `aux_task` for an auxiliary call. A prototype with a payload that held reply text and a UUID wrote a row with neither.
- **`turn` is a hash.** `sha256(turn_id)[:12]`. The real `turn_id` holds a uuid4, which the filter would erase. A hash of it is a stable per-turn key that cannot be turned back into the UUID.
- **Not shipped:** cost. The hook payload has no cost. Hermes computes it in its own store. Hermes runs on a local model today, so cost is zero or unknown, and Seshat's `api_costs` table is not touched. If a paid model is used later, cost needs its own decision (see O4).
- **Never blocks, never fails loud.** Any exception ends with exit code 0 and no output. A hook runs synchronously inside the model loop (M17), so the script is small: `python -I -S`, standard library only, 24 to 29 ms per call. The hook `timeout` is 5 seconds (the default is 60).
- **Write.** One `write()` of one line (under 4 KB) on a file opened with `O_APPEND`: lines do not interleave.
- **Rotation.** Under an `flock` on `usage/.lock`: when the file is above 5 MB, rename `usage.jsonl.2` to `.3`, `.1` to `.2`, and the file to `.1`. The shipper reads `usage.jsonl.[0-9]`, so a rotation does not lose a line.
- **Auxiliary calls.** Title and compression calls use tokens too, and Hermes does not add them to the session counters. `post_auxiliary_call` has the same payload shape plus `aux_task` (`agent/auxiliary_hooks.py`). The design includes it, one more hook entry. If the build finds that its payload has no usage, it drops this event and says so in the PR.

**How the hook is allowed to run.**

- A shell hook needs consent per exact `(event, command)` pair (`agent/shell_hooks.py`, `shell-hooks-allowlist.json`). Do **not** use `hooks_auto_accept`, `HERMES_ACCEPT_HOOKS` or `--accept-hooks`: they approve every hook in the config, also one that someone adds later.
- `hermes-config` (the root one-shot) copies a committed file `docker/hermes/shell-hooks-allowlist.json` to `/opt/data/shell-hooks-allowlist.json`, with owner 10001 and mode 0600, at every `up`, like `config.yaml`. The file holds one entry per event with the exact command string. The format is read from `agent/shell_hooks.py:792` (`event`, `command`, `approved_at`, `script_mtime_at_approval`).
- `docker/hermes/managed-config.yaml` pins `hooks.post_api_request`, `hooks.post_auxiliary_call` and `logging.level`. The overlay merges per leaf and "sibling keys stay user-controlled" (`managed_scope.py:187`). So a user can still **add** another event key. That hook does not run: it is not in the allowlist, and Hermes skips it with a warning. The allowlist is the control, not the overlay. `docker/hermes/check-overlay.py` gets the new keys, and a new test compares the command in `config.yaml`, the overlay and the allowlist (the three copies must be equal, like the existing overlay test).
- The hook runs as uid 10001 in the Hermes process tree, **outside** the Podman sandbox. A takeover of Hermes already reaches `/opt/data`, so the hook adds no reach. The same statement as in `managed-config.yaml` applies: a shell in the container can edit anything under `/opt/data`; the control against that is FRE-1841.

**Rejected.**

1. The Webapp `/api/sessions` poll and the `sessions export` command: they return identifiers or transcripts, and they need a credential for Hermes from the Seshat side.
2. A Python plugin: it runs inside the gateway process, so a bug in it can stop Hermes. The shell hook runs in its own process and fails open.
3. A read-only exporter on the session store: it needs the whole data volume, and a Postgres write credential on the Hermes side is a boundary change that the ticket asks us to avoid.
4. A per-day `insights` export: no session, no platform, human text.
5. Parsing token counts from `agent.log`: no INFO line carries them (checked: no `logger.info` of usage in `agent/` or `gateway/`).

### D5. Grafana

**Decision.** The smallest view that shows Hermes turns: one datasource and one dashboard.

- **Datasource** in `config/grafana/provisioning/datasources/datasources.yaml`: name `Elasticsearch - hermes-telemetry`, uid `es-hermes-telemetry`, index `hermes-telemetry-*`, `timeField: "@timestamp"`, `logMessageField: "hermes.message"`, `logLevelField: "hermes.level"`, user `grafana_es`, password `$GRAFANA_ES_PASSWORD` (no new Grafana secret). Grafana reads provisioning at start only, so master restarts Grafana after the deploy.
- **Dashboard** `config/grafana/dashboards/hermes_turns.json`, four panels, all on the new datasource:
  1. Turns over time, by platform: unique count of `hermes.turn` where `hermes.kind: usage`.
  2. Tokens over time, by model: sums of input, output and cache read tokens.
  3. Table per session: `hermes.session`, calls, sum of tokens, last time.
  4. Logs: WARNING and above, with `hermes.message`.
- The build creates and exports the dashboard with the `create-visualization` skill (built in the Grafana UI with Playwright, then exported; no hand-written JSON), and it goes through its create, scrutinize and iterate loop.

**Rejected.** A Postgres panel on `api_costs` (that is Seshat's own ledger, and Hermes writes nothing to Postgres). Extending an existing dashboard (they all use `agent-*` datasources). A Kibana view (Grafana is the view tool that the stack already uses).

## Acceptance criteria and how the build proves them

| AC | Proof in the build | Fails on `main` because |
|----|--------------------|-------------------------|
| 1. A log line with a UUID, a phone number and a Signal id leaves none in the output | L1 (Python, CI-safe, patterns read from the YAML) with the seeded negative; L3 (real Filebeat 8.19.0, skips without docker). Test file: `tests/scripts/test_filebeat_hermes_filter.py` | `config/filebeat/filebeat-hermes.yml` does not exist |
| 2. The shipper mounts only the Hermes logs folder, read-only | `tests/scripts/test_filebeat_hermes_compose.py` renders `docker-compose.cloud.yml --profile hermes-telemetry config` (like `test_filebeat_compose_service.py`) and asserts: the service has exactly one volume of type `volume` from `hermes_data` with `subpath: logs`, `read_only: true`; its other mounts are only the registry volume; no bind mount; no `docker.sock`; networks `["cloud-sim"]` only. A second test asserts `hermes` has no `cloud-sim` and the shipper has no `hermes-net`. A live check in the PR: a scratch run of M11 | The service does not exist |
| 3. The new ES user can write only the Hermes index | In `tests/scripts/test_es_security_static.py`: `filebeat_hermes` is in `CLIENT_USERS`; its role has one index entry, names `["hermes-telemetry-*"]`, privileges exactly `{create_doc, auto_configure}`; no role other than `filebeat_hermes` and `grafana_es` matches a `hermes-telemetry-` name (`fnmatch`); the bootstrap script lists the user, reads `ES_FILEBEAT_HERMES_PASSWORD`, and refuses a short value without printing it (the existing refusal tests, parametrised); the gateway compose block blanks the new name. **Master checks live** with the user's credential: `POST hermes-telemetry-<yyyy-mm>/_doc` returns 201; the same to `caddy-access-<yyyy-mm>` and `agent-logs-<yyyy-mm>` returns 403; a search returns 403; an explicit document id returns 403 | The role and the user do not exist |
| 4. `docker compose -f docker-compose.cloud.yml config` works when the Hermes volume does not exist | In the same compose test: with `HERMES_DATA_VOLUME` set to a name that does not exist, `config` exits 0 with and without the profile, and `up -d --dry-run` (no profile) exits 0 (M12: the unprofiled control fails). The test also pins `profiles: ["hermes-telemetry"]` and rejects `${...:?}` in the service and the volume | No change to prove; the pin and the control are the new part |
| 5. After the deploy: turns in Grafana, no identifier, usage per session shows tokens | Master (see "After the deploy") | not a build test |

Other tests in the build: the template and ILM rows in `test_es_templates.py` (123 d, `dynamic: strict`, the `raw` wildcard sub-field, `hermes-telemetry-*` is the only pattern); the hook script (golden payload in, one row out, no reply text, no UUID, `turn` is 12 hex, exception gives exit 0 and no output, rotation, a payload with a float `started_at`); the three-copy equality of the hook command and the allowlist; the `hermes` service has no `TZ` (M3), and the Filebeat `timestamp` processor says `UTC`.

## Build list (step 2)

New: `config/filebeat/filebeat-hermes.yml`; `docker/elasticsearch/hermes-telemetry-index-template.json`; `docker/elasticsearch/hermes-telemetry-ilm-policy.json`; `docker/hermes/usage-hook.py`; `docker/hermes/shell-hooks-allowlist.json`; `config/grafana/dashboards/hermes_turns.json`; `tests/scripts/test_filebeat_hermes_filter.py`; `tests/scripts/test_filebeat_hermes_compose.py`; `tests/scripts/test_hermes_usage_hook.py`; fixtures under `tests/scripts/fixtures/hermes_logs/` (synthetic).

Changed: `Dockerfile.filebeat` (second `COPY`); `docker-compose.cloud.yml` (service, registry volume, external volume, gateway blanks `ES_FILEBEAT_HERMES_PASSWORD`); `docker/elasticsearch/security-roles.json` (new role; `grafana_es` read grant); `scripts/es-security-bootstrap.sh` (`USERS`, `load_passwords`, header comment); `scripts/setup-elasticsearch.sh` (policy and template); `config/grafana/provisioning/datasources/datasources.yaml`; `docker/hermes/docker-compose.yml` (`hermes-config` copies the allowlist; the `hermes` service mounts the script); `docker/hermes/config.yaml` and `docker/hermes/managed-config.yaml` (hooks, `logging.level`); `docker/hermes/check-overlay.py`; `.env.example`; `docs/guides/ES_SECURITY.md` (table, files with secrets, flip order); `docker/hermes/README.md` (hook, log paths, runbook); `tests/scripts/test_es_security_static.py`, `tests/scripts/test_es_templates.py`, `tests/scripts/test_caddyfile_es_read.py` (password name lists), `tests/scripts/test_hermes_webapp.py` (overlay equality).

Documents to update: this design, and `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md` (one line: Hermes logs now leave through a read-only subpath).

## Deploy order and what master checks

Order (each step is idempotent):

1. Write `ES_FILEBEAT_HERMES_PASSWORD` to `/opt/seshat/.env` (12 or more characters from `A-Za-z0-9._~+=-`; names only in any output).
2. Run `scripts/setup-elasticsearch.sh` (policy and template). `make up` also does this.
3. Run `scripts/es-security-bootstrap.sh` (role, user, `grafana_es` grant). It checks the login of each user.
4. Deploy Hermes: `cd /opt/seshat/docker/hermes && docker compose -p hermes up -d --build`. This writes the allowlist, mounts the script and pins the overlay. `check-overlay.py` must pass.
5. Rebuild Filebeat (`make rebuild SERVICE=filebeat`: the image has a second config). Start the shipper: `docker compose -f docker-compose.cloud.yml up -d --no-deps filebeat-hermes`.
6. Restart Grafana (datasource provisioning).

After the deploy, master checks:

- `docker compose -f docker-compose.cloud.yml config` exits 0, and `docker ps` shows `filebeat-hermes` healthy. A `make up` run does not stop it.
- The mount, by name only: the service has one volume mount with subpath `logs` and `ro`. (Never a full `docker inspect` of a Hermes container.)
- With the user `filebeat_hermes`: the write and refusal checks of acceptance criterion 3.
- After one Signal turn (the owner sends one; master never sends a live turn): `hermes-telemetry-<yyyy-mm>` holds `hermes.kind: usage` rows with tokens and `hermes.platform: signal`, and `hermes.kind: log` rows.
- Identifier search (criterion 5): a `regexp` query on `hermes.message.raw` for the UUID pattern, one for `\+[0-9][0-9*]{5,}`, and one for the group id pattern, each with `size: 0`. All must return 0 hits. Also a `query_string` search for the UUID pattern in the whole document. A `regexp` on `hermes.session` and `hermes.turn` for the UUID pattern returns 0.
- Filebeat's own log shows no flood of `mapper_parsing_exception` (a dropped event means a field was not planned).
- The Hermes log has no `shell hook ... not allowlisted` warning, and the per-call hook time is small (`hermes hooks doctor` runs a synthetic call).
- Grafana: the new dashboard shows turns by platform, tokens by model and the per-session table.

Rollback: stop `filebeat-hermes` (`docker compose -f docker-compose.cloud.yml stop filebeat-hermes`); remove `hooks:` from the three copies and redeploy Hermes; the index and the user stay and can be left, or deleted by the owner. Nothing in Seshat depends on them.

## Open questions

- **O1. Free text in the Hermes log lines (M7).** The filter removes the three identifier shapes only. Is that enough for the owner? If not, the fallback is an allow list of loggers, or only WARNING+ lines. This changes layer 3 of D3 and nothing else.
- **O2. Auxiliary calls.** Included by default (D4). If the owner wants only the main turns, remove the second hook entry.
- **O3. CI.** L3 needs Docker and the Filebeat image. The tests skip without them, as `test_filebeat_compose_service.py` does. Master should say whether CI has Docker, so that L3 is a gate and not only a local proof.
- **O4. Cost.** Not shipped (D4). If Hermes moves to a paid model, the comparison needs the cost per session. The designed path would be a read of the Webapp `/api/sessions` (identifiers) or a hook that computes cost from Hermes's own pricing table. Both need a separate ticket.
- **O5. The volume name.** `hermes_hermes_data` is Compose's project prefix plus the volume key. A change of the project name or of the key in `docker/hermes/docker-compose.yml` breaks the shipper. The `HERMES_DATA_VOLUME` variable and a test that compares the default with `name:` + key in the Hermes compose file contain the risk.
- **O6. A Hermes upgrade.** The hook payload and the log format are Hermes internals that can change. `docker/hermes/check-bump.py` already checks a bump. The build adds the hook golden test to it, so a bump that changes the payload fails there and not in production.

## Measurement log

Done on 2026-12-14. Names of scratch objects start with `fre1854`. All were removed at the end. `docker ps -a`, `docker volume ls` and `docker network ls` show no `fre1854` object. No production container, volume, database or index was touched. No `docker compose -p hermes config` and no full `docker inspect` of a Hermes container ran.

- Hermes source and logging: `docker run --rm --network none --entrypoint sh seshat-hermes:1.0.3 -c '...'` (read-only reads of `/opt/hermes`; a scratch `HERMES_HOME` under `/tmp` for the logging run, the hook runs and the latency run).
- Volume tests: scratch project `fre1854own` (owner volume with synthetic logs and a fake secret file) and scratch project `fre1854cons` (consumer, with and without a profile, with a present and a missing volume).
- Filter tests: Filebeat 8.19.0 (`docker.elastic.co/beats/filebeat:8.19.0`, already on the host), `output.console`, no Elasticsearch.
- Seeded values (fake, reserved): `123e4567-e89b-42d3-a456-426614174000`, `+15551234567`, `ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd012=`.

