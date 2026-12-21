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
- Use a real connection for Postgres, not a TCP probe. Port 5432 is the wire protocol, not HTTP, so an HTTP request to it always gives a meaningless reply.
- The health monitor of the local model server records what its last probe saw. Read its newest document before you say that the model server is healthy.
- Any other monitor index is in the `log-search` skill. Load it with `read_skill`.
- A task without the `bash` tool has no read of Tempo: say that Tempo was not probed.

## Step 1 — All four backends

The `probe_services` tool opens a real Postgres connection and runs `SELECT 1`, reads the
Elasticsearch cluster health, reads the Neo4j HTTP page, and sends a Redis `PING`. It runs one
probe for each service, at the same time. It takes no parameter.

```python
probe_services()
```

The result has `services`, with one entry for each of the four: `name`, `status` and `detail`.
It also has `all_ok`, which is true only when all four are `ok`. The status is one of three:

- `ok`: the service answered.
- `failed`: the service did not answer, or no answer came in time. The `detail` says why.
- `not_tested`: the probe could not run (a missing setting, a missing client, a bad value, or a crash). The `detail` says why. It says nothing about the service.

A tool error means that no service could be tested: `unavailable` (no probe could start) or
`bad_output` (all four probes broke). Say so, and do not call a service healthy.

Past the tool's limits, and only with the `bash` tool: read `references/bash-probes.md`, for one service, the HTTP health endpoints and the probe script itself.

## Step 2 — The monitor of the local model server

The monitor writes one document for each probe, in `agent-monitors-slm-health`. Read the newest
document, and use its date field `probed_at`. A range on another field returns nothing and no error.

```python
# The newest probe of the local model server
search_logs(action="search", index="agent-monitors-slm-health", size=1, since="1h")
```

## Success

Check the result before you answer:

- The answer has one line for each service that was asked about, with its status (`ok`, `failed` or `not_tested`) and the detail.
- "Down" rests on a `failed` entry with a failed connection or a bad reply, not on a missing tool, a wrong name or a `not_tested` entry.
- A `not_tested` entry is reported as not tested, with its error line. It is neither up nor down.
- A `yellow` Elasticsearch status is reported as `yellow` and as up.
- A monitor answer gives the time of the newest document. A document older than the probe interval (5 minutes by default) is reported as stale.

## Recovery

| Failure | Cause | Next step |
|---|---|---|
| `postgres` is `not_tested` with `AGENT_DATABASE_URL is not set in this environment` | The probe runs where the variable is not set | Say that Postgres cannot be probed from here. Do not guess. Another call does not change this |
| `postgres` is `not_tested` and the detail says that the Postgres client is not installed | The environment of the probe has no Postgres client | Say that Postgres cannot be probed from here. Another call does not change this |
| `failed` with `cannot connect to ...` | The service is down, or the name does not resolve from the gateway | The service is down: say so |
| `failed` with `no answer within ... seconds` | The service hangs and does not refuse the connection | Report it as not answering. Do not call it healthy |
| `redis` is `ok` with `asks for a password` | Redis needs authentication, and the probe has no password in its environment | The server is up. Say that PING was not tried with a password |
| `redis` is `failed` with `refused the password` | The password of the probe does not match the one of Redis | Report that Redis is up and refuses the password of the gateway. Do not guess the password |
| `elasticsearch` is `failed` with `cluster status red` | Shards are missing | Report `red`. Use the `log-search` skill for `_cat/indices` if asked for the cause |
| One or more entries are `not_tested` with an error line | The probe crashed before it gave a result | Report the entry as not tested, with its error line. Call the tool once more. If it is `not_tested` again, stop |
| Tool error `unavailable` | No probe could start | Call once more. If it fails again, say that the services could not be probed |
| Tool error `bad_output` | All four probes broke | Do not retry. Give the last error line and say that nothing was tested |
| The monitor query returns no document | The window is too short, or the date field is wrong | Check that the date field is `probed_at`. Widen `since` once |
| The same failure twice | — | Stop. Tell the user the service, the error text and what was tried |

## Governance

- `probe_services` is read-only and runs without asking in NORMAL, ALERT and DEGRADED. A helper of the `general` type holds it; a `researcher` does not.
- LOCKDOWN and RECOVERY: `probe_services` is disabled.
