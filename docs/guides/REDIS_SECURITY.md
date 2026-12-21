# Redis password

> **Ticket:** FRE-1915. **Pinned versions:** Redis 7.4.12, Python `redis` 8.1.0.

Redis holds the event bus (Redis Streams). Until FRE-1915 it had no password. A `run_python`
sandbox with network access (ADR-0156 D8.6) could send `PING` to `redis:6379` and read or write the
bus. Postgres, Neo4j and Elasticsearch need a credential. Redis now does too.

## Design

- The secret is `REDIS_PASSWORD` in `/opt/seshat/.env` (and in `pass`, as for the Elasticsearch
  passwords, `docs/guides/ES_SECURITY.md`).
- Compose hands it to the `redis` service as `REDIS_PASSWORD`, and to the gateway as
  `AGENT_EVENT_BUS_REDIS_PASSWORD` (the `event_bus_redis_password` setting, a `SecretStr`).
  The gateway entry blanks the raw `REDIS_PASSWORD`, because `env_file` imports `.env` whole.
- **The password is never part of `AGENT_EVENT_BUS_REDIS_URL`.** That URL shows in the prompt of the
  model, in probe output and in log lines. Each client passes the password as the `password`
  keyword of `redis.asyncio.from_url` (`redis_auth_kwargs()` in `events/redis_backend.py`).
- Redis reads `requirepass` from a config file on stdin, so the password is not in argv (`ps`). The
  value is still in the container environment, as for the other secrets: `docker inspect` shows it in
  `Config.Env`. The healthcheck sets `REDISCLI_AUTH` so that the password is not in argv either, and
  reads `PONG`, because `redis-cli ping` exits 0 on a `NOAUTH` reply.
- The command runs `docker-entrypoint.sh redis-server`, not `redis-server` alone. The entrypoint of the
  image drops to the `redis` user (uid 999) only when its first argument is `redis-server`. A bare
  `sh -c` would keep Redis running as root.
- An empty or unset `REDIS_PASSWORD` starts Redis with no password. Compose uses `${REDIS_PASSWORD:-}`,
  never `${REDIS_PASSWORD:?}`.

| Client | How it gets the password |
|---|---|
| Event bus (`RedisStreamBus.connect`), transport, brainstem consumers | the bus, `redis_auth_kwargs()` |
| Joinability scheduler (`scheduler_runner._open_redis`) | `redis_auth_kwargs()` |
| Host script `scripts/monitors/joinability_probe.py` | `redis_auth_kwargs()` (set `AGENT_EVENT_BUS_REDIS_PASSWORD` in the host `.env`) |
| `probe_services` tool and `skills/service-health/scripts/probe_services.py` | `AGENT_EVENT_BUS_REDIS_PASSWORD`, sent as `AUTH` before `PING`. The tool cuts the value from every line |
| Compose healthcheck | `REDISCLI_AUTH` from the container environment |
| `docker-compose.yml` (dev) and `docker-compose.eval.yml` (`redis-eval`) | none. The dev file is for a local machine with no sandbox on its network. `redis-eval` is a separate instance that holds no production data (FRE-1342), and the eval gateways set their own URL and no password |

The model's `bash` tool starts its child with an allowlisted environment, so the password is not in
`env`. The probe script is the one reviewed credential script that gets it
(`_SCRIPT_CREDENTIAL_NAMES` in `tools/primitives/bash.py`).

A password must use only the characters `A-Z a-z 0-9 . _ ~ + = -`. Compose interpolates `$` in
`.env`, and the config file on stdin splits on spaces and quotes. Generate one with
`openssl rand -hex 24`. The shell of the `redis` command refuses any other character: it prints a fixed
message without the value and exits 1 (Redis would print the config line, password included, to
`docker logs`).

## Deploy (master, in this order)

1. Write `REDIS_PASSWORD` to `/opt/seshat/.env` and to `pass`. Never print it.
2. Pull the new compose file and rebuild the gateway: `make rebuild SERVICE=seshat-gateway`. This
   already recreates the gateway (`up -d --no-deps`). The gateway then holds the password, and Redis
   still runs open until the next step.
3. Recreate Redis **and** the gateway in one command, so that the two sides match:
   `docker compose -f docker-compose.cloud.yml up -d --no-deps --force-recreate redis seshat-gateway`.
   A gateway without the password against a Redis with one gets `NOAUTH`, and it falls back to the
   no-op bus (`event_bus_redis_connect_failed`). The reverse is safe: with the password set, redis-py
   8.1.0 logs in with `HELLO 3 AUTH default <pw>`, and a Redis with no password accepts that (checked on
   the pinned image). So the order of the two restarts does not break the bus.
4. Check, from a throwaway container on the `cloud-sim` network, that `PING` without the password
   answers `NOAUTH`, and that `PING` with it answers `PONG`.
5. Check `/health`, and that `agent-logs-*` holds new `event_published` and `event_processed` events.

The stream data is in the `redis_data_cloud` volume (`appendonly yes`). A restart keeps it.

## Known limits

- An empty `REDIS_PASSWORD` starts Redis open, with no warning. This is by design (`${VAR:-}`), so that a
  rebuild before the secret exists does not stop Redis.
- The probe sends a one-argument `AUTH` (`AUTH <pw>`). An open Redis answers it with an error, so
  `probe_services` reports `refused the password` while Redis has no password and the gateway has one.
  That happens only during the deploy window.

## Rollback

Remove `REDIS_PASSWORD` from `.env` (or set it empty) and run the same `up -d --no-deps redis
seshat-gateway`. Redis starts with no password, and the gateway sends none.

## Open question (not part of FRE-1915)

Should a `run_python` sandbox with network access reach the internal data stores at all? An
egress-only network would close the whole class. That changes ADR-0156 D8.6 and needs the owner's
design decision.
