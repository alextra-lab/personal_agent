# Hermes telemetry, phase 1: logs and usage into Seshat's telemetry backend — design

Date: 2026-12-14 · Status: proposed, revision 2 (design spike of FRE-1854, step 1; no code, no config change) · Author: builder of FRE-1854 · Next: master reviews, then the build (step 2).

Related: `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md`, `docs/superpowers/specs/2026-12-13-hermes-webapp-design.md`, `docs/guides/ES_SECURITY.md` (FRE-361), `docs/reference/LIBRARY_UPDATES.md`, `src/personal_agent/telemetry/redaction.py`.

Revision 2 applies the ten findings of the second-opinion review and the owner's scope change (parity with Seshat redaction). The changes are listed at the end of the document ("Changes in revision 2").

## Intent

The owner compares Hermes with Seshat. The comparison needs the Hermes logs and the Hermes usage in the shared stack. The gate of phase 1 (strategy "Seshat and Hermes", 2026-12-13): "Hermes turns appear in Grafana".

**The rule (owner, revision 2).** Hermes data gets the same treatment as Seshat data. Seshat applies `redaction.py` to every `agent-logs-*` write. It removes secrets and contact identifiers (an email). It keeps session ids, trace ids, other ids and free text. Hermes gets the same: remove secrets, remove contact identifiers (phone numbers and Signal account identifiers), keep session ids, turn ids, other UUID-shaped values that are not a person's identifier, and free text. The first revision scrubbed every UUID. The reason was that "ES has no login". ES has a login since FRE-361, so the reason is gone.

Out of scope (phase 3): traces, the comparison dashboard, a Hermes rating.

Pinned versions that this design uses: Hermes `seshat-hermes:1.0.3` (v1.0.3), Filebeat 8.19.0 (`Dockerfile.filebeat`), Elasticsearch 8.19.25, Grafana 13.1.10, Docker Engine 29.8.2, Docker Compose 5.5.1.

## Summary

```
hermes container (project `hermes`)                        project `seshat` (docker-compose.cloud.yml)
  Python logging  -> /opt/data/logs/agent.log   ─┐
  usage hook (new) -> /opt/data/logs/usage/       │  volume hermes_hermes_data,
                      usage.jsonl                 ├─ subpath `logs`, read-only ─►  filebeat-hermes (new, profile `hermes-telemetry`)
  /opt/data/sessions, .env, config, keys   ◄── NOT mounted                          1. contact identifiers: replace (context rules)
                                                                                    2. secrets: script, a port of redaction.py
                                                                                    3. guard: drop the event if a shape remains
                                                                                       or a processor failed
                                                                                    4. parse, INFO+ only, drop Filebeat metadata
                                                                                    5. user `filebeat_hermes`, create_doc only
                                                                                       ▼
                                                                          hermes-telemetry-YYYY-MM  (ILM 123 d, dynamic: strict)
                                                                                       ▼  user `grafana_es` (read)
                                                                          Grafana: datasource + one "Hermes turns" dashboard
```

Hermes only writes files. It reaches no Seshat datastore. The anti-goal of the Hermes design stays true.

## Measured facts

Each fact was measured on 2026-12-14. Nothing was read from a live Hermes log or from the live Hermes volume. Hermes was inspected with `docker run --rm --network none` on the pinned image. The volume and Filebeat tests used scratch volumes and scratch project names, and all of them were removed (see "Measurement log").

| # | Fact | How measured |
|---|------|--------------|
| M1 | Hermes writes `agent.log` (INFO+, everything), `errors.log` (WARNING+), `gateway.log` (gateway loggers) in `$HERMES_HOME/logs`. Rotation is stdlib `RotatingFileHandler`, 5 MB and 3 backups by default. `errors.log` and `gateway.log` hold only lines that `agent.log` holds too. | Source, and a scratch run of `setup_logging(mode="gateway")` |
| M2 | The line format is `%(asctime)s %(levelname)s[ <session>] %(name)s: %(message)s`. `asctime` has milliseconds and no zone. The `[session]` part exists only inside a conversation. | Scratch run of the real logging code |
| M3 | `asctime` is UTC, also with `timezone: "Europe/Paris"` in `config.yaml`. The image has no `TZ`. | Scratch run with that config |
| M4 | Files are uid 10001, mode 0644. Directories are mode 0755. **Wrong for the three log files (corrected in the follow-up, see "Changes in the build"):** in managed mode `agent.log`, `errors.log` and `gateway.log` are mode 0660, group 10000. The usage files stay 0644 | `ls -ln` in the scratch run (the scratch run used a file that the test user owned, so it did not see the mode) |
| M5 | Hermes redacts a phone number only: it keeps the first 4 and last 4 characters (`+155****4567`). It does not touch a UUID, an `ACI:`/`PNI:` id, a group id, a session key or a secret. | Scratch run; `agent/redact.py` |
| M6 | A person's identifier reaches INFO+ lines in these contexts (details in "Signal identifiers in the logs"): the session key `agent:<ns>:signal:dm:<chat id>` and `...:signal:group:group:<group id>[:<participant>]`; `signal:<chat id>`; `Unauthorized user: <id>`; `user=`, `chat=`, `sender=`; the signal-cli error dictionary (`uuid`, `number`). | Source of the Signal adapter and the gateway |
| M7 | Free text reaches INFO+ lines: error excerpts of up to 500 characters and `%r` of values. This is the same class of text as the free text that Seshat keeps. | Source (lower bound) |
| M8 | A `replace` processor that fails does not drop the event. Filebeat 8.19.0 passes the **original** event on (12 of 12 lines out). A final `drop_event` guard let 0 of 12 out. | Filebeat 8.19.0, `output.console` |
| M9 | `replace` is global. `dissect` and `multiline` parse the Hermes format, also with a traceback. `timestamp` with `timezone: UTC` gives the right `@timestamp`. A float epoch loses its fraction in `decode_json_fields`; an integer in milliseconds with layout `UNIX_MS` keeps it. | Same container |
| M10 | Filebeat adds `agent.id` and `agent.ephemeral_id`, and `host.*`, `input.*`, `log.*`, `ecs.*`. `drop_fields` removes all of them. | Same container |
| M11 | A volume `subpath` mount of `logs` works with Docker 29.8.2. The container sees only that folder. A write fails with "Read-only file system". A missing subpath stops the container start with an error that names the path. | Scratch volume |
| M12 | A Compose file may name a volume of another project (`external: true`, `name:`). With the volume **missing**: `config` exits 0, with and without a profile. `up -d` of all services **fails** when the service has no profile. It **works** when the service has a profile that is not enabled. `up -d <service>` fails fast and names the volume. Naming a profiled service enables its profile. `config --services` does not list a profiled service. `up -d --dry-run` shows the same difference. | Scratch projects |
| M13 | `make up` with no `SERVICE` runs `docker compose up -d` for all services and then `scripts/setup-elasticsearch.sh`. `docker-compose.cloud.yml` has no `profiles:` today. | `Makefile`, compose files |
| M14 | The ES roles are in `docker/elasticsearch/security-roles.json`. `seshat_gateway`, `grafana_es` and `seshat_tools_ro` cover `agent-*`. `filebeat_caddy` covers `caddy-access-*` with `create_doc` and `auto_configure`. A `create_doc` user cannot set a document id (403). | Source, `docs/guides/ES_SECURITY.md` |
| M15 | The Hermes session store holds per-session token counters and also `user_id`, `chat_id`, `display_name`, `title`, `origin_json`. | `persistence/sqlite/_schema_ddl.py` |
| M16 | A Filebeat container read scratch logs with about 60 MB of cgroup memory and 140 MB of process RSS in a 15-second run. | `docker run` metrics |
| M17 | A shell hook runs synchronously. `_callback` calls `_spawn` and waits. A Python script that reads one payload and appends one line takes 24 to 29 ms per call. | Scratch container |
| M18 | **The Filebeat `script` processor (the goja engine)** supports lookahead, backreferences, function replacers and the `i` flag. It does **not** support lookbehind, possessive quantifiers, atomic groups, or the `u` flag. The error text says "Invalid regular expression (re2)": the engine is RE2-compatible with lookahead and backreferences added. | Probe script in Filebeat 8.19.0 |
| M19 | **A JavaScript port of the 13 detectors of `redaction.py` gives the same output as `redact_text`** on a 20-line corpus (passwords, flags, bearer, basic, connection string, GitHub, AWS, Slack and `sk-` tokens, JWT, private key, email, JSON and dict forms, and near misses such as `max_tokens=4096`). 20 of 20 lines equal. The port runs 40,000 lines (3.3 MB) in under 8 seconds of wall time, start included. The JWT detector needed a run-splitting form because goja has no lookbehind. | Prototype in the scratchpad, Python `redact_text` as the reference |
| M20 | **A `script` processor that throws, or that hits its `timeout`, does not drop the event.** The original line goes on, and Filebeat adds `error.message`. A `drop_event` with `when: has_fields: ["error.message"]` drops both cases. | Filebeat 8.19.0, a script with `throw` and one with `while(true)`, `timeout: 300ms` |
| M21 | **File identity and small files.** With no `file_identity` setting, Filebeat 8.19.0 reads files of 40, 100 and 308 bytes. With `file_identity: fingerprint` at the default length 1024, it reads none of these three. With fingerprint length 64 it reads the 100-byte and 308-byte files, and not the 40-byte file. (The first revision said the default is fingerprint. It is not.) | Filebeat 8.19.0, three file sizes, three settings |
| M22 | **Lifecycle with the profile off** (scratch project, a plain service and a profiled service). `stop`, `start`, `restart`, `build` and `up -d --build` with no service name leave the profiled container untouched. `down` and `down --remove-orphans` leave it **running**. With a named network, `down` prints "Resource is still in use" for the network and keeps it. The next `up -d` reuses it. `up -d --no-deps --build <service>` builds and recreates the profiled container (new image id). `up -d --build` without the name leaves the old image id: **a config fix never reaches the running shipper by the normal deploy path**. | Scratch projects `fre1854cons`, `fre1854net` |
| M23 | `COMPOSE_PROFILES=hermes-telemetry` in the environment makes `config --services` list the shipper. The same value in `.env` would enable it for every command, and then a missing Hermes volume breaks every `up -d` (M12). | Scratch project |
| M24 | **Hook failure paths** (`agent/shell_hooks.py`, run in the image with a scratch home). A missing script: WARNING `shell hook failed (event=... command=...): command not found`, result `None`. A script that runs past its timeout: the process tree is killed, WARNING `shell hook timed out after 1.01s`, result `None`, the callback returned after the timeout. A script that exits non-zero: WARNING `shell hook exited 3 (...); stderr=<first 400 characters of stderr>`. **Hermes writes the hook's stderr into `agent.log`.** The payload is not logged. | Scratch run of `_make_callback` |
| M25 | `post_api_request` is called from the agent loop in `agent/turn_response_intake.py` on the turn's executor thread (`run_sync`), not on the asyncio event loop. A slow hook delays that turn by its run time, once per model call. It does not block other chats. The default hook timeout is 60 s, the maximum 300 s. | Source |
| M26 | **Hook registration.** `register_from_config(cfg)` in the image, with a scratch home that holds the allowlist: both listed hooks register; a third hook that is not listed is skipped with a warning; with `hooks_auto_accept: true` all three register (control). Consent is a match on the exact `(event, command)` pair. | Scratch run in the image |
| M27 | **`script_mtime_at_approval` is not used at run time.** Registration checks only the pair (M26). Only `hermes hooks doctor` compares the mtime, and only when the entry holds a value. An entry with `null` never shows drift. A checkout mtime cannot break the hook. | Source (`hermes_cli/hooks.py`) and M26 |
| M28 | Loggers that Hermes pins to WARNING: `httpx`, `httpcore`, `urllib3`, `openai`. **Not pinned:** `aiohttp.access` (the access log of Hermes's own HTTP servers: a request line can hold a query string). Hermes names the account in the request URL of signal-cli (`...?account=%2B15551234567`). So the encoded forms of a phone number must be scrubbed. | Source |
| M29 | `slm-requests-*` (`docker/elasticsearch/slm-requests-index-template.json`) takes one document per call to the Mac model server. Hermes model traffic goes through Caddy to the same server, so it **probably already writes** one document per Hermes backend call there: tokens in and out, cache tokens, decode time, status. It has no platform, no Hermes session, no turn. A builder cannot query the live index. Master checks with a count query (see "After the deploy"). If the documents exist, they are a cross-check of the usage rows, not a replacement: the usage rows carry session, platform and auxiliary task. | Source of the template and the compose routing |
| M30 | `agent.log` has no usage line: no INFO line carries token counts. | Source |

## Signal identifiers in the logs

How a person's identifier appears, from the source of the Signal adapter (`plugins/platforms/signal/adapter.py`), the session code (`gateway/session.py`) and a scan of the single-line INFO+ log calls of the gateway and the adapter that print a person-id variable (31 of them print the id after a plain word, not after a `name=` label; almost all of them print a session key):

| Form | Where | Rule that removes it |
|------|-------|----------------------|
| DM `chat_id` and `user_id` = `sourceNumber or sourceUuid or source`, so a phone number **or** an account UUID | every context below | phone rules, and the context rules |
| Session key `agent:<ns>:signal:dm:<chat_id>` | most `... session %s`, `... for %s` log calls (the id follows a word, not a label) | context: the segment after `signal:dm:` |
| Session key `agent:<ns>:signal:group:group:<group id>[:<participant>]` | same calls | context: the segment after `signal:group:` |
| `signal:<chat_id>` | `Sent restart notification to %s:%s`, `Forwarded update prompt to ...` | context: after `signal:` |
| `Unauthorized user: <user_id> on signal` | `gateway/run_inbound.py:244` | context: the label |
| `user=<id>`, `chat=<id>`, `sender=`, `source=`, `account=` | adapter and gateway | context: the label |
| `ACI:<uuid>`, `PNI:<uuid>`, `u:<username>.<nn>` | service-id prefixes (`_is_signal_service_id`) | context: the prefix |
| `'uuid': '<uuid>'`, `'number': '+15551234567'`, `'recipientAddress'` | `Signal RPC error (%s): %s` prints the signal-cli error dictionary | context: the key name; phone rules |
| `group:<base64 id>` and a 44-character group id | group chat ids | context, and the length rule |

**Bare account UUIDs, with no context (report for the owner).** The Hermes log calls always put the id after a label, a prefix, a key name or a session key. I found no Hermes log call that prints an account UUID alone. One path remains: the **text of an error from signal-cli**. `logger.log(fail_level, "Signal RPC error (%s): %s", method, err)` (`adapter.py:627`) and `"Signal RPC %s failed: %s", method, e` print text that signal-cli wrote. That text is a Java message, for example "Unregistered user 123e4567-...", and Hermes does not control it. A UUID in such a sentence has no label that the filter can use. Under the owner's rule (no blanket UUID scrub) this leaks. It is the same kind of residual risk as free text in Seshat logs. The mitigation is small: the dictionary form of the same error is covered (key `uuid`), and the build adds one rule for the words `user`, `recipient`, `number`, `contact` followed by a UUID. A bare UUID after other words stays. The test corpus holds this case as an **expected leak** (documented, not asserted away).

## Decisions

### D1. The shipper

**Decision.** A new service `filebeat-hermes` in `docker-compose.cloud.yml`. It is a **separate** Filebeat process. It sits behind the Compose profile `hermes-telemetry`.

- **Why a separate process.** Filebeat has one output, so it has one credential. Acceptance criterion 3 needs a user that writes only the Hermes index. A second input in the Caddy Filebeat would use `filebeat_caddy`, which would then need the Hermes index too. The ticket forbids a wider `filebeat_caddy`.
- **Image layout (finding 3).** `Dockerfile.filebeat` becomes a multi-stage file with one `FROM ...@sha256:...` line (`AS base`). Two stages follow: `caddy` (the content of today's file, unchanged, the last stage, so it stays the default) and `hermes` (copies `filebeat-hermes.yml` and the redaction script; own entrypoint). Both compose services set `build.target` explicitly. A change to a Hermes file does not rebuild or recreate the Caddy Filebeat, and the digest bump (`LIBRARY_UPDATES.md`) stays in one place. A test checks that both stages build from `base` and that `pinned_in` in `config/third_party_inventory.yaml` still names `Dockerfile.filebeat`.
- **A fix must reach the running container (M22).** The profile hides the shipper from every deploy path, and the config is baked into the image. So the design adds:
  - `make rebuild-filebeat-hermes` (fixed compose file and service, like `rebuild-pwa`): it computes `sha256` over the Hermes config files, passes it as `HERMES_FILEBEAT_CONFIG_SHA` (build argument, label `seshat.config-sha256`, default `unset`), then runs `build` and `up -d --no-deps --build filebeat-hermes`. M22 shows that this form replaces the container.
  - `make check-filebeat-hermes`: compares the label of the running container (`docker inspect --format '{{ index .Config.Labels "seshat.config-sha256" }}'`, names only) with the hash of the files in git. It exits 1 on a difference or on `unset`.
  - Never set `COMPOSE_PROFILES` in `.env` (M23). `.env.example` gets a comment, and a test fails if `.env.example` or the compose file sets it.
- **Mount.** Exactly one Hermes mount, in the long form:

  ```yaml
  - type: volume
    source: hermes_data            # external, name ${HERMES_DATA_VOLUME:-hermes_hermes_data}
    target: /var/log/hermes
    read_only: true
    volume:
      subpath: logs
  ```

  `sessions/` (request dumps with full prompts), `.env`, `config.yaml`, the key store and `cache/` are not reachable (M11). Every new bind in the Hermes compose file uses the long form with `create_host_path: false`.
- **Network.** `cloud-sim` only. It does not join `hermes-net` or `hermes-private`. No `docker.sock`, no published port.
- **Hardening to try at build time.** `read_only: true` with a `tmpfs` for `/tmp`, `cap_drop: [ALL]`, `no-new-privileges`, `mem_limit: 256m`, `pids_limit`. If one setting stops Filebeat, the build drops that setting and records why.
- **Registry and file identity (M21).** A new named volume `filebeat_hermes_registry_cloud`. The input sets `file_identity.fingerprint` with `prospector.scanner.fingerprint.length: 64` and `offset: 0`. The default length (1024) would not read a file below 1024 bytes, and one usage row is about 330 bytes. A file below 64 bytes is not read until it grows. The usage row starts with `ts_ms`, so the first 64 bytes differ between files.
- **What it reads.** `agent.log` and `agent.log.[0-9]`, and `usage/usage.jsonl` with `usage.jsonl.[0-9]`. It does not read `gateway.log` and `errors.log` (subsets of `agent.log`, M1), `gateway-stdio.log` or `curator/`.
- **Backlog (finding 5).** At first start the shipper reads `agent.log` and its backups, up to 20 MB, written before the shipper existed. **The backlog ships, through the same filter.** Only INFO and above leaves (layer 4 below), so DEBUG lines of any age stay out. The history of the comparison starts at the first Hermes line on disk.
- **Missing volume (criterion 4).** The profile keeps every Seshat command working when the volume is missing (M12). The variable has a default and no `:?`.
- **Start, stop and the harness switch (finding 3).** FRE-1852 (PR #1557, merged into `main`: `infrastructure/scripts/harness.sh` and `tests/scripts/test_harness_switch.py`) pins every service of `docker-compose.cloud.yml` into the lists PLATFORM, SESHAT or HERMES, in a test. `filebeat-hermes` fits none of them: it must not be in PLATFORM, because `harness.sh up` with no name starts every PLATFORM service and a missing Hermes volume would fail the whole command (M12). The design adds a fourth list, `ADDONS=(filebeat-hermes)`, to `harness.sh`, and the test becomes `cloud == PLATFORM | SESHAT | ADDONS`. Behaviour: `harness.sh up` (no name) never starts an add-on; `harness.sh up filebeat-hermes` starts it (naming enables the profile); `switch hermes` starts it after the Hermes project is up (the volume exists then); `switch seshat` leaves it running (nothing is written, so it is idle); `status` lists it. `make up` and `make down` do not start or stop it (M22). `harness.sh` is on `main` now, so the build changes it and its test in the same pull request (open question O7).
- **Restart policy.** `restart: unless-stopped`. A reboot starts it again.

**Rejected.**

1. A second `filestream` input in the existing Filebeat: one credential only.
2. The shipper in the Hermes compose project: Hermes must not join `cloud-sim`, and the ES password would need a new path into project `hermes`.
3. The service without a profile: `make up` fails while the Hermes volume does not exist (M12).
4. Compose creates the volume, or a host bind mount of the Docker volume path: a second owner for the Hermes data, or a mount outside Docker's control.
5. `gateway.log` and `errors.log` as extra inputs: duplicates (M1).
6. One image with both configs (round 1): a Hermes fix would rebuild and recreate the Caddy Filebeat as well.
7. Putting `filebeat-hermes` in PLATFORM: breaks `harness.sh up` when the volume is missing.

### D2. The index

**Decision.** One family `hermes-telemetry-YYYY-MM`, client-chosen monthly name (FRE-1036 convention). Events carry `hermes.kind` = `log` or `usage`. The deploy probe (below) uses `probe`.

- **Name outside `agent-*`.** `seshat_gateway`, `grafana_es` and `seshat_tools_ro` match `agent-*` (M14). A name like `agent-hermes-*` would let the Seshat model read Hermes data through `es-read` and let the gateway write it. That breaks the rule that Seshat and Hermes share no data. `hermes-telemetry-*` matches no existing role pattern.
- **Template and ILM, through `scripts/setup-elasticsearch.sh` only (ADR-0128).** New files `docker/elasticsearch/hermes-telemetry-index-template.json` and `docker/elasticsearch/hermes-telemetry-ilm-policy.json`. The policy copies `caddy-access-ilm-policy.json`: delete at **123 d**. `tests/scripts/test_es_templates.py` globs both name patterns, so its tables get one row each.
- **Mapping.** `dynamic: strict`. Fields: `@timestamp` (date); `hermes.kind`, `.level`, `.logger`, `.session`, `.turn`, `.platform`, `.model`, `.provider`, `.finish_reason`, `.aux_task` (keyword); `hermes.message` (`text`, with a sub-field `raw` of type `wildcard`); `hermes.ts_ms` (long); `hermes.api_duration` (float); the token counters and `.api_call_count` (integer). A field that nobody mapped makes ES reject the event (HTTP 400): a second net behind the filter. The `raw` sub-field lets the identifier checks use a Lucene `regexp` over the whole message.
- **User and role.** User and role `filebeat_hermes`: cluster `monitor`; index `hermes-telemetry-*` with `create_doc` and `auto_configure` only (the pattern of `filebeat_caddy`). The password is `ES_FILEBEAT_HERMES_PASSWORD` in `/opt/seshat/.env`; the compose entry reads it with `${ES_FILEBEAT_HERMES_PASSWORD:-}` (never `:?`).
- **Read grant.** `grafana_es` gets `read`, `view_index_metadata`, `monitor` on `hermes-telemetry-*`. A static test checks that every other role matches no `hermes-telemetry-*` name (`fnmatch`).
- **Template before the first write (finding 1).** Nothing in the code enforces this. `setup-elasticsearch.sh` continues after a failed PUT and exits 1 only at the end. With `auto_configure`, a first write then makes a dynamic index with no strict mapping and no `hermes.message.raw`, and a `regexp` on a field that does not exist returns 0 hits, which looks like success. So the deploy has **gates that master checks** (see "Deploy order"):
  1. `GET _index_template/hermes-telemetry-template` and `GET _ilm/policy/hermes-telemetry-policy` return 200. Master reads the exit status of the setup script and these two answers. The shipper does not start before both are 200.
  2. **The probe.** With the credential of `filebeat_hermes`, master writes one fixed document of mapped fields only: `{"@timestamp": "<now>", "hermes": {"kind": "probe", "message": "write probe"}}`. 201 is the answer. Then master reads `GET hermes-telemetry-<yyyy-mm>/_mapping` and requires `dynamic: "strict"` and `hermes.message.fields.raw.type: "wildcard"`. If either is missing, master stops, deletes the index (it holds only the probe) and fixes the template.
  3. **The positive control.** A `regexp` query on `hermes.message.raw` with the value `.*probe.*` must return more than 0 hits. A check that cannot return a hit proves nothing.
  4. The panels and the checks filter on `hermes.kind: (log OR usage)`, so the probe document never shows.
- **Query syntax.** The identifier queries use the Lucene `regexp` query (anchored, so each pattern starts and ends with `.*`) and `case_insensitive: true`. `(?i)` is RE2 only and Lucene rejects it.

**Rejected.**

1. `agent-hermes-*` (shared wildcard).
2. `hermes-*` with no change to `grafana_es`: Grafana cannot read it.
3. Two families (`hermes-logs`, `hermes-usage`): two templates, policies and grants for data of the same age.
4. Widen `filebeat_caddy`: forbidden by the ticket.
5. `dynamic: true`: strict is the safer default.
6. A bootstrap that creates the first index itself: the script that owns templates is `setup-elasticsearch.sh` only (ADR-0128).

### D3. The filter: secrets and contact identifiers, not ids

**Decision.** The filter runs **in the Filebeat config**, on the raw line, before the output. It copies the Seshat rule (`redaction.py`): remove secrets and contact identifiers, keep ids and free text. It has five layers. All of them run for both kinds of input, except where the text says "log lines only".

**Order of the layers (review of the build, master decision): the secrets script runs FIRST, then the contact `replace` rules, then the guard.** The numbers below are those of the design record. Reason: a contact rule in front of the script rewrites the key or the value of an assignment (a key name of 43 characters or more, `token=1234567890:...`, `api_key=123456789-...`), and the script then reads a safe value or no key. `redact_text` reads the raw text, so the script does too.

1. **Contact identifiers (`replace`, RE2, global, on `message`, before any parse; in the build: after the script).** Rules by context, so that a session UUID is not touched:
   - `ACI:` or `PNI:` followed by a UUID (with or without hyphens) → `ACI:<account>`, `PNI:<account>`. `u:<username>.<nn>` → `u:<account>`.
   - The segment after `signal:dm:` and `signal:group:` (the whole rest of the key token) → `<account>`. `signal:<uuid>` and `signal:+<digits>` → `signal:<account>`, `signal:<phone>`.
   - The value after a label: `Unauthorized user:`, and `user`, `chat`, `sender`, `source`, `account`, `recipient`, `author`, `participant` (with an optional `_id` or `_uuid`) followed by `=`; and the dictionary or JSON keys `uuid`, `serviceId`, `sourceUuid`, `sourceNumber`, `destinationUuid`, `destinationNumber`, `groupId`, `username`, `recipient`, `phone` followed by `:` or `=` → `<account>`.
   - `group:<id>` → `group:<account>`. A 43-character base64 body ending in `=` or `%3D` (standard, URL-safe and percent-encoded) → `<groupid>`.
   - **Phone numbers, all shapes (finding 2).** `(\+|%2B)[0-9][0-9*]{5,}` → `<phone>` (E.164, URL-encoded, and the partial mask of M5). `[0-9]{2,4}\*{4}[0-9]{2,4}` → `<phone>` (a mask that lost its `+`). **Log lines only:** a run of 9 or more digits that follows no letter, digit, `_` or `-` → `<digits>`. A phone number without `+` is covered this way. A false hit (an epoch in milliseconds, a long counter) loses a number, which is accepted. A session id such as `20261214_100000_abcd1234` has no 9-digit run, and `api_1797242400_abcd` follows `_`, so both stay.
   - What stays: a session id, a turn id, a trace id, a task id, a cron id, any UUID that no rule above names.
2. **Secrets (`script`, JavaScript, a port of `redaction.py`).** The same 13 detectors, in the same order, with the same marker `[REDACTED:<name>]`: `private_key`, `aws_access_key`, `jwt`, `github_pat`, `slack_token`, `api_key`, `connection_string`, `credential_flag`, `credential_assignment`, `bearer_token`, `basic_auth`, `credential_pair`, `email`. Filebeat cannot import Python, and RE2 `replace` cannot express the guards of `redaction.py` (safe-value lists, length and digit rules, callbacks, backreferences). The `script` processor can (M18). A prototype matched `redact_text` on 20 of 20 corpus lines (M19). Rules for the port: no lookbehind, no possessive quantifier, no atomic group (M18); every repetition is bounded as in the Python source; the processor sets `timeout: 200ms`.
3. **Guard (`drop_event`).** M8 and M20 show that a failed processor lets the original line through. The guard drops the event if any of these holds:
   - `has_fields: ["error.message"]` (a processor threw or timed out, M20);
   - after layers 1 and 2, the message still matches a **contact-identifier shape**: an `ACI:`/`PNI:` value, `signal:(dm|group):` followed by a character other than `<`, `(\+|%2B)[0-9][0-9*]{5,}`, the mask, a 43-character base64 body ending in `=` or `%3D`, `group:` followed by an id, and (log lines only) a 9-digit run;
   - it still matches a **secret shape**: one RE2 pattern per detector family in its strict form (a private-key header, `AKIA`/`ASIA` keys, a JWT, `gh[pousr]_` tokens, `xox` tokens, `sk-`/`pk-`/`rk-` keys, a connection string with a password, `password`/`secret`/`api_key`/`access_key` followed by an unmasked value, `bearer` with a digit, an email).
   The guard may drop a harmless line (a false hit). Filebeat's own log shows the filtered count (`events.filtered`), and a check after the deploy reads it. A guard drop is a loss of a line, not a leak.
4. **Parse, INFO+, drop everything else.** `dissect` splits the line into `hermes.ts`, `hermes.level`, `hermes.session`, `hermes.logger`, `hermes.message`. `timestamp` sets `@timestamp` (`timezone: UTC`, M3). **A line whose level is not INFO, WARNING, ERROR or CRITICAL is dropped** (finding 5), also an older line from the backlog. A multi-line event (a traceback) takes the level of its first line. An event that did not parse (no `hermes.level` for a log, no `hermes.model` for a usage row) is dropped. `drop_fields` removes `agent`, `ecs`, `host`, `input`, `log`, `fields`, `error` and the raw `message` (M10).
5. **Strict mapping** (D2) rejects any field that the filter did not plan.

**Ids stay distinct.** Because session ids and turn ids are not scrubbed, sessions stay distinct and per-session joins work. The Hermes session id (`YYYYMMDD_HHMMSS_<hex>`) is not a person's identifier. A Signal DM session key inside a log message loses its chat-id segment (rule above), but the `[session]` field of the same line keeps the session id.

**Level pin.** The managed overlay pins `logging.level: INFO` (the committed `config.yaml` has no `logging` key, so the default INFO already holds). With layer 4 the pin is a second net, not the only one (finding 5).

**Parity with `redaction.py` (owner's rule).**

- **P1, name parity (CI, always).** A test reads the detector names from `redaction._DETECTORS` and from the detector table of `config/filebeat/hermes-redact.js` (a regular expression over the table rows; one name per row) and asserts equal sets and equal order. **It fails when `redaction.py` gains a detector that the Filebeat list lacks.** A second assertion: every detector name has a guard pattern or an entry in an explicit list "guard covers it through another pattern", so a new detector cannot pass unnoticed.
- **P2, output parity (L3, real Filebeat, CI).** A corpus is run through Python `redact_text` and through the real Filebeat; the outputs must be equal line by line. The corpus is the cases of `tests/test_telemetry/test_redaction.py` and `tests/test_telemetry/test_redaction_records.py` (one line per case, a script collects them) plus the 20 lines of M19. A detector change in `redaction.py` that the port does not follow fails here.
- The marker text equals the Seshat marker, so a Grafana query can use the same strings for both stacks.

**Residual risk (reported, not hidden).** The filter is a deny list for **secrets and contact identifiers**, as in Seshat. It does not remove: free text of INFO+ lines (M7, same as Seshat); a display name; a bare account UUID inside signal-cli error text (see "Signal identifiers in the logs"). The build does not claim "no personal data", only "no secret, no email, no phone number, no Signal account identifier that has a context".

**Tests (acceptance criterion 1).**

- **L1, CI, always runs, no Docker.** A Python test loads the `replace` and guard patterns from the YAML (the config is the single source), converts the replacement syntax, applies them to the seeded lines, and asserts that no seeded value remains and that every id is kept. **Seeded negative:** with the `replace` block removed, the guard patterns must match every seeded line; with both removed, every seeded value is still present. Seeds (fake, reserved): `123e4567-e89b-42d3-a456-426614174000` in every context of the table (`ACI:`, `PNI:`, `u:`, session keys, `signal:`, `Unauthorized user:`, `user=`, the dictionary form); `+15551234567`, `15551234567` (no `+`), `%2B15551234567` (in `events?account=%2B15551234567`), `+155****4567`, `155****4567`; a group id with `=`, with `%3D`, and without padding after `group:`; the same UUID without hyphens after `ACI:`. **Kept** (asserted): a trace id, a session id of the form `20261214_100000_abcd1234`, a turn id `<session>:<uuid4>:<hex8>`, a task id, `api_1797242400_abcd1234`, `max_tokens=4096`.
- **L2, static, no Docker.** The config has the processors in the order contact, secrets, guard, parse and level filter, drop_fields; `fail_on_error: true`; `timeout` on the script; and no path that keeps `agent.id`. **The mount test (finding 10):** a plain YAML parse of `docker-compose.cloud.yml` asserts the one Hermes volume, its `subpath: logs`, `read_only: true`, the profile, the networks, and that no other volume of the service is a bind. It needs no Docker, so no skip can hide a failure.
- **L3, end to end, runs in CI and does not skip there (finding 10, O3).** The test runs Filebeat 8.19.0 with `output.console` on a fixture folder. It asserts: the contact and secret shapes are gone and the ids are kept; P2; DEBUG lines are dropped (also from a backlog fixture); a script that throws or times out is dropped by the guard (M20; the test uses a variant config with a throwing script); `@timestamp` equals the line time; a traceback is one event; no `agent`, `host`, `log`, `input` or `error` field; a 100-byte usage fixture is read (M21); the control config with no filter lets every seeded value through. **CI rule:** when the environment variable `CI` is set, a missing `docker` or a missing image is a **failure**, not a skip, and the test pulls the pinned image (digest from `Dockerfile.filebeat`). Outside CI the test skips with a clear message. CI runs on `ubuntu-24.04` runners with Docker (master, ticket comment).

**Rejected.**

1. **A blanket UUID scrub and hashing of ids (round 1).** Replaced by the owner's rule: Seshat keeps ids, so the comparison can join per session.
2. **A Python tail-and-clean service before Filebeat.** One more process with file access, and a second copy of the patterns. The `script` processor does the work (M18, M19).
3. **Filtering in Elasticsearch** (ingest pipeline). The identifier would already have crossed the boundary, and no client role has `manage_pipeline`.
4. **Relying on Hermes redaction.** It masks a phone number only (M5).
5. **Redaction without the guard.** M8 and M20.
6. **An allow list of loggers.** It hides the errors that the comparison needs. Not needed under the parity rule.
7. **Only RE2 `replace` for secrets.** It cannot express the safe-value and length guards, so it would redact `token=true` or leave `credential_pair` out. Parity needs the script.

### D4. Usage

**Decision.** A Hermes **shell hook** on `post_api_request` and on `post_auxiliary_call` (master: keep auxiliary calls, O2) writes one JSON line per model call to `/opt/data/logs/usage/usage.jsonl`. The same shipper reads it (D1). This is the "log path into ES" that the ticket prefers. It needs no new credential and no write path into Postgres.

**Hermes's own ways to export usage (checked first).**

| Route | What it gives | Verdict |
|-------|---------------|---------|
| `hermes insights --days N --source S` | Human text. Aggregate over a period. | No per-session data, no machine format |
| `hermes usage --json` | Account limits of a provider. | Not Hermes's own usage |
| Webapp `GET /api/analytics/usage`, `/api/analytics/models` | Totals per day and model. | No session, no platform |
| Webapp `GET /api/sessions` | One row per session with token counters and model. | The rows carry `user_id`, `chat_id`, `display_name`, `title`, `origin_json`. It needs a signed-in session and a route into `hermes-net`. The counters are cumulative, and a `create_doc` user cannot update a document |
| `hermes sessions export` | JSONL, Markdown, HTML. | Holds the transcripts |
| `hermes monitoring` (OTLP) | Gateway health. | Its own help says: no usage analytics. Phase 3 |
| Direct read of the session store | Everything in M15. | Needs the whole data volume with the keys. Forbidden |
| **Shell hook `post_api_request` / `post_auxiliary_call`** | One event per model call: session, platform, model, provider, usage counters, duration, finish reason. | **Chosen** |

**The payload.** The real payload (`agent/turn_response_intake.py`) carries `response` and `assistant_message` (the reply text), `base_url` (a deployment address) and a `turn_id` of the form `<session>:<uuid4>:<hex8>`. The `hermes hooks test` payload is partial. So the script copies only what it needs.

**The script (`docker/hermes/usage-hook.py`, mounted read-only).**

- **Allow-list projection.** It builds the row from named fields. It never reads `response`, `assistant_message`, `base_url`, `tool_input`, `cwd`. Fields: `ts_ms` (first, integer ms, M9), `session`, `turn`, `platform`, `model`, `provider`, `api_duration`, `finish_reason`, the five token counters, `api_call_count`, and `aux_task` for an auxiliary call. A prototype with a payload that held reply text and a UUID wrote a row with neither.
- **`session` and `turn` are written as they are** (owner's rule: keep ids). They carry no person's identifier (the turn id is a session id, a uuid4 and 8 hex digits). The hash of round 1 is removed.
- **Not shipped:** cost (O4, master: no cost).
- **Never blocks long, never fails loud (M24, M25).** Any exception ends with exit code 0, **no stdout and no stderr** (Hermes writes the first 400 characters of stderr into `agent.log`, M24). The script is small: `python -I -S`, standard library only, 24 to 29 ms per call. The hook `timeout` is **2 seconds** (default 60; the normal run is 30 ms). The hook runs on the turn's worker thread (M25), so a stuck hook delays that turn by at most 2 seconds per model call and never blocks the event loop. A disk that is so stuck that the append blocks would stop Hermes anyway: it writes its own logs and its session store to the same volume.
- **Write.** One `write()` of one line (under 4 KB) on a file opened with `O_APPEND`.
- **Rotation (finding 6).** When the file is above 5 MB, the script takes `flock` on `usage/.lock` with `LOCK_NB`. If the lock is busy, it skips the rotation and appends. The holder renames `usage.jsonl.2` to `.3`, `.1` to `.2`, and the file to `.1`. A line that lands in `.1` through an already open descriptor is read, because the shipper reads `usage.jsonl.[0-9]`, and fingerprint identity does not read a renamed file twice (M21).
- **Auxiliary calls.** `post_auxiliary_call` has the same payload shape plus `aux_task`. If the build finds that its payload has no usage, it drops this entry and says so in the PR.

**How the hook is allowed to run (finding 4).**

- **The control is not the allowlist.** The allowlist is a consent file. The Webapp route `/api/ops/hooks` stores a hook as approved (`docs/superpowers/specs/2026-12-13-hermes-webapp-design.md:169`). So **the control against an added hook is the Webapp sign-in plus the FRE-1841 boundary**, and a person with a shell in the container can already edit `/opt/data`. The design does not claim more.
- Consent is a match of the exact `(event, command)` pair (M26). `docker/hermes/shell-hooks-allowlist.json` (committed; `hermes-config` copies it to `/opt/data/shell-hooks-allowlist.json`, owner 10001, mode 0600, at every `up`) holds one entry per event. `script_mtime_at_approval` is `null` (M27), so a checkout mtime cannot matter.
- **`hooks_auto_accept: false` is pinned** in `managed-config.yaml`, with `logging.level: INFO`. `HERMES_ACCEPT_HOOKS` and `--accept-hooks` are not used anywhere.
- **`PINNED_KEYS` (finding 7).** `hermes-config` overwrites the config before `hermes-overlay-check` runs. Keys of `hooks.*` in `PINNED_KEYS` would make a rollback fail closed and stop Hermes from starting. So `hooks.*` stays **out** of `PINNED_KEYS`. Only `logging.level` and `hooks_auto_accept` are pinned. The rollback is **one revert of all Hermes-side files** (the compose file, `config.yaml`, `managed-config.yaml`, the allowlist, `check-overlay.py` and `check-bump.py` together), and the README says so.
- **Registration check (`check-bump.py`).** A new check runs `register_from_config` (M26) in the image, with a scratch home that holds the committed allowlist and the committed `config.yaml`. It requires: both usage hooks register; a control hook that is not in the allowlist is refused; with `hooks_auto_accept: true` the control registers (so the instrument can fail). It also runs the three failure paths of M24 against the real script: a missing script, a timeout, and a non-zero exit with stderr; it requires that the script itself prints nothing and exits 0 on every error. It runs in the image, offline, at a bump and after the build.
- **A zero-usage signal.** A hook that is not registered writes no row, and nothing else fails. The dashboard has a stat panel "usage rows, last 24 h" next to "log rows, last 24 h", and master's post-deploy check compares them: log rows present with zero usage rows after a Signal turn means the hook does not run.
- The hook runs as uid 10001 in the Hermes process tree, outside the Podman sandbox. A takeover of Hermes already reaches `/opt/data`, so the hook adds no reach.

**Rejected.**

1. The Webapp `/api/sessions` poll and the `sessions export` command: identifiers and transcripts, and a credential from the Seshat side.
2. A Python plugin: it runs inside the gateway process, and a bug in it can stop Hermes.
3. A read-only exporter on the session store: it needs the whole data volume.
4. A per-day `insights` export: no session, no platform.
5. Parsing token counts from `agent.log`: no INFO line carries them (M30).
6. Hashing `session` and `turn` (round 1): the owner's rule keeps ids.

### D5. Grafana

**Decision.** One datasource and one dashboard.

- **Datasource** in `config/grafana/provisioning/datasources/datasources.yaml`: name `Elasticsearch - hermes-telemetry`, uid `es-hermes-telemetry`, index `hermes-telemetry-*`, `timeField: "@timestamp"`, `logMessageField: "hermes.message"`, `logLevelField: "hermes.level"`, user `grafana_es`, password `$GRAFANA_ES_PASSWORD`. Grafana reads provisioning at start only, so master restarts Grafana after the deploy.
- **Dashboard** `config/grafana/dashboards/hermes_turns.json` (uid `hermes-turns`), all panels on the new datasource, **each query filtered on `hermes.kind`** (`usage` or `log`, so the deploy probe row never shows). Built after the deploy, on real rows. The default time range is 7 days. Five panels, as built:
  1. Turns by platform: unique count of `hermes.turn`, `hermes.kind: usage`, split by `hermes.platform`.
  2. Tokens by model: sum of input, output and cache-read tokens for each model, over the dashboard time range. Input means uncached prompt tokens, so the prompt size of a call is input plus cache read.
  3. Usage per session: session, platform, turns, model calls, the three token sums and the last model call, newest first.
  4. and 5. Two stats side by side, both with a 24-hour relative time that ignores the dashboard range: usage rows and log rows (the zero-usage signal of D4). Red at 0, green at 1 or more.
  The "Logs: WARNING and above" panel of the first design is not built: the brief for the build kept the smallest set that answers the decision "Is Hermes used, on which platform, how many tokens does each session and model take, and does the usage hook still run?".
- The dashboard was created in the Grafana UI with the `create-visualization` skill and exported through the API. Only the uid, the version and the panel positions were set by hand in the export.

**Rejected.** A Postgres panel on `api_costs` (Seshat's ledger). Extending an existing dashboard (they use `agent-*` datasources). A Kibana view.

## Acceptance criteria and how the build proves them

| AC | Proof in the build | Fails on `main` because |
|----|--------------------|-------------------------|
| 1. Hermes log lines leave no secret and no contact identifier (a phone number in any shape, a Signal account id with a context); ids are kept (owner's rule, revision 2) | L1 (Python, always, patterns read from the YAML) with the seeded negative and the kept-ids assertions; P1 name parity with `redaction.py`; L3 (real Filebeat 8.19.0, runs in CI, does not skip there) with P2 output parity, the level filter, the fail-open guard, the usage fixture. Files: `tests/scripts/test_filebeat_hermes_filter.py`, `tests/scripts/test_filebeat_hermes_parity.py` | `config/filebeat/filebeat-hermes.yml` does not exist |
| 2. The shipper mounts only the Hermes logs folder, read-only | `tests/scripts/test_filebeat_hermes_compose.py`: a **plain YAML parse** of `docker-compose.cloud.yml` (no Docker) asserts one `hermes_data` volume with `subpath: logs`, `read_only: true`, no bind mount, no `docker.sock`, networks `["cloud-sim"]`, the profile, `build.target`. A second test asserts `hermes` has no `cloud-sim`. A rendered-config test (`--profile hermes-telemetry config`) runs when Docker is there. A live check in the PR: the scratch run of M11 | The service does not exist |
| 3. The new ES user writes only the Hermes index | `tests/scripts/test_es_security_static.py`: `filebeat_hermes` in `CLIENT_USERS`; one index entry `hermes-telemetry-*` with exactly `{create_doc, auto_configure}`; no other role than `filebeat_hermes` and `grafana_es` matches a `hermes-telemetry-` name; the bootstrap script lists the user, reads `ES_FILEBEAT_HERMES_PASSWORD`, refuses a short value without printing it; the gateway block blanks the name. **Master checks live** with the user's credential: the fixed probe (D2) returns 201; the same to `caddy-access-<yyyy-mm>` and `agent-logs-<yyyy-mm>` returns 403; a search returns 403; an explicit document id returns 403 | The role and the user do not exist |
| 4. `docker compose -f docker-compose.cloud.yml config` works when the Hermes volume does not exist | Compose test: with `HERMES_DATA_VOLUME` set to a name that does not exist, `config` exits 0 with and without the profile, `up -d --dry-run` (no profile) exits 0 (M12: the unprofiled control fails); pins `profiles: ["hermes-telemetry"]`; rejects `${...:?}` in the service and the volume; a test that `.env.example` and the compose file do not set `COMPOSE_PROFILES` | The pin and the control are the new part |
| 5. After the deploy: turns in Grafana, usage per session shows tokens, no secret or contact identifier | Master, "After the deploy" | not a build test |

Other tests in the build: the template and ILM rows in `test_es_templates.py` (123 d, `dynamic: strict`, the `raw` wildcard, `hermes-telemetry-*` is the only pattern); the hook script (golden payload in, one row out, no reply text, `session` and `turn` kept as written, exit 0 and no stdout and no stderr on every error, rotation with a busy lock, a float `started_at`); equality of the hook command in `config.yaml`, the overlay and the allowlist; `.env.example` has `ES_FILEBEAT_HERMES_PASSWORD`; `harness.sh` lists `filebeat-hermes` in ADDONS and the harness test pins the four lists to the compose file; the Dockerfile stages both build from `base`; the `hermes` service has no `TZ` (M3); the Filebeat `timestamp` processor says `UTC`.

## Build list (step 2)

New: `config/filebeat/filebeat-hermes.yml`; `config/filebeat/hermes-redact.js`; `docker/elasticsearch/hermes-telemetry-index-template.json`; `docker/elasticsearch/hermes-telemetry-ilm-policy.json`; `docker/hermes/usage-hook.py`; `docker/hermes/shell-hooks-allowlist.json`; `config/grafana/dashboards/hermes_turns.json`; `tests/scripts/test_filebeat_hermes_filter.py`; `tests/scripts/test_filebeat_hermes_parity.py`; `tests/scripts/test_filebeat_hermes_compose.py`; `tests/scripts/test_hermes_usage_hook.py`; fixtures under `tests/scripts/fixtures/hermes_logs/` (synthetic).

Changed: `Dockerfile.filebeat` (multi-stage, two targets); `docker-compose.cloud.yml` (service with `build.target`, the config-hash build argument, registry volume, external volume, gateway blanks `ES_FILEBEAT_HERMES_PASSWORD`); `Makefile` (`rebuild-filebeat-hermes`, `check-filebeat-hermes`); `infrastructure/scripts/harness.sh` and `tests/scripts/test_harness_switch.py` (the ADDONS list); `docker/elasticsearch/security-roles.json`; `scripts/es-security-bootstrap.sh`; `scripts/setup-elasticsearch.sh`; `config/grafana/provisioning/datasources/datasources.yaml`; `docker/hermes/docker-compose.yml` (`hermes-config` copies the allowlist; the script mount in the long form with `create_host_path: false`); `docker/hermes/config.yaml` and `docker/hermes/managed-config.yaml` (hooks; `logging.level` and `hooks_auto_accept: false` pinned); `docker/hermes/check-overlay.py` (the two pinned keys); `docker/hermes/check-bump.py` (registration and failure-path checks); `.env.example`; `docs/guides/ES_SECURITY.md`; `docker/hermes/README.md` (hook, log paths, rollback as one revert, runbook); `tests/scripts/test_es_security_static.py`, `tests/scripts/test_es_templates.py`, `tests/scripts/test_caddyfile_es_read.py`, `tests/scripts/test_hermes_webapp.py`; `config/third_party_inventory.yaml` only if the stage layout changes `pinned_in`.

Documents to update: this design, and `docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md` (one line: Hermes logs leave through a read-only subpath).

## Deploy order and what master checks

Order (each step is idempotent). Steps 1 to 4 can run before any Hermes change.

1. Pull the merged code to the host, so that the new compose file is on the host. **Only then** write `ES_FILEBEAT_HERMES_PASSWORD` to `/opt/seshat/.env` (12 or more characters from `A-Za-z0-9._~+=-`; names only in any output). Reason: `es-security-bootstrap.sh` re-posts every user's password from the env files (`:155-163`). A mismatch gives a running client a 401 while the script stays green.
2. Run `scripts/setup-elasticsearch.sh`. **Gate 1:** `GET _index_template/hermes-telemetry-template` and `GET _ilm/policy/hermes-telemetry-policy` return 200. The script continues after a failed PUT, so the exit status alone is not enough.
3. Run `scripts/es-security-bootstrap.sh`. **Gate 2 (finding 8):** for 2 minutes after it, the Caddy Filebeat log shows no 401 and no `security_exception`, and the gateway's ES drop counter does not rise (the handler "drops lines, and counts them", `ES_SECURITY.md`; the build writes the counter name in the runbook).
4. **The probe and the mapping read-back** (D2): 201; `dynamic: strict`; the `raw` wildcard; the positive control returns more than 0.
5. Deploy Hermes (`cd /opt/seshat/docker/hermes && docker compose -p hermes up -d --build`, or `make harness HARNESS=hermes`, which also builds `filebeat-hermes` with the hash of its baked files and starts it: the switch runs `make rebuild-filebeat-hermes`). **The switch must not run between steps 1 and 4.** The shipper writes to Elasticsearch as soon as it runs, and the template gate (gate 1, the probe and the mapping read-back of step 4) must pass first. `check-overlay.py` and the registration check of `check-bump.py` must pass.
6. `make rebuild-filebeat-hermes`, then `make check-filebeat-hermes` (the label equals the hash in git).
7. Restart Grafana (datasource provisioning).

After the deploy, master checks:

- `docker compose -f docker-compose.cloud.yml config` exits 0. `docker ps` shows `filebeat-hermes` running and healthy. A `make up` run does not stop it (M22).
- The mount, by name only: one volume mount with subpath `logs` and `ro`. Never a full `docker inspect` of a Hermes container.
- With the user `filebeat_hermes`: the write and refusal checks of criterion 3.
- **slm-requests (M29):** a count query on `slm-requests-*` for the last hour after the owner's Signal turn. If it returns documents for Hermes traffic, record that the cross-check exists.
- After one Signal turn (the owner sends it; master never sends a live turn): `hermes-telemetry-<yyyy-mm>` holds `hermes.kind: usage` rows with tokens and `hermes.platform: signal`, and `hermes.kind: log` rows. **The log rows and the usage rows both exist.** Log rows with zero usage rows means the hook does not run (D4).
- **Identifier checks (criterion 5),** Lucene `regexp` queries with `case_insensitive: true` on `hermes.message.raw`, `size: 0`, each wrapped in `.*...*`, each filtered to `hermes.kind: log`: an `ACI:` or `PNI:` followed by hex; `signal:(dm|group):` followed by a character other than `<`; a `+` or `%2B` followed by 6 or more digits; 9 or more digits in a row; a 43-character base64 body that ends in `=`. All return 0. The **positive control of D2 ran first** in the same session. A search for `[REDACTED:` returns hits if the logs hold any secret-like text; it must not be 0 forever, but a 0 is not an error.
- Filebeat's own log: no flood of `mapper_parsing_exception`; the filtered count is small compared with the sent count.
- The Hermes log has no `shell hook ... not allowlisted` and no `shell hook failed` or `timed out` warning.
- Grafana: the dashboard shows turns by platform, tokens by model, the per-session table, and the two 24-hour stats.

Rollback: stop `filebeat-hermes` (`docker compose -f docker-compose.cloud.yml stop filebeat-hermes`); revert all Hermes-side files in one commit and redeploy Hermes; the index and the user stay and can be left, or deleted by the owner. Nothing in Seshat depends on them.

## Open questions

- **O1. Free text.** Answered by the owner's rule (parity): free text stays after the secret and contact pass, as in Seshat.
- **O2. Auxiliary calls.** Decided by master: keep (D4).
- **O3. CI.** Decided by master: CI has Docker on `ubuntu-24.04`, so L3 runs there and does not skip (D3).
- **O4. Cost.** Decided by master: not shipped.
- **O5. The volume name.** `hermes_hermes_data` is Compose's project prefix plus the volume key. A change of the project name or of the key breaks the shipper. The `HERMES_DATA_VOLUME` variable and a test that compares the default with `name:` plus the key in the Hermes compose file contain the risk. As designed.
- **O6. A Hermes upgrade.** The hook payload and the log format are Hermes internals. `check-bump.py` gets the registration and failure-path checks (D4). As designed.
- **O7. (Decided by master: the ADDONS list. Built.)** A change to FRE-1852 code.** PR #1557 is merged. The ADDONS list changes `harness.sh` and its test, which belong to FRE-1852. The design asks master to accept that change in this ticket's build. The other way is to put `filebeat-hermes` in HERMES: then `switch seshat` would stop it, `harness.sh up` would still not start it, and no new list is needed. The cost is a shipper that stops while Seshat runs, so the last Hermes lines wait for the next switch.
- **O8. (Decided by master: remove the UUIDs inside the two signal-cli RPC error templates only. Built; see "Changes in the build". The text below is the old residual-risk wording.)** Bare account UUIDs in signal-cli error text. Not removable by context (see "Signal identifiers in the logs"). The design accepts it as residual risk, like free text in Seshat. The owner can ask for the stricter rule (drop every `Signal RPC` error line) at the cost of those errors.

## Changes in revision 2

| Finding | Where |
|---------|-------|
| 1. Template before the first write | D2: gates 1 to 4, the probe, the mapping read-back, the positive control, Lucene syntax; "Deploy order" |
| 2. Guard and the encoded forms | D3 layers 1 and 3; M28; seeds of L1 |
| 3. Profile, baked config, harness | D1: image layout, `rebuild-filebeat-hermes`, config hash label, ADDONS list; M22, M23 |
| 4. The hook is not proven to register | D4: the control sentence, `hooks_auto_accept: false`, the registration check, mtime (M26, M27), the zero-usage signal |
| 5. DEBUG and the backlog | D3 layer 4; D1 "Backlog" |
| 6. Hook failure paths, slm-requests | M24, M25, M29; D4 timeout, `LOCK_NB`, stderr rule |
| 7. `PINNED_KEYS` and rollback | D4 `PINNED_KEYS`; long-form binds in D1 |
| 8. Bootstrap re-posts passwords | Deploy order steps 1 and 3 |
| 9. Files below 1024 bytes | M21; D1 file identity |
| 10. L3 skips without Docker | D3 tests: plain YAML mount test, L3 fails in CI |
| Minor: sessions merged as `<uuid>` | Removed: ids are kept (owner's rule) |
| Owner's scope change | Intent; D3 (contact context rules, secret port, parity P1 and P2, guard shapes); D4 (no hash); "Signal identifiers in the logs" (bare UUID report) |

## Changes in the build (step 2)

What the build changed or decided against the text above. The text above stays as the design record.

| Point | Build |
|-------|-------|
| Names | Template `hermes-telemetry-template`, ILM policy `hermes-telemetry-policy` (gate 1 reads these two names). Both are PUT by `scripts/setup-elasticsearch.sh` after the Caddy block |
| O7 | The ADDONS list is in `harness.sh`. `test_harness_switch.py` pins `cloud == PLATFORM | SESHAT | ADDONS`, with no overlap, and tests `up` with no name, `up filebeat-hermes`, `switch hermes` (starts it after Hermes, `--no-deps`), `switch seshat` (does not name it) and `status` |
| O8 | A UUID is removed only after `Signal RPC error (` and `Signal RPC <method> failed:`, by a script rule that runs before the 13 detectors. No blanket UUID removal. The parity corpus holds this case as removed |
| The filter | `hermes-redact.js` is a port of the 13 detectors, in order. The private-key and JWT detectors are procedural (a regex there is quadratic in goja). `basic_auth` caps the run at 4096 in code, because the RE2 repeat bound is 1000. A script that throws or times out (200 ms) leaves an `error.message`, and a `drop_event` removes that event (fail closed) |
| Contact rules | The digit-run rule (9 or more digits) applies to log lines only, not to usage rows. The `group:` rule needs 20 or more base64 characters. The `source=` label is not a rule (it is not a contact label in Hermes). The guard has two more patterns: `signal:<uuid>` and a label followed by anything but `<` |
| **Deviation: `source=` is not a contact label** | The design table lists `source=`. The build dropped it. In the v1.0.3 image the only log calls that print `source=` print a runtime-provider name (`hermes_cli/runtime_provider.py:1396`), the text `client override` (`tui_gateway/methods_session.py:342`) and `oneshot` (`gateway/session_controls.py:1225`). No call in `gateway/`, `agent/` or the Signal plugin prints a person there. A rule for `source=` would only hide those words, so it stays out. Review round 1 added `source` for the dictionary form with a quoted key and value (`"source": "<id>"`, the signal-cli envelope), where it is a person |
| **Deviation: `group:` needs 20 or more characters** | The design says `group:<id>`. The build redacts `group:` followed by 20 or more base64 characters (the Signal group id has 44), and the 43-character base64 rule is unchanged. A shorter id after `group:` is kept. The guard drops an event that still holds `group:` and 20 or more characters |
| **Deviation: more labels** | The build also redacts the values of `recipient=`, `author=`, `participant=` (and the `_id` and `_uuid` forms of every label) and the signal-cli keys `recipient`, `phone`, `phonenumber`. This is wider than the design |
| **Review round 1 (master review of PR #1556)** | (A) The private-key tail is read in code (`keyTailLength`), not by one regular expression: the old `KEY_TAIL` had a loop in a loop and took exponential time on a run of `DEK-Info:` (CodeQL `js/redos`). P2 holds six long runs of header words, and the script keeps its 200 ms timeout. (B) The order is script, contact rules, guard. The seeds of L1, L3 and P2 hold the four cases. (C) The label rule takes a quote after `=` and `:`, and the keys `user_id`, `chat_id`, `user`, `chat`, `sender`, `source` in `'key': 'value'` and `"key": "value"` form; `requested_chat=`; the URL form `signal%3Adm%3A<id>` and `signal%3Agroup%3A<id>`; the two Signal templates that print the recipient with no key (`(N chars) to <chat>`, `image(s) for <chat>`). (D) The key words stand after a word boundary or a quote, so `request_uuid` and `trace_uuid` stay. (E) The digit rule has no trailing `\b` (`15551234567_photo.jpg` and `15551234567abc` lose the digits). (F) The guard patterns for `key=value`, `--key value` and a quoted pair skip the safe values of the script; the patterns are generated by `tests/scripts/filebeat_hermes_guard_regex.py` from the lists in `hermes-redact.js`. (G) The bearer guard needs 16 characters and a digit. (H) `switch hermes` runs `make rebuild-filebeat-hermes`. (I) `Dockerfile.filebeat` is in the hashed files. Two rules stay open. (1) A `token` pair or a bearer value of 16 characters and a digit that starts with a placeholder word is kept by the script and dropped by the guard. (2) `AGENT_DATABASE_ADMIN_PASSWORD_FOR_MIGRATIONS=<value>` is read by no detector of `redaction.py` (`password` is followed by `_FOR_MIGRATIONS`, not by `=`), so neither Seshat nor the script redacts the value, and the 43-character rule then cuts the key name. The parity corpus holds the line; the fix belongs in `redaction.py` and the script together. A third: the guard has no position, so it drops a line in which a keyword stands inside a safe value that the script swallowed (`PGPASSWORD=${X_PASSWORD:-postgres}`): fail closed, one corpus case |
| Proof | L1 and L2 (always), L3 and P2 (real Filebeat 8.19.0; in CI a missing Docker or image fails the test, and the pinned image is pulled), P1 (names and order equal `redaction.py`, a sample for each detector, and the guard catches each sample). P2 runs the Seshat corpus (`test_redaction.py`, `test_redaction_records.py`, 53 unlucky shapes of 20,000 characters) through the production script and compares with `redact_text` |
| Hook | `docker/hermes/usage-hook.py`. The command is `/opt/hermes/.venv/bin/python -I -S /opt/usage-hook.py` (the venv python of the image). `hooks_auto_accept: false` and `logging.level: INFO` are in `config.yaml` and in the overlay, and `check-overlay.py` checks both effective values. `check-bump.py` check 13 ran in the v1.0.3 image: PASSED. `hermes-config` makes `logs/usage` (owner 10001, mode 0755) |
| Compose | `filebeat-hermes` has `read_only`, `cap_drop ALL`, `no-new-privileges`, `mem_limit 256m`, `pids_limit 256`, a tmpfs for `/tmp`. A scratch run of the baked image with the real mount flags (`volume-subpath=logs,readonly`) read the log, wrote its registry and could not see `sessions/` or write to the mount |
| Group read (follow-up, after the deploy showed no log row) | In managed mode Hermes' logger creates `agent.log`, `errors.log` and `gateway.log` as mode 0660, owner 10001, group 10000 (`hermes_logging.py`, `_ManagedRotatingFileHandler._chmod_if_managed`, on creation and on every rotation), whatever the umask. The shipper runs as root with `cap_drop: ALL`: root has no `DAC_OVERRIDE`, so it could not open `agent.log` (Filebeat warned `cannot create a file descriptor for an ingest target ... for fingerprinting` on every scan, and no event left). Decision of master: `group_add: ["10000"]` on `filebeat-hermes`. It adds the one group and no capability. The read-only `subpath: logs` mount still bounds the reach. `CAP_DAC_READ_SEARCH` was rejected (it reads any file the mount shows) and so was a `chmod` in `hermes-config` (Hermes re-creates and rotates the file with its own mode). Gid 10000 is the `hermes` group of the image. `check-bump.py` check 14 pins it and the mode of the three files, and a compose test pins that `group_add` equals that number. Proof: `tests/scripts/test_filebeat_hermes_group.py` seeds a scratch volume as 10001:10000 (0660 log, 0600 file, 0644 usage file) and runs the pinned Filebeat with the flags of the service: without the group the scanner warns and no event leaves, with the group the three lines ship, and the 0600 file stays unreadable |
| Not tested | `docker compose up -d --dry-run` with the volume missing: the worker hook of this environment blocks `compose up`, also with `--dry-run`. M12 measured it in scratch projects; the build tests `config` with and without the profile and with a volume name that does not exist |
| Dashboard | Built after the deploy, on the real rows (D5): `config/grafana/dashboards/hermes_turns.json`. The zero-usage signal is the two 24-hour stats, which compare the log-row count and the usage-row count on `hermes.kind` |
| Rotation | The bootstrap script now refuses to run while `ES_FILEBEAT_HERMES_PASSWORD` is empty. Write the password before the script runs (deploy order, step 1) |

## Measurement log

Done on 2026-12-14. Names of scratch objects start with `fre1854`. All were removed at the end. `docker ps -a`, `docker volume ls`, `docker network ls` and `docker images` show no `fre1854` object. No production container, volume, database or index was touched. No `docker compose -p hermes config` and no full `docker inspect` of a Hermes container ran.

- Hermes source, logging and hook behaviour: `docker run --rm --network none --entrypoint ...` on `seshat-hermes:1.0.3` (read-only reads of `/opt/hermes`; a scratch `HERMES_HOME` under `/tmp` for the logging run, the hook runs, the registration and the failure paths).
- Volume and lifecycle tests: scratch projects `fre1854own` (owner volume, synthetic data), `fre1854cons` (consumer, with and without a profile, present and missing volume, image replacement) and `fre1854net` (a named network and `down`).
- Filter tests: Filebeat 8.19.0 (`docker.elastic.co/beats/filebeat:8.19.0`), `output.console`, no Elasticsearch. The JavaScript port was compared with `redact_text` of the repository.
- Seeded values (fake, reserved): `123e4567-e89b-42d3-a456-426614174000`, `+15551234567`, `ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd012=`.
