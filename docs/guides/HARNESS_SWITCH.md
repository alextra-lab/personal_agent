# Harness switch: Hermes or Seshat (FRE-1852)

Hermes and Seshat do not run at the same time. They share the one local model, and the platform stays on.
The owner decides when to switch. Decision record: the strategy doc, Decided list, 2026-12-13.

| Part | Services | Runs |
|------|----------|------|
| Platform | `postgres`, `elasticsearch`, `tempo`, `otel-collector`, `grafana`, `caddy`, `filebeat`, `cloudflared` | Always |
| Seshat harness | `seshat-gateway`, `seshat-pwa`, `neo4j`, `redis`, `seshat-dev-broker`, `dev-agent-proxy`, `dev-fetch-proxy` | When Seshat is active |
| Hermes harness | `hermes`, `hermes-signal`, `hermes-proxy` (compose project `hermes`; the one-shots `hermes-config` and `hermes-overlay-check` start with it) | When Hermes is active |

The lists are in `infrastructure/scripts/harness.sh`. `tests/scripts/test_harness_switch.py` pins them to
both compose files, so a new service fails the test until someone puts it in a list.

## Switch

Run on the VPS, from `/opt/seshat`. Master runs it, in a time window that the owner gives.

```bash
make harness-status                   # the state and the running services; exit 1 on a mismatch
HARNESS_DRY_RUN=1 make harness HARNESS=hermes   # print the Docker commands, run none, write nothing
make harness HARNESS=hermes           # stop the Seshat harness, start Hermes
make harness HARNESS=seshat           # stop the Hermes harness, start Seshat
```

What a switch does, in this order:

1. To Hermes only: the busy check (below). If it refuses, nothing has changed.
2. It writes the state file `telemetry/harness_state` (outside git; a missing file means `seshat`).
3. It stops the other harness with `docker compose stop`, in one call. It never uses `down`. No container,
   volume or network is removed, and the network `seshat_hermes_net` is never touched.
4. It starts the new harness: `docker compose -p hermes -f docker/hermes/docker-compose.yml up -d`, or
   `up -d` of the seven Seshat services.

A switch is safe to repeat. After a failure, run the same command again.

**Busy check (to Hermes).** The target refuses when:

- a dev job holds the one-job slot (`dev_jobs` in `queued`, `running`, `awaiting_budget`, `checking`,
  `delivering`); or
- a chat turn is open. The gateway keeps its running turns in process memory and reports none, so the
  check reads `session_events`: a session whose newest event (not counting `STATE_DELTA`) is not `DONE`,
  `CANCELLED` or `RUN_ERROR`, and is under 30 minutes old. A turn that waits for an approval counts.

If the check cannot read Postgres, it refuses. `HARNESS_FORCE=1 make harness HARNESS=hermes` skips the
check. Use it only after you looked at the turn yourself (for example a turn that died with the gateway).

## While Hermes is active

`restart: unless-stopped` keeps a stopped service stopped after a reboot, in both projects. Four things
could still start the Seshat harness. All four are closed:

| Command | What happens while Hermes is active |
|---------|-------------------------------------|
| `make deploy`, `make build`, `make build-full` | `deploy.sh` starts through `harness.sh up`: the platform services only, with `--no-deps`. `make build` builds the gateway image and starts nothing. The Seshat harness starts at the next `make harness HARNESS=seshat`, from the new image |
| `make rebuild SERVICE=<seshat service>`, `make rebuild-pwa`, `make up ENV=cloud` | The guard refuses before any build |
| `make rebuild ENV=cloud SERVICE=caddy` (a Caddy recreate) | Allowed. It uses `--no-deps` |
| `docker compose -f docker-compose.cloud.yml up -d caddy` (by hand) | **Starts the gateway.** Caddy, the PWA, Filebeat and Cloudflared depend on it. Always add `--no-deps`, or use `bash infrastructure/scripts/harness.sh up caddy` |

Caddy stays healthy without the gateway: its check reads Caddy's own admin API (port 2019). A request to
the gateway or the PWA through Caddy answers 502 until Seshat is active again.

## After a reboot

Docker starts the containers that were running at shutdown, and leaves the stopped ones stopped. So the
active harness comes back, and the other one stays down. Check it:

```bash
make harness-status       # exit 1 and "MISMATCH" if the containers do not match the state file
make harness HARNESS=$(cat telemetry/harness_state)   # repeat the last switch, if you need it
```

Docker does not enforce `depends_on` at a daemon restart. If `hermes` started before `hermes-signal` was
healthy, run `docker compose -p hermes up -d` (see `docker/hermes/README.md`). The Podman sandbox
runtime of Hermes is a systemd unit and does not depend on the switch.

## Alerts: nothing reaches the owner's phone in a switch

Every path that can reach the phone, and the decision for each:

| Path | Fires when | Decision |
|------|-----------|----------|
| `service/owner_ntfy.py` `push_to_owner`, from `tools/web_search_alerts.py` (search provider failure, search budget) | Inside the gateway process | None. The gateway is stopped, so it sends nothing |
| `push_to_owner` from `llm_client/role_failure_alerts.py` (a background role fails three times in a row) | Inside the gateway process | None. Counters live in memory; a stopped gateway makes no call. Neo4j and Redis stop in the same `stop` call as the gateway (compose stops the gateway first), so no call fails against a half-stopped store |
| `push_to_owner` from `transport/agui/transport.py` (a tool approval that has no answer) | A turn waits for approval | None. The busy check refuses while a turn waits |
| Gateway start (`owner_ntfy_unconfigured`) | Log line only | None |
| Grafana `Grounding: Uncitable Turn Rate` (`config/grafana/provisioning/alerting/grounding_alerting.yaml`, the only alert file) | `noDataState: Alerting`. Without the gateway there are no `grounding_verification_completed` documents, so the rule reads no data and goes to `Alerting` | **No file change.** The rule sends to the contact point `empty`. Master checks after the deploy that `empty` has no integration (read-only: Grafana contact points API or UI). Grafana loads alerting provisioning only at startup, so a rule change would need a Grafana restart, and a stopped Seshat is the case that ADR-0134 names as worth a signal in the UI |
| `scripts/monitors/*` (joinability, cache erosion, delivery ratio, field drift) | Run by hand or by the gateway scheduler; they write documents, they send no push | None |
| Systemd timers (`seshat-soak`, `seshat-docker-prune`) | `seshat-soak` reads the gateway container (daily, 09:00 UTC) | No push. During a Hermes window the daily soak file shows the gateway as unreachable. That is expected |

If a phone alert does arrive during a switch, stop and record the path on FRE-1852.

## Files

| File | Purpose |
|------|---------|
| `infrastructure/scripts/harness.sh` | `switch`, `status`, `up`, `guard` |
| `Makefile` | `harness`, `harness-status`, and the guard in `rebuild`, `rebuild-pwa`, `up` |
| `infrastructure/scripts/deploy.sh` | Starts through `harness.sh up` |
| `.claude/settings.json`, `.claude/hooks/role_commands.py` | The `ask` rules, and the block for a worker and for a worktree |
| `tests/scripts/test_harness_switch.py` | The command lines, with a fake `docker` |
