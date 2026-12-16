# Harness switch: Hermes, Seshat or both (FRE-1852, FRE-1868)

The state is `seshat`, `hermes` or `both`. In `seshat` and `hermes`, one harness runs at a time. In `both`
(FRE-1868, owner decision 2026-12-16), the two harnesses run together, and tests go to one harness at a time.
The platform stays on in every state. The owner decides when to switch. Decision record: the strategy doc, Decided list, 2026-12-13.

| Part | Services | Runs |
|------|----------|------|
| Platform | `postgres`, `elasticsearch`, `tempo`, `otel-collector`, `grafana`, `caddy`, `filebeat`, `cloudflared` | Always |
| Seshat harness | `seshat-gateway`, `seshat-pwa`, `neo4j`, `redis`, `seshat-dev-broker`, `dev-agent-proxy`, `dev-fetch-proxy` | When Seshat is active, or in `both` |
| Hermes harness | `hermes`, `hermes-signal`, `hermes-proxy` (compose project `hermes`; the one-shots `hermes-config` and `hermes-overlay-check` start with it) | When Hermes is active, or in `both` |

The lists are in `infrastructure/scripts/harness.sh`. `tests/scripts/test_harness_switch.py` pins them to
both compose files, so a new service fails the test until someone puts it in a list.

## Switch

Run on the VPS, from `/opt/seshat`. Master runs it, in a time window that the owner gives.

```bash
make harness-status                   # the state and the running services; exit 1 on a mismatch
make harness HARNESS=hermes HARNESS_DRY_RUN=1   # print the Docker commands, run none, write nothing
make harness HARNESS=hermes           # stop the Seshat harness, start Hermes
make harness HARNESS=seshat           # stop the Hermes harness, start Seshat
make harness HARNESS=both             # start the harness that is not running; stop nothing
```

What a switch does, in this order:

0. To Hermes only (FRE-1856): it checks that the Hindsight env file (`HINDSIGHT_ENV_FILE`, default `/opt/seshat/.env.hindsight`) exists and that the Docker network `seshat_hindsight_model` exists (Caddy creates it). `hermes` needs both for every `up`. If one is missing it refuses with a message, before the busy check, and changes nothing. A dry run does the same two reads.
1. To Hermes only: the busy check (below). If it refuses, nothing has changed.
2. It writes the state file `telemetry/harness_state` (outside git). A missing file means `seshat`, unless Hermes services run: then `up` and `guard` refuse and start nothing, because a re-clone or a `git clean` removed the file. Write it with `make harness HARNESS=...`.
3. It stops the other harness with `docker compose stop`, in one call. It never uses `down`. No container,
   volume or network is removed, and the network `seshat_hermes_net` is never touched.
4. It starts the new harness: `docker compose -p hermes -f docker/hermes/docker-compose.yml up -d`, or
   `up -d` of the seven Seshat services.

`switch both` (FRE-1868) starts a harness only when at least one of its services is not running. It starts
the Seshat harness with `up -d` of the seven Seshat services, and the Hermes harness with the Hindsight
checks of step 0, `hermes up -d` and the shipper build. A harness that runs in full gets no command, so
Compose cannot recreate its containers. It stops nothing, so it skips the busy check. It writes the state
`both` after the Hindsight checks and before the first start. Switching from `both` to `seshat` or `hermes`
stops the other harness as before, with the busy check for `hermes`.

In the state `both`:

- `guard` allows every service, and `up` acts as in `seshat` (a plain `up -d`; no `--no-deps`).
- `status` expects every service of both harnesses. If one service of either harness is down, it names the
  service, prints `MISMATCH` and exits 1.
- A deploy, `make rebuild SERVICE=seshat-gateway` and the other Seshat targets pass the guard.

Give the options as make variables, **after** the target. A variable before `make` does not match the
owner's ask rule `Bash(make harness:*)`, and the command would run without a prompt.

A switch is safe to repeat. After a failure, run the same command again.

**Busy check (to Hermes).** The target refuses when:

- a dev job holds the one-job slot (`dev_jobs` in `queued`, `running`, `awaiting_budget`, `checking`,
  `delivering`);
- a chat turn is open. The gateway keeps its running turns in process memory and reports none, so the
  check reads `session_events`. Every turn ends with `DONE` (the `finally` of the stream handler), and
  a cancel or an error writes `CANCELLED` or `RUN_ERROR` before it. A session whose newest event (not
  counting `STATE_DELTA`) is none of these, and is under 30 minutes old, has an open turn. A turn that
  waits for an approval counts; or
- a session had chat activity in the last 60 seconds (`sessions.last_active_at`). A new turn writes no
  event until its first phase, but its user message bumps this time at once.

**What the check does not see:** a turn that has run for over 60 seconds and has written no event yet
(for example a long prefill on the local model). Ask the owner to confirm that no turn runs before the
switch. If the check cannot read Postgres, it refuses. `HARNESS_FORCE=1` skips it (`HARNESS_FORCE` and `HARNESS_DRY_RUN` take `0` or `1` only; any other value stops the script); use it only after you
looked at the turn yourself (for example a turn that died with the gateway). A crash of the gateway leaves
a session without `DONE`, and the check refuses for up to 30 minutes. That is the safe direction.

## While Hermes is active

`restart: unless-stopped` keeps a stopped service stopped after a reboot, in both projects. These commands
could still start the Seshat harness. Each is closed, except the last:

| Command | What happens while Hermes is active |
|---------|-------------------------------------|
| `make deploy`, `make build`, `make build-full` | `deploy.sh` starts through `harness.sh up`: the platform services only, with `--no-deps`. `make build` builds the gateway image and starts nothing. The Seshat harness starts at the next `make harness HARNESS=seshat`, from the new image |
| `make rebuild SERVICE=<seshat service>`, `make rebuild-pwa`, `make up ENV=cloud` (all services or a Seshat service), `make restart ENV=cloud` (all services or a Seshat service) | The guard refuses before any build or start |
| `make up ENV=cloud SERVICE=caddy` (also `filebeat`, `cloudflared`), `make tunnel-up` | Go through `harness.sh up`, which adds `--no-deps`. `docker compose start cloudflared` starts its stopped dependencies (caddy, the gateway, the PWA), measured on a scratch project on Compose v5.5.1, so `tunnel-up` no longer uses `start` |
| `make restart ENV=cloud SERVICE=<platform service>` | Allowed and plain. Measured on a scratch project: `restart` starts the named service if it is stopped, and starts no stopped dependency or dependent of it |
| `make rebuild ENV=cloud SERVICE=caddy` (a Caddy recreate) | Allowed. It uses `--no-deps` |
| `docker compose -f docker-compose.cloud.yml up -d caddy` (by hand) | **Starts the gateway.** Caddy, the PWA, Filebeat and Cloudflared depend on it. Always add `--no-deps`, or use `bash infrastructure/scripts/harness.sh up caddy` |

Caddy stays healthy without the gateway: its check reads Caddy's own admin API (port 2019). A request to
the gateway or the PWA through Caddy answers 502 until Seshat is active again.

## First deploy of this change

Today both harnesses run and there is no state file. `make deploy` then refuses (it would read the missing
file as `seshat` while Hermes runs). Write the state first, on the VPS, before the deploy:
`mkdir -p telemetry && echo seshat > telemetry/harness_state`. Then deploy, then switch.

## After a reboot

Docker starts the containers that were running at shutdown, and leaves the stopped ones stopped. So the
active harness comes back, and the other one stays down. Check it:

```bash
make harness-status       # exit 1 and "MISMATCH" if the containers do not match the state file
make harness HARNESS=$(cat telemetry/harness_state)   # repeat the last switch, if you need it (also for `both`)
```

Docker does not enforce `depends_on` at a daemon restart. If `hermes` started before `hermes-signal` was
healthy, run `docker compose -p hermes up -d` (see `docker/hermes/README.md`). The Podman sandbox
runtime of Hermes is a systemd unit and does not depend on the switch.

## The state `both` and the host readers of the state file

Two host scripts read `telemetry/harness_state` themselves. Both treat `both` as `hermes`, because Hermes and
Hindsight run in `both`:

- The heartbeat (`docker/hermes/heartbeat/harness-heartbeat`) writes `state=hermes` when the file says `both`.
  The Hindsight Grafana rules read only the heartbeat, and they trust `state=hermes`, so they stay active.
  No rule reads a `both` line, and no rule file changed.
- The nightly backup (`docker/hermes/backup/hindsight-backup`) does not skip in `both`. It waits for
  `hindsight-db` at boot, as in `hermes`, and it logs no warning.

Both scripts run from copies on the host (`/usr/local/libexec`). After a change, reinstall them
(`install-harness-heartbeat.sh` and `install-hindsight-backup.sh`, no options; both are idempotent and enable
nothing).

## Alerts: nothing reaches the owner's phone in a switch

Every path that can reach the phone, and the decision for each:

| Path | Fires when | Decision |
|------|-----------|----------|
| `service/owner_ntfy.py` `push_to_owner`, from `tools/web_search_alerts.py` (search provider failure, search budget) | Inside the gateway process | None. The gateway is stopped, so it sends nothing |
| `push_to_owner` from `llm_client/role_failure_alerts.py` (a background role fails three times in a row) | Inside the gateway process | None. Counters live in memory; a stopped gateway makes no call. Neo4j and Redis stop in the same `stop` call as the gateway (compose stops the gateway first), so no call fails against a half-stopped store |
| `push_to_owner` from `transport/agui/transport.py` (a tool approval that has no answer) | A turn waits for approval | None. The busy check refuses while a turn waits |
| Gateway start (`owner_ntfy_unconfigured`) | Log line only | None |
| Grafana `Grounding: Uncitable Turn Rate` (`config/grafana/provisioning/alerting/grounding_alerting.yaml`, the only alert file) | `noDataState: Alerting`. Without the gateway there are no `grounding_verification_completed` documents, so the rule reads no data and goes to `Alerting` within a minute | **No file change.** The rule sends to the contact point `empty`. **Before the first live switch**, master checks that `empty` has no integration (read-only: Grafana contact points API or UI). If it has one, stop and ask the owner: the first switch would page the phone. Grafana loads alerting provisioning only at startup, so a rule change needs a Grafana restart. The `Alerting` state in the UI during a Hermes window is expected |
| `scripts/monitors/*` (joinability, cache erosion, delivery ratio, field drift) | Run by hand or by the gateway scheduler; they write documents, they send no push | None |
| Systemd timers (`seshat-soak`, `seshat-docker-prune`, `hermes-podman-check`, `hermes-podman-canary`, `hermes-output-prune`, and the system ones) | `seshat-soak` reads the gateway container (daily, 09:00 UTC) | No push. No unit file in `/etc/systemd/system`, `/etc/cron*`, `/usr/local/bin`, `/usr/local/sbin` or `/usr/local/libexec` names ntfy, the gateway, Neo4j or Redis, except the soak script. During a Hermes window the daily soak file shows the gateway as unreachable. That is expected |
| The master-stall watcher of FRE-1550 (`gating_watcher.py`, ntfy) | A stalled master session | Not in this repository (the dispatch machinery is retired). It does not probe the gateway, Neo4j or Redis |

If a phone alert does arrive during a switch, stop and record the path on FRE-1852.

## Files

| File | Purpose |
|------|---------|
| `infrastructure/scripts/harness.sh` | `switch`, `status`, `up`, `guard` |
| `Makefile` | `harness`, `harness-status`, and the guard in `rebuild`, `rebuild-pwa`, `up` |
| `infrastructure/scripts/deploy.sh` | Starts through `harness.sh up` |
| `.claude/settings.json`, `.claude/hooks/role_commands.py` | The `ask` rules, and the block for a worker and for a worktree |
| `tests/scripts/test_harness_switch.py` | The command lines, with a fake `docker` |
