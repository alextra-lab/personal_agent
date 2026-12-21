# service-health — Step 1 and 2 with the bash tool

Use this file only with the `bash` tool. The `probe_services` tool gives the same four probes
without it. Here are the script itself, one service alone, and the HTTP health endpoints.

## Rules

- The names `postgres`, `neo4j`, `elasticsearch`, `redis` and `tempo` are Docker DNS names. They resolve only inside the `cloud-sim` network. From the host shell use `localhost:<port>`.
- Port 5432 is the wire protocol, not HTTP: `curl http://postgres:5432` always gives a meaningless reply. Use the script for Postgres.

## One service, or the script

The script opens a real Postgres connection and runs `SELECT 1`, reads the Elasticsearch cluster
health, reads the Neo4j HTTP page, and sends a Redis `PING`. It prints one line for each service.
A client that speaks HTTP cannot do the Postgres connection or the Redis `PING`.

```bash
python3 skills/service-health/scripts/probe_services.py all
```

```bash
python3 skills/service-health/scripts/probe_services.py postgres
```

The argument is `postgres`, `elasticsearch`, `neo4j`, `redis` or `all`. Each line reads
`<service>: ok <detail>` or `<service>: FAIL <detail>`. The exit code is 0 when every probed
service answered, 1 when one did not, and 2 for bad usage. No password is printed.

## The HTTP endpoints

A plain `GET` of a listed health endpoint runs without asking:

```bash
curl -fsS http://es-read:9200/_cluster/health
curl -fsS http://neo4j:7474/
curl -fsS http://tempo:3200/status
```

`status` in the first reply is `green`, `yellow` or `red`. A single-node cluster is often
`yellow`: that is up. Only `red` is unhealthy. The Tempo reply holds its version and build.
`/ready` answers `ready` when Tempo takes requests.

## Success

- The answer says whether the probe ran inside the gateway container or on the host.

## Recovery

| Failure | Cause | Next step |
|---|---|---|
| `postgres: FAIL AGENT_DATABASE_URL is not set in this environment` | The script runs where the variable is not set | Say that Postgres cannot be probed from here. Do not guess |
| The same line, from the script through `bash` in the gateway | A pipe, `&&` or anything else ran with the script. Only one plain call of the script gets the database URL (FRE-1732) | Run the script as the whole command, or use the `probe_services` tool |
| `postgres: FAIL psql is not installed in this environment` | The host shell has no client | Run the script through the `bash` tool in the gateway container |
| `FAIL cannot connect to ...` | The service is down, or the name does not resolve from here | Check where the command runs (the Rules above). If it runs in the gateway, the service is down: say so |
| `redis: ok ... asks for a password` | Redis needs authentication, and the probe has no password in its environment | The server is up. Say that PING was not tried with a password |
| `redis: FAIL ... refused the password` | The password of the probe does not match the one of Redis | Report that Redis is up and refuses the password of the gateway. Do not guess the password |
| `elasticsearch: FAIL cluster status red` | Shards are missing | Report `red`. Use the `log-search` skill for `_cat/indices` if asked for the cause |
| HTTP 404 on `/api/status` of Tempo | Wrong status path | Use `/status` or `/api/echo` |

## Governance

- `curl` `GET` of a listed health endpoint runs without asking in NORMAL, ALERT and DEGRADED. Any other host, path or method asks. For Neo4j only `GET http://neo4j:7474/` runs without asking.
- The probe script (`python3 skills/service-health/scripts/probe_services.py`) runs without asking in NORMAL, ALERT and DEGRADED. `psql`, `redis-cli` and any other `python3` command ask the user.
- LOCKDOWN and RECOVERY: `bash` is disabled.
