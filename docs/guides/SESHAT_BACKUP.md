# Seshat backup: Postgres, Elasticsearch and Neo4j (FRE-1881)

> **Ticket:** FRE-1881. **Pattern:** the Hindsight backup of FRE-1857 (`docker/hermes/README.md`, "Hindsight backup and
> alerts"). **Files:** `infrastructure/backup/`. **Tests:** `tests/scripts/test_seshat_backup.py`,
> `tests/scripts/test_seshat_restore_check.py`.

Every night a systemd timer copies the data of Seshat off the VPS: the Postgres database, the Neo4j graph and the
Elasticsearch indices that cannot be rebuilt. Each copy is encrypted to the public key of the owner and goes to R2. A
failed run sends one push to the owner's phone. Every month a restore check loads the newest copy of each store into the
**test** stack and compares the counts.

## What is copied, and why

| Store | What | How | Why this way |
|---|---|---|---|
| Postgres | The database `personal_agent` (sessions, approvals, settings, route traces) | `pg_dump -Fc` inside the container, as the superuser `agent` over the local socket. `pg_restore --list` must read it. | The socket needs no password, so the job loads no secret file (`AGENT_DATABASE_ADMIN_URL` stays in `.env`). Roles are not dumped: `init.sql` and the deploy create them, and a role hash does not belong in a backup. |
| Neo4j | The graph (database `neo4j`) | Count nodes and relationships, stop the container, dump from its volume with a one-shot container of the same image, start the container, wait for Bolt. | Community has no online dump. `neo4j-admin database dump` refuses a database in use ("The database is in use. Stop database 'neo4j'"; seen on the test stack). A short stop is the standard way. If the harness state already stopped Neo4j (state `hermes`), the job dumps offline and starts nothing. |
| Elasticsearch | `user-turn-ratings-*`, `agent-captains-captures-*`, `agent-captains-reflections-*`, `agent-insights-*` | A logical export: one point in time for each index, `search_after`, NDJSON with the settings and the mapping, gzip. | See the decision below. |

### Elasticsearch: which indices, and why an export

The decision (FRE-1881):

| Index family | Retention | Backed up | Reason |
|---|---|---|---|
| `user-turn-ratings-*` | 365 d | **Yes** | The ratings of the owner. Ground-truth labels. Nothing can rebuild them. |
| `agent-captains-captures-*` | 123 d | **Yes** | The record of each turn. The disk copy sits on the same VPS. |
| `agent-captains-reflections-*` | 180 d | **Yes** | The self-improvement proposals and their ticket links. |
| `agent-insights-*` | 365 d | **Yes** | The insights, with the ticket link that `promotion.py` stamps later. |
| `agent-logs-*`, `slm-requests-*` | 123 d, 30 d | No | Plain logs. A loss costs history, not state. |
| `agent-topology-*` | 123 d | No | A projection of the Postgres route-trace ledger (ADR-0088). The Postgres backup holds the source. |
| `agent-monitors-*`, `agent-captains-funnel-events-*` | 123 d to 180 d | No | Probe results and pipeline events. They come back by themselves. |
| `caddy-access-*`, `hermes-telemetry-*` | 123 d | No | Access logs and Hermes telemetry. |

To change the set, edit `SESHAT_BACKUP_ES_INDICES` (a comma list) **and** the `seshat_backup` role in
`docker/elasticsearch/security-roles.json`. The role is the limit. With security on, a wildcard matches only the indices that
the role may read, so a pattern that the role does not cover looks like a pattern with no index. The store treats both the same
way: it copies the other indices, then **fails** and names the pattern. (A family that has no index yet, for example no rating
yet, fails the store too. Take the pattern out of `SESHAT_BACKUP_ES_INDICES` until the first index exists.)

**Why not a snapshot.** Production has no `path.repo` and no snapshot volume. A snapshot needs a compose change and a restart of
Elasticsearch. The families above are small, so a read-only export gives the same restore (settings, mapping, documents) with no
change to the running cluster. The exported count of each index must equal the hit total of its point in time, or the run fails.

**The user.** A new user `seshat_backup` with a new role `seshat_backup`: `read` and `view_index_metadata` on the four
families, no cluster privilege, no write. Its password is `ES_BACKUP_PASSWORD` in `/opt/seshat/.env` (the bootstrap script reads it
there; the gateway blanks it in its compose entry). The installer copies it into its own root-only file, `/etc/seshat-backup/es.env`, which only the backup unit loads (the restore check does not use it).

## The run, in order

`seshat-backup` (installed to `/usr/local/libexec`) runs each store as its own child process: postgres, elasticsearch, neo4j. A
failed store does not stop the next one. At the end the run exits non-zero and names the failed stores. Then, for each store:

1. The copy gets its final name in `/var/backups/seshat` (mode 700, files 600) only after its check passed.
2. SHA-256 of the plaintext; `gpg --recipient-file` with an empty throwaway homedir (the VPS holds only the public key).
3. Upload of `<name>.gpg` (metadata `x-amz-meta-sha256` = the hash of the plaintext), `<name>.sha256` and, for Elasticsearch and
   Neo4j, `<name>.counts`. A HEAD request must return the same hash. The upload tool is host `curl` with `aws-sigv4`; the key
   reaches it on standard input.
4. Prune, only after a verified upload, by count: locally the newest 3 of each store (`SESHAT_BACKUP_LOCAL_KEEP`; the disk is
   the limit), in R2 the newest 14 (`SESHAT_BACKUP_KEEP`), and an R2 object only when it is older than the bucket lock (13 days
   plus 6 hours). At most 5 deletes for each store in one run. The prefix of each store is separate, so the job never touches a
   `hindsight-*` object.

The run refuses to start when `/var/backups/seshat` has less than 4096 MB free (`SESHAT_BACKUP_MIN_FREE_MB`), when a setting is
empty, or when another run is active. A manual `--store NAME` takes the same lock as the nightly run, so it cannot start Neo4j at its exit while the nightly dump runs.

**Neo4j stop (what the gateway sees).** Neo4j is away for about a minute. The gateway keeps its driver: `MemoryService.connected`
changes only on `connect()` and `disconnect()`, and the driver replaces dead pooled connections by itself, so no restart of the
gateway is needed. A memory call in that minute fails and is logged (the first call after the restart can fail once on a stale
connection). No Grafana alert rule reads Neo4j (the provisioned rules cover Hindsight and grounding only). The check after the first
manual run is in the list below.

**Neo4j start after the dump.** The dump gets its final name and goes to R2 **before** the job waits for Bolt. When Neo4j does not
start or does not answer in time (`SESHAT_BACKUP_NEO4J_WAIT_SECONDS`), the run still copies the good dump and then fails, so the
alert fires and no dump is lost. The one-shot dump container has the fixed name `seshat-backup-neo4j-dump`. The job removes it,
if it is still there, before any start of Neo4j (the exit of the job and `ExecStopPost`), and before a new dump. If it cannot
remove the container, Neo4j is not started, and the message gives the command to finish by hand.

**Neo4j stop.** The marker file `/var/backups/seshat/.neo4j-stopped-by-backup` holds the container id from before the stop until
the container runs again. The unit has `ExecStopPost=seshat-backup --ensure-neo4j-up`, so a timeout or a kill that leaves Neo4j
stopped is repaired. The job starts only a container that it stopped. Do not run `make harness` at 01:30 UTC: a switch that starts
Neo4j while the dump runs fails on the store lock.

**Secrets.** The backup unit loads `/etc/seshat-backup/backup.env` (the R2 key), `/etc/seshat-backup/es.env` (the Elasticsearch
password) and `/etc/seshat-backup/ntfy.env` (the ntfy URL), all root-only; the restore check loads only `backup.env`, never `/opt/seshat/.env`. Nothing secret goes into argv or a log
line. The Neo4j password is read **inside** the container, from its own `NEO4J_AUTH`.

**The alert.** The service has `OnFailure=seshat-backup-failure@backup.service`. That unit loads only `ntfy.env` and sends one
push. The script never pushes its own failure, so one failed run gives one push, also when the R2 settings are missing.

## Files

| File | Purpose |
|---|---|
| `infrastructure/backup/seshat-backup` | The job |
| `infrastructure/backup/seshat-backup.service`, `.timer` | Nightly at 01:30 UTC, `Persistent=true`. Clear of Hindsight (02:30), the freshness review and Docker prune (Sunday 03:00), the `kg_stats` projection of Neo4j (04:00) and the quality monitor (05:00) |
| `infrastructure/backup/seshat-backup-failure@.service` | One push; the instance name (`backup` or `restore-check`) picks the message |
| `infrastructure/backup/seshat-restore-check`, `seshat-backup-restore-check.service`, `.timer` | The restore check. Monthly, the 5th at 06:00 UTC |
| `infrastructure/backup/install-seshat-backup.sh` | The installer (idempotent; `--dry-run` first) |
| `infrastructure/backup/env.example` | The names of `/etc/seshat-backup/backup.env` (bucket, endpoint and key names are settings: a new bucket or `hermes-backups` needs no code change) |

## Owner prerequisites

1. **An R2 bucket for the backup**, jurisdiction EU, no public domain, a bucket lock with one Age rule of 13 days. Either a new
   bucket (recommended: Seshat and Hermes keep separate tokens), or the existing `hermes-backups` bucket with its token (nothing
   new to create; the objects differ by prefix). The settings of the job name the bucket, so master can start with either.
   New bucket: a token with Object Read and Write on that bucket only, in the pass store as `seshat/R2-BACKUP-ACCESS-KEY-ID` and
   `seshat/R2-BACKUP-SECRET-ACCESS-KEY`.
2. **The backup public key** (the same key as the Hindsight backup is fine). The installer needs the primary fingerprint:
   the job never checks which key it encrypts to, so this check at install is the only proof.
3. **The Elasticsearch password** `seshat/ES_BACKUP_PASSWORD` in the pass store (12 or more characters from `A-Z a-z 0-9 . _ ~ + = -`;
   `openssl rand -hex 24` gives one). Master writes it to `/opt/seshat/.env` as `ES_BACKUP_PASSWORD` **before** the next run of
   `scripts/es-security-bootstrap.sh` (the script refuses to run while the name is empty), then runs the bootstrap. That creates
   the role and the user.

## Install and first run (master)

```bash
cd /opt/seshat && git pull --ff-only
# 1. Elasticsearch user (needs ES_BACKUP_PASSWORD in /opt/seshat/.env first)
bash scripts/es-security-bootstrap.sh                       # "ok role seshat_backup", "ok user seshat_backup", "ok authenticate seshat_backup"
# 2. Gateway: its compose entry blanks ES_BACKUP_PASSWORD (a deploy of the gateway; nothing else changes)
# 3. Dry run, then install (the timers stay off)
sudo infrastructure/backup/install-seshat-backup.sh --dry-run --public-key <key file> --expect-fingerprint <fingerprint> \
  --ntfy-from-env-file /opt/seshat/.env --es-password-from-env-file /opt/seshat/.env
sudo infrastructure/backup/install-seshat-backup.sh        --public-key <key file> --expect-fingerprint <fingerprint> \
  --ntfy-from-env-file /opt/seshat/.env --es-password-from-env-file /opt/seshat/.env
# 4. The R2 settings, through standard input (never in argv)
pass show seshat/R2-BACKUP-ACCESS-KEY-ID     | sudo infrastructure/backup/install-seshat-backup.sh --set-env SESHAT_BACKUP_S3_ACCESS_KEY_ID
pass show seshat/R2-BACKUP-SECRET-ACCESS-KEY | sudo infrastructure/backup/install-seshat-backup.sh --set-env SESHAT_BACKUP_S3_SECRET_ACCESS_KEY
printf '%s' '<bucket name>'                                   | sudo infrastructure/backup/install-seshat-backup.sh --set-env SESHAT_BACKUP_S3_BUCKET
printf '%s' 'https://<account id>.eu.r2.cloudflarestorage.com' | sudo infrastructure/backup/install-seshat-backup.sh --set-env SESHAT_BACKUP_S3_ENDPOINT
# 5. One manual run (it stops Neo4j for about a minute; run it when no turn runs)
sudo systemctl start seshat-backup.service && journalctl -u seshat-backup -n 40   # Neo4j is down for about a minute
# 6. Only after step 5 worked
sudo infrastructure/backup/install-seshat-backup.sh --enable-timer
```

Check after step 5: the log says `store postgres: ok`, `store elasticsearch: ok`, `store neo4j: ok`; `docker ps` shows
`cloud-sim-neo4j` up; `ls -l /var/backups/seshat` shows `-rw-------` files; the bucket holds the `.gpg`, `.sha256` and `.counts`
objects of the three stores; the gateway answers a read of memory after the Neo4j restart.

**Alert check.** `sudo systemctl start seshat-backup-failure@backup.service` sends the push once (it is the same unit that
`OnFailure=` starts).

## Restore check (AC 2)

```bash
make test-infra-up                                          # the test stack: Postgres :5433, Neo4j :7688, Elasticsearch :9201
sudo systemctl start seshat-backup-restore-check.service   # all three stores; the unit loads /etc/seshat-backup/backup.env
journalctl -u seshat-backup-restore-check -n 100             # the counts
sudo infrastructure/backup/install-seshat-backup.sh --enable-restore-timer   # the monthly run, after one manual run worked
```

It prints counts only. Record them on the ticket.

Do not start `/usr/local/libexec/seshat-restore-check` by hand without the R2 settings: it fails with
`SESHAT_BACKUP_S3_ENDPOINT is empty`. By hand, `--no-remote` checks the local copies only, and `--store NAME` checks one store.

- **Cleanup is part of the check.** A scratch database, a `restorecheck-*` index or a saved Neo4j graph that cannot be removed or put
  back fails the check with a non-zero exit, and the message starts with `LEFT BEHIND:` and names what stays in the test stack.
- **Postgres:** a scratch database `restore_check` (dropped at the end). The row count of every dumped table must equal the number
  of rows of that table **in the dump itself**, so a busy gateway cannot cause a false alarm.
- **Elasticsearch:** `restorecheck-<index>` (deleted at the end), made from the exported settings and mapping, then a bulk load.
  Each count must equal the count that the backup recorded.
- **Neo4j:** Community has one user database, so a load replaces the graph of the test stack. The check stops the test container,
  **saves its graph** (a dump into the work folder), loads the production copy from a one-shot container, starts the container,
  compares nodes and relationships with the record (within 1 %, at least 20: the gateway can write between the count and the
  stop), and then **puts the saved graph back**, also when a step failed. No production data stays in the test stack. A test
  container that was stopped at the start is stopped again at the end.
- The run holds `/tmp/seshat-pytest.lock`, so it waits for a running pytest and a pytest waits for it. The lock file belongs to the
  account of the test suite: the check opens an existing file read-only (the kernel setting `fs.protected_regular=2` refuses
  root an `O_CREAT` open of another user's file in `/tmp`) and creates a missing one with the owner of `/opt/seshat`, mode 666.
- The test stack has no restart policy. After a reboot the monthly check fails and pushes until someone runs `make test-infra-up`.
- Production is never a target: a service name that does not end in `-test` is refused, and the Elasticsearch URL comes from the
  published port of the test container.
- The local copy must match its `.sha256` file, and the R2 object must carry the same hash. A **full decrypt** of the R2 copy needs the
  private key. The VPS does not hold it. Do that once by hand on the Mac: `gpg --decrypt <object>.gpg`, then compare the
  SHA-256 with the `.sha256` object.

## Restore after a loss (production)

1. Download the three `.gpg` objects of one night. Decrypt them on the Mac with the private key. Check each SHA-256 against its
   `.sha256` object.
2. **Postgres.** `pg_restore --clean --if-exists --no-owner -U agent -d personal_agent < seshat-pg-<stamp>.dump` inside the container
   (`docker exec -i cloud-sim-postgres ...`). `pg_restore` is not `psql`, so a Claude session is not blocked from it. Run the migrations and the `ALTER ROLE ... PASSWORD` steps of the deploy for the roles. A Claude session applies a migration as `docker exec -i cloud-sim-postgres psql -U agent -d personal_agent -v ON_ERROR_STOP=1 < docker/postgres/migrations/NNNN_name.sql`, which asks for approval. The `ALTER ROLE ... PASSWORD` statements are ad hoc SQL: a hook denies them in a Claude session (FRE-1926), so the owner types them in a shell.
3. **Neo4j.** Stop the container. Put the file in a folder as `neo4j.dump`. Run, with the image of the container:
   `docker run --rm --network none --hostname localhost --volumes-from cloud-sim-neo4j -v <folder>:/backups:ro <image> neo4j-admin database load neo4j --from-path=/backups --overwrite-destination=true`.
   Start the container.
4. **Elasticsearch.** Run `scripts/setup-elasticsearch.sh` first (templates and ILM). For each `{"_meta":"index"}` line of the export create the index
   with its `settings` and `mappings` (restore-check shows the call), then send the document lines as a bulk request
   (`{"index":{"_index":<_index>,"_id":<_id>}}` followed by `_source`).

## Not covered

Redis (cache), Tempo, Grafana, Caddy state and `.env` are not in this backup. The file volumes of the gateway
(`seshat_captains_log_cloud`, `seshat_captures_cloud` and the other `seshat_*_cloud` volumes) are not in it either. The
captures also live in `agent-captains-captures-*`, so their loss is covered in part. The Hindsight database has its own backup (FRE-1857).
Whether the hosting provider takes disk snapshots is still unknown.
