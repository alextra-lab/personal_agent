---
name: service-health
description: Probes whether Postgres, Elasticsearch, Neo4j, Redis and Tempo answer, and reads the health monitor of the local model server. Tests the four backends with the probe_services tool, reads the Tempo status with curl and the monitor with the search_logs tool. Use when the task is whether a service is up, reachable or healthy, before saying that it is up or down. Not for model-call latency, which the `model-latency` skill gives, for the data of the knowledge graph, which the `graph-inspection` skill gives, or for the other monitor indices, which the `log-search` skill gives.
metadata:
  provides-tools: search_logs, probe_services
---

# service-health — Is each service healthy?

## Rules

- Probe the live endpoint before you say that a service is healthy or down.
- A log search is not a probe. The `message` field of a log holds only the event name, so a search for a service name finds nothing, and a count of 0 is no proof that the service is healthy.
- Use a real connection for Postgres, not a TCP probe. Port 5432 is the wire protocol, not HTTP: `curl http://postgres:5432` always gives a meaningless reply.
- The names `postgres`, `neo4j`, `elasticsearch`, `redis` and `tempo` are Docker DNS names. They resolve only inside the `cloud-sim` network. From the host shell use `localhost:<port>`.
- Only a task that holds the `bash` tool can use the script and the `curl` reads below (they are marked). Any other task uses the tools in this file.
- The health monitor of the local model server records what its last probe saw. Read its newest document before you say that the model server is healthy.
- Any other monitor index is in the `log-search` skill. Load it with `read_skill`.

## Step 1 — All four backends

The `probe_services` tool opens a real Postgres connection and runs `SELECT 1`, reads the
Elasticsearch cluster health, reads the Neo4j HTTP page, and sends a Redis `PING`. It takes no
parameter.

```python
probe_services()
```

The result has `services`, with one entry for each of the four: `name`, `ok` and `detail`. It
also has `all_ok`. A service that does not answer is an entry with `ok` false and the reason in
`detail`, and the other three entries are still there. A tool error (`timeout`, `unavailable`,
`bad_output`) means that no probe ran: say so, and do not call a service healthy.

### Only with the `bash` tool: one service, or the script

The tool runs this script. With `bash` you can also probe one service:

```bash
python3 skills/service-health/scripts/probe_services.py all
```

```bash
python3 skills/service-health/scripts/probe_services.py postgres
```

The argument is `postgres`, `elasticsearch`, `neo4j`, `redis` or `all`. Each line reads
`<service>: ok <detail>` or `<service>: FAIL <detail>`. The exit code is 0 when every probed
service answered, 1 when one did not, and 2 for bad usage. No password is printed.

## Step 2 — Only with the `bash` tool: the HTTP endpoints

A plain `GET` of a listed health endpoint runs without asking:

```bash
curl -fsS http://elasticsearch:9200/_cluster/health
curl -fsS http://neo4j:7474/
curl -fsS http://tempo:3200/status
```

`status` in the first reply is `green`, `yellow` or `red`. A single-node cluster is often
`yellow`: that is up. Only `red` is unhealthy. The Tempo reply holds its version and build.
`/ready` answers `ready` when Tempo takes requests. A task without `bash` has no read of Tempo:
say that Tempo was not probed.

## Step 3 — The monitor of the local model server

The monitor writes one document for each probe, in `agent-monitors-slm-health`. Read the newest
document, and use its date field `probed_at`. A range on another field returns nothing and no error.

```python
# The newest probe of the local model server
search_logs(action="search", index="agent-monitors-slm-health", size=1, since="1h")
```

## Success

Check the result before you answer:

- The answer has one line for each service that was asked about, with `ok` or the error text.
- "Down" rests on a failed connection or a bad reply, not on a missing tool or a wrong name.
- A `yellow` Elasticsearch status is reported as `yellow` and as up.
- A monitor answer gives the time of the newest document. A document older than the probe interval (5 minutes by default) is reported as stale.
- The answer says whether the probe ran inside the gateway container or on the host.

## Recovery

| Failure | Cause | Next step |
|---|---|---|
| `postgres: FAIL AGENT_DATABASE_URL is not set in this environment` | The script runs where the variable is not set | Say that Postgres cannot be probed from here. Do not guess |
| The same line, from the script through `bash` in the gateway | A pipe, `&&` or anything else ran with the script. Only one plain call of the script gets the database URL (FRE-1732) | Run the script as the whole command, or use the `probe_services` tool |
| `postgres: FAIL psql is not installed in this environment` | The host shell has no client | Use the `probe_services` tool, or the `bash` tool in the gateway container |
| `FAIL cannot connect to ...` | The service is down, or the name does not resolve from here | Check where the command runs (the Rules above). If it runs in the gateway, the service is down: say so |
| `redis: ok ... asks for a password` | Redis needs authentication | The server is up. Say that PING was not tried with a password |
| `elasticsearch: FAIL cluster status red` | Shards are missing | Report `red`. Use the `log-search` skill for `_cat/indices` if asked for the cause |
| The monitor query returns no document | The window is too short, or the date field is wrong | Check that the date field is `probed_at`. Widen `since` once |
| HTTP 404 on `/api/status` of Tempo | Wrong status path | Use `/status` or `/api/echo` |
| The same failure twice | — | Stop. Tell the user the service, the error text and what was tried |

## Governance

- `probe_services` is read-only and runs without asking in NORMAL, ALERT and DEGRADED. A helper of the `general` type holds it; a `researcher` does not.
- `curl` `GET` of a listed health endpoint runs without asking in NORMAL, ALERT and DEGRADED. Any other host, path or method asks. For Neo4j only `GET http://neo4j:7474/` runs without asking.
- The probe script (`python3 skills/service-health/scripts/probe_services.py`) runs without asking in NORMAL, ALERT and DEGRADED. `psql`, `redis-cli` and any other `python3` command ask the user.
- LOCKDOWN and RECOVERY: `bash` is disabled, and so is `probe_services`.
