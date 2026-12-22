# Elasticsearch security

> **Ticket:** FRE-361. **Pinned versions:** Elasticsearch 8.19.25, Filebeat 8.19.0, Caddy 2.11.2,
> Grafana 13.1.10, Python `elasticsearch` 8.19.3.

Elasticsearch runs with security **off** until the owner flips it. The code and the compose files
are ready for both states. This guide has the design, the flip, the rollback and the rotation.

## Design

One user for each client. Each user has one narrow role (`docker/elasticsearch/security-roles.json`).
No role can delete an index, manage a cluster or change a template.

| Client | User | Role (indices) | Where the password lives |
|---|---|---|---|
| Gateway (`es_handler`, `es_logger`, queries, tools) | `seshat_gateway` | read, index on `agent-*`, `user-turn-ratings-*` | `ES_GATEWAY_PASSWORD` in `.env` |
| Dev broker | `seshat_dev_broker` | `create_doc` on `agent-logs-*` | `ES_DEV_BROKER_PASSWORD` in `.env` |
| Filebeat | `filebeat_caddy` | `create_doc` on `caddy-access-*` | `ES_FILEBEAT_PASSWORD` in `.env` |
| Hermes log shipper (`filebeat-hermes`, FRE-1854) | `filebeat_hermes` | `create_doc` on `hermes-telemetry-*` | `ES_FILEBEAT_HERMES_PASSWORD` in `.env` |
| Nightly backup (`seshat-backup`, FRE-1881) | `seshat_backup` | read, view_index_metadata on `user-turn-ratings-*`, `agent-captains-captures-*`, `agent-captains-reflections-*`, `agent-insights-*` | `ES_BACKUP_PASSWORD` in `.env`, copied into `/etc/seshat-backup/backup.env` |
| Grafana (9 datasources) | `grafana_es` | read on `agent-*`, `user-turn-ratings-*`, `hermes-telemetry-*` | `GRAFANA_ES_PASSWORD` in `.env` |
| The model (bash `curl`) | `seshat_tools_ro` | read on `agent-*`, `user-turn-ratings-*` | `ES_TOOLS_RO_BASIC` in `.env.caddy` (base64 of `seshat_tools_ro:<password>`) |
| Setup scripts, the owner | `elastic` | built-in superuser | `ELASTIC_PASSWORD` in `.env.elasticsearch` |

**The model never holds a credential.** Its `curl` goes to `es-read:9200`. That name is a Caddy
listener on the internal `es-read` network (10.210.0.0/24). Only Caddy and the gateway join that
network. Caddy allows only the routes of `curl_read` in `config/governance/permissions.yaml`, refuses
every other path (all of `/_security/...` too), refuses a percent sign in the path, drops
`Authorization`, `Es-Security-Runas-User` and `Es-Secondary-Authorization` from the request, and adds
the read-only token. Hermes and every peer outside the subnet get 403.
`tests/scripts/test_caddyfile_es_read.py` pins the route list to `curl_read`.

The eval stack answers `es-read` too, on a separate internal network (`es-read-eval`), with the eval
Elasticsearch. The alias is never on `cloud-sim`.

## Files with secrets

All are on the host, mode 600, outside git.

- `/opt/seshat/.env`: `ES_SECURITY_ENABLED`, `ES_GATEWAY_PASSWORD`, `ES_DEV_BROKER_PASSWORD`,
  `ES_FILEBEAT_PASSWORD`, `ES_FILEBEAT_HERMES_PASSWORD`, `GRAFANA_ES_PASSWORD`, `ES_BACKUP_PASSWORD`. The gateway imports this file whole, so its compose
  entry blanks the passwords of the other clients.
- `/opt/seshat/.env.caddy`: `ES_TOOLS_RO_BASIC`.
- `/opt/seshat/.env.elasticsearch`: `ELASTIC_PASSWORD`. Only the Elasticsearch container and the
  setup scripts read it.

A password must have at least 12 characters, and only the characters `A-Z a-z 0-9 . _ ~ + = -`.
Compose interpolates `$` in `.env`, and Grafana expands `$` in provisioning, so `$` and other shell
characters are not allowed. The bootstrap script and the host scripts refuse anything else, and they
print names only. Generate one with `openssl rand -hex 24`.

## Flip (master, in this order)

1. Write all eight secrets (the six passwords, the base64 token, `ELASTIC_PASSWORD`).
   `ES_FILEBEAT_HERMES_PASSWORD` is new (FRE-1854). Write it only after the new compose file is on the host:
   the bootstrap script re-posts the password of every user, and it refuses to run when this name is empty.
   The compose file hands the flag to the gateway as `AGENT_ELASTICSEARCH_SECURITY_ENABLED`. While
   security is off, a gateway with an empty `ES_GATEWAY_PASSWORD` starts and logs a warning
   (`elasticsearch_credential_missing_security_off`), so a rebuild before this step is safe. With
   security on, the `cloud` gateway refuses to start with an empty password (message: "The cloud
   gateway has no Elasticsearch credential ...").
2. Rebuild Filebeat. Its config is baked into the image: `make rebuild SERVICE=filebeat`. The Hermes shipper
   has its own target: `make rebuild-filebeat-hermes`, then `make check-filebeat-hermes`.
3. Rebuild and recreate the gateway, Caddy and the broker with the new compose file. Security is
   still off. Every client now sends a credential that Elasticsearch ignores.
4. Set `ES_SECURITY_ENABLED=true` in `.env`. Run `docker compose -f docker-compose.cloud.yml up -d
   --no-deps elasticsearch`. It restarts in about 20 seconds. The healthcheck sends no credential
   and counts a 401 as healthy. Recreate the gateway too (`up -d --no-deps seshat-gateway`), so that
   it gets `AGENT_ELASTICSEARCH_SECURITY_ENABLED=true`.
5. Run `bash scripts/es-security-bootstrap.sh`. It creates the roles and the users, and it checks
   that each user can log in. Until it runs, every client gets 401. Filebeat backs off and keeps its
   offset (no loss, no duplicate). The gateway handler drops lines, and counts them.
   Gate (FRE-1854): for 2 minutes after the script, the Caddy Filebeat log shows no 401 and no `security_exception`.
6. Restart Grafana (it loads provisioning at start only).
7. Check: criteria 2 to 6 and 8 to 10 of FRE-361.

Plain HTTP stays. In 8.19.25 security on does not start TLS for HTTP, and the network is internal.

## Rollback

Set `ES_SECURITY_ENABLED=false` and run `up -d --no-deps elasticsearch`. The clients keep their
credentials, and Elasticsearch ignores them. Data stays. The `.security-7` index stays too.

## Rotation

1. Choose the new password. Write it where the client reads it (table above).
2. Run `scripts/es-security-bootstrap.sh`. It replaces the stored password.
3. Restart the client (gateway, broker, Filebeat, Grafana) or recreate Caddy for the proxy token.

`ELASTIC_PASSWORD` is only the seed of the `elastic` user. After the first start with security on,
the stored password is the one in effect. To change it, use `POST /_security/user/elastic/_password`
as `elastic`, and update `.env.elasticsearch` so the setup scripts keep working. The Elasticsearch
healthcheck does not use this password, so a rotation of it never makes the container unhealthy, and
the gateway, Grafana and Filebeat (which wait on that check) keep running.

## Host scripts

`scripts/setup-elasticsearch.sh`, `scripts/reindex-agent-logs.sh` and `scripts/soak/fre-380-stage1-soak.sh`
run as `elastic`. They read `ELASTIC_PASSWORD` from the environment or from `.env.elasticsearch`, and
hand it to curl through a file descriptor (`scripts/lib/es_elastic.sh`; the bootstrap script uses the
same reader). If `.env.elasticsearch` exists but the account cannot read it, the script prints that
fact (no value) and goes on without a credential, which is right while security is off. The Python
host scripts use `build_es_client()`, so they
read `AGENT_ELASTICSEARCH_USERNAME` and `AGENT_ELASTICSEARCH_PASSWORD` (set both, or neither).

## Behaviours settled in the rehearsal (test stack, :9201)

- `elastic` with `ELASTIC_PASSWORD` works on an existing data dir. The data survives.
- Plain HTTP works with security on. `https://` fails.
- The ILM `delete` phase still runs after the flip, for a policy written before or after it.
- Filebeat on a 401: errors and back-off, offset unchanged, nothing lost or doubled.
- `create_doc` allows only `op_type=create`. A `PUT` with an explicit id gets 403. The broker passes
  no id.
- `?refresh=true` needs the `maintenance` privilege, so no client sends it.
- A plain `POST /_security/user/_password` as a read-only user changes that user's own password.
  Only the Caddy proxy stops it.

## Elasticsearch down or not ready at the gateway start (FRE-1851)

The gateway starts without Elasticsearch. The container command waits for it at most 60 seconds
(Neo4j, which memory needs, has no limit), then starts and prints one line. The handler attach
retries in the background without an end: fast at first, then every 60 seconds, with one log line
(`elasticsearch_attach_continuing`) and no line per try. After the attach, the brainstem jobs and
the Captain's Log backfill write again (`brainstem_es_client_attached`). `/health` answers 200 with
`elasticsearch: disconnected` meanwhile, and the container health check does not fail on it.

What is lost while there is no attach: the application logs of that time in `agent-logs-*`, and the
documents that have no copy on disk (sub-agent captures, cache-reset cadence documents, the
Elasticsearch copy of a turn rating). Captures and reflections are replayed by the backfill.

## Not covered

Ad hoc scripts under `scripts/audit/`, `scripts/archive/`, `scripts/eval_04*.py` and the research
probes that call Elasticsearch over plain HTTP need `AGENT_ELASTICSEARCH_*` or their own credential
after the flip. They are not on a schedule.
