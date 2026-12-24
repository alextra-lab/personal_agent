#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# harness.sh — run Hermes, Seshat, or both (FRE-1852, FRE-1868)
#
# Run on the VPS, from the repository root:   make harness HARNESS=hermes|seshat
#                                             make harness HARNESS=both
#                                             make harness-status
#
# The platform (Caddy, cloudflared, Postgres, Elasticsearch, Filebeat, OTel collector, Tempo,
# Grafana) always runs. The Seshat harness and the Hermes harness (the `hermes` Compose project in
# docker/hermes) take turns, or run together (the state `both`, FRE-1868). The state is recorded in
# one state file outside git. A missing file means `seshat`.
#
# One add-on is neither platform nor harness: `filebeat-hermes` (FRE-1854), the shipper of the Hermes
# logs. It sits behind a Compose profile (the Hermes volume must exist), so `up` with no name never
# starts it. `switch hermes` builds it (with the hash of its baked config) and starts it after Hermes:
# it runs `make rebuild-filebeat-hermes`. `switch seshat` leaves it running (nothing writes, so it is
# idle). `up filebeat-hermes` starts it by name, with no build. Do not run `switch hermes` between
# steps 1 and 4 of the FRE-1854 deploy (docker/hermes/README.md): the build needs the template first.
#
# Commands:
#   switch hermes|seshat   stop the other harness, then start this one
#   switch both            start the harness that is not running; stop nothing, and skip the busy check
#   status                 print the state and the running services; exit 1 on a mismatch. The state
#                          `both` expects every service of both harnesses
#   up [SERVICE...]        `up -d` for a deploy: the same as before while Seshat is active; while
#                          Hermes is active it starts platform services only, with --no-deps. The state
#                          `both` acts like `seshat`
#   guard [SERVICE...]     exit 1 if Hermes is active and the command would start a Seshat service. The
#                          state `both` allows every service
#
# Rules that this script keeps:
#   - `switch hermes` and `switch both` first check that the Hindsight env file and the network `seshat_hindsight_model` exist, and
#     refuses with no change if one is missing (FRE-1856).
#   - It stops with `stop`, never `down`. No container, volume or network is removed. The network
#     seshat_hermes_net belongs to Caddy and is never touched.
#   - `restart: unless-stopped` keeps a stopped service stopped after a reboot.
#   - `switch both` starts a harness only when one of its services is not running. A harness that runs
#     in full gets no command, so the running containers stay untouched.
#   - Before it stops the Seshat harness it refuses if a dev job is active or a chat turn is open.
#
# Environment (for tests and for master). With make, give these AFTER the target, as make variables:
# `make harness HARNESS=hermes HARNESS_FORCE=1`. A variable before `make` does not match the owner's
# ask rule (`Bash(make harness:*)`).
#   HARNESS_STATE_FILE     state file (default: telemetry/harness_state under the repository)
#   HARNESS_DRY_RUN=1      print the Docker commands, run none, write no state
#   HARNESS_FORCE=1        skip the busy check
# Both take 0 or 1 only. Any other value stops the script.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STATE_FILE="${HARNESS_STATE_FILE:-$REPO_ROOT/telemetry/harness_state}"
CLOUD_FILE="$REPO_ROOT/docker-compose.cloud.yml"
HERMES_FILE="$REPO_ROOT/docker/hermes/docker-compose.yml"

# One list for each part. tests/scripts/test_harness_switch.py pins them to the two compose files:
# a new service there fails the test until it is put in one list here.
PLATFORM=(postgres elasticsearch tempo otel-collector grafana caddy filebeat cloudflared)
SESHAT=(seshat-gateway seshat-pwa neo4j redis seshat-dev-broker dev-agent-proxy dev-fetch-proxy)
HERMES=(hermes hermes-signal hermes-proxy hindsight hindsight-db)
# FRE-1984: the gateway starts the broker for a coding job and stops it after an idle time, so "stopped" is
# a normal state of it. It stays in SESHAT: `up -d` must still create it, and `switch hermes` stops it. But
# no check below counts it as down. `up`, `switch seshat` and a deploy start it, and the gateway stops it
# again after the idle time (`dev_broker_idle_stop_seconds`, default 10 minutes).
ON_DEMAND=(seshat-dev-broker)
ALWAYS_ON=()
for _name in "${SESHAT[@]}"; do
  [[ " ${ON_DEMAND[*]} " == *" $_name "* ]] || ALWAYS_ON+=("$_name")
done
# Services of the cloud file with a Compose profile. `up` with no name never starts them (the Hermes
# volume may not exist yet), and neither harness owns them.
ADDONS=(filebeat-hermes)

# Open work, read from Postgres in one call: "<active dev jobs> <open chat turns> <recent sessions>".
# - The dev-job states are the ones that hold the one-job slot (dev_jobs_one_active).
# - The gateway keeps its running turns in process memory and reports none. The durable sign of a
#   turn is session_events: a turn always ends with DONE (the `finally` of the stream handler), or
#   with CANCELLED or RUN_ERROR before it. A session whose newest event (turn_status readings left
#   out) is none of these, and is under 30 minutes old, has a turn that runs or waits for the owner.
# - A new turn writes no event until its first phase. The user message bumps sessions.last_active_at
#   at once, so a session that was active in the last 60 seconds also counts. Gap that remains: a
#   turn that has run for over 60 seconds and has written no event yet. The runbook says so.
BUSY_SQL="SELECT
  (SELECT count(*) FROM dev_jobs
    WHERE state IN ('queued', 'running', 'awaiting_budget', 'checking', 'delivering')),
  (SELECT count(*) FROM (
      SELECT DISTINCT ON (session_id) event_type
        FROM session_events
       WHERE event_type <> 'STATE_DELTA' AND created_at > now() - interval '30 minutes'
       ORDER BY session_id, seq DESC) newest
    WHERE event_type NOT IN ('DONE', 'CANCELLED', 'RUN_ERROR')),
  (SELECT count(*) FROM sessions WHERE last_active_at > now() - interval '60 seconds')"

die() {
  echo "harness: $*" >&2
  exit 1
}

# HARNESS_DRY_RUN and HARNESS_FORCE: unset, empty or 0 is off; 1 is on; anything else stops the script.
# So `HARNESS_DRY_RUN=true` never runs for real, and `HARNESS_FORCE=0` never skips the check.
flag() { # flag NAME -> exit 0 when the variable NAME is 1
  case "${!1:-}" in
    1) return 0 ;;
    "" | 0) return 1 ;;
    *) die "$1 must be 0 or 1, not '${!1}'" ;;
  esac
}
for _name in HARNESS_DRY_RUN HARNESS_FORCE; do
  flag "$_name" || true
done

contains() { # contains NEEDLE ITEM...
  local needle="$1" item
  shift
  for item in "$@"; do
    [ "$item" = "$needle" ] && return 0
  done
  return 1
}

run() {
  if flag HARNESS_DRY_RUN; then
    printf '+'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

cloud() { run docker compose -f "$CLOUD_FILE" "$@"; }
hermes() { run docker compose -p hermes -f "$HERMES_FILE" "$@"; }

read_state() {
  local state="seshat"
  if [ -f "$STATE_FILE" ]; then
    state="$(head -n 1 "$STATE_FILE" | tr -d '[:space:]')"
  fi
  case "$state" in
    seshat | hermes | both) printf '%s\n' "$state" ;;
    *) die "the state file holds '$state', not seshat, hermes or both. Fix $STATE_FILE" ;;
  esac
}

# The state for `up` and `guard`. A missing state file reads as `seshat`, which is wrong when Hermes
# runs (a re-clone or a `git clean` removed the file). Then the script refuses and starts nothing.
known_state() {
  local state
  state="$(read_state)" || exit 1 # `set -e` does not reach inside a command substitution
  if [ ! -f "$STATE_FILE" ] && [ -n "$(running hermes)" ]; then
    die "there is no state file ($STATE_FILE), but Hermes services run. Write the state first: make harness HARNESS=hermes (or seshat)"
  fi
  printf '%s\n' "$state"
}

write_state() {
  ! flag HARNESS_DRY_RUN || return 0
  mkdir -p "$(dirname "$STATE_FILE")"
  printf '%s\n' "$1" >"$STATE_FILE.tmp"
  mv "$STATE_FILE.tmp" "$STATE_FILE"
}

busy_check() {
  if flag HARNESS_FORCE; then
    echo "harness: HARNESS_FORCE=1, so the busy check is skipped" >&2
    return 0
  fi
  if flag HARNESS_DRY_RUN; then
    cloud exec -T postgres psql -U agent -d personal_agent -tA -F ' ' -c "$BUSY_SQL"
    return 0
  fi
  local out jobs turns recent
  out="$(docker compose -f "$CLOUD_FILE" exec -T postgres psql -U agent -d personal_agent \
    -tA -F ' ' -c "$BUSY_SQL")" ||
    die "cannot read the dev jobs and the chat turns. Fix that, or set HARNESS_FORCE=1 to skip the check"
  read -r jobs turns recent <<<"$out"
  [[ "${jobs:-}" =~ ^[0-9]+$ && "${turns:-}" =~ ^[0-9]+$ && "${recent:-}" =~ ^[0-9]+$ ]] ||
    die "the busy check gave an answer that I cannot read. Set HARNESS_FORCE=1 to skip the check"
  [ "$jobs" -eq 0 ] || die "refusing to stop Seshat: $jobs dev job(s) active. Wait, or cancel the job"
  [ "$turns" -eq 0 ] || die "refusing to stop Seshat: $turns chat turn(s) open (newest event of the session is not DONE, CANCELLED or RUN_ERROR, under 30 minutes old). Wait, or set HARNESS_FORCE=1"
  [ "$recent" -eq 0 ] || die "refusing to stop Seshat: $recent session(s) had chat activity in the last 60 seconds, and a turn may be starting. Wait a minute, or set HARNESS_FORCE=1"
}

# FRE-1856: `hermes` depends on `hindsight`, so every `up` that names it loads `.env.hindsight` (also with
# --no-deps) and needs the network `seshat_hindsight_model`, which the Seshat file creates when Caddy is
# recreated. Without either, `hermes up -d` fails AFTER the Seshat harness is stopped and the state is written.
# So the switch checks both first, before the busy check and before any change. These are reads: they also run
# in a dry run. The variables are the ones that docker/hermes/docker-compose.yml reads.
hindsight_preflight() {
  local env_file="${HINDSIGHT_ENV_FILE:-/opt/seshat/.env.hindsight}"
  local network="${HINDSIGHT_MODEL_NET_NAME:-seshat_hindsight_model}"
  [ -f "$env_file" ] ||
    die "the Hindsight env file $env_file does not exist, and 'hermes' needs it for every 'up'. Create it from docker/hermes/hindsight/env.example (docker/hermes/README.md, 'Hindsight memory trial', step 1). Nothing was changed"
  docker network inspect "$network" >/dev/null 2>&1 ||
    die "the network $network does not exist, and 'hindsight' needs it. Recreate Caddy first (docker/hermes/README.md, 'Hindsight memory trial', step 0). Nothing was changed"
}

# Start the Hermes harness (the `hermes` project and then the shipper). Used by `switch hermes` and `switch both`.
start_hermes() {
  hermes up -d
  # The shipper needs the Hermes volume, which exists now. It bakes its config into the image, so
  # it is built with the hash of the baked files, by the same make target as a deploy
  # (`make rebuild-filebeat-hermes`). A plain `up -d` would keep an old image, and
  # `make check-filebeat-hermes` would then read no hash. A failure here does not undo the switch.
  run make -C "$REPO_ROOT" rebuild-filebeat-hermes ||
    echo "harness: the add-on ${ADDONS[*]} did not start. Run: make rebuild-filebeat-hermes" >&2
}

# True when one service of the list is not running. $1 is the `running` output, the rest is the list.
any_down() {
  local running_now="$1" name
  shift
  for name in "$@"; do
    grep -qx "$name" <<<"$running_now" || return 0
  done
  return 1
}

cmd_switch() {
  local target="${1:-}"
  case "$target" in
    hermes)
      hindsight_preflight
      busy_check
      write_state hermes
      cloud stop "${SESHAT[@]}"
      start_hermes
      ;;
    seshat)
      write_state seshat
      hermes stop "${HERMES[@]}"
      cloud up -d "${SESHAT[@]}"
      ;;
    both)
      # FRE-1868: start the group that is not running (in full), and stop nothing. No busy check: no
      # service stops. A group that runs in full gets no command, so `up -d` cannot recreate it.
      local cloud_running hermes_running
      cloud_running="$(running cloud)"
      hermes_running="$(running hermes)"
      if any_down "$hermes_running" "${HERMES[@]}"; then
        hindsight_preflight
      fi
      write_state both
      if any_down "$cloud_running" "${ALWAYS_ON[@]}"; then
        cloud up -d "${SESHAT[@]}"
      fi
      if any_down "$hermes_running" "${HERMES[@]}"; then
        start_hermes
      fi
      ;;
    *) die "usage: harness.sh switch hermes|seshat|both" ;;
  esac
  echo "harness: $target is active. Check it with: make harness-status" >&2
}

running() { # running cloud|hermes -> the running service names, one on a line
  local file="$CLOUD_FILE" project=()
  if [ "$1" = hermes ]; then
    file="$HERMES_FILE"
    project=(-p hermes)
  fi
  docker compose "${project[@]}" -f "$file" ps --services --status running
}

cmd_status() {
  local state cloud_running hermes_running name seshat_up=() hermes_up=() platform_up=() addon_up=()
  local on_demand_up=()
  state="$(read_state)"
  cloud_running="$(running cloud)"
  hermes_running="$(running hermes)"
  for name in "${ALWAYS_ON[@]}"; do
    grep -qx "$name" <<<"$cloud_running" && seshat_up+=("$name")
  done
  for name in "${ON_DEMAND[@]}"; do
    grep -qx "$name" <<<"$cloud_running" && on_demand_up+=("$name")
  done
  for name in "${PLATFORM[@]}"; do
    grep -qx "$name" <<<"$cloud_running" && platform_up+=("$name")
  done
  for name in "${HERMES[@]}"; do
    grep -qx "$name" <<<"$hermes_running" && hermes_up+=("$name")
  done
  for name in "${ADDONS[@]}"; do
    grep -qx "$name" <<<"$cloud_running" && addon_up+=("$name")
  done
  echo "active harness (state file): $state"
  echo "platform running (${#platform_up[@]}/${#PLATFORM[@]}): ${platform_up[*]:-none}"
  echo "seshat harness running (${#seshat_up[@]}/${#ALWAYS_ON[@]}): ${seshat_up[*]:-none}"
  echo "on demand, stopped is normal: ${ON_DEMAND[*]} ${#on_demand_up[@]}/${#ON_DEMAND[@]} running"
  echo "hermes harness running (${#hermes_up[@]}/${#HERMES[@]}): ${hermes_up[*]:-none}"
  echo "add-ons running (${#addon_up[@]}/${#ADDONS[@]}): ${addon_up[*]:-none}"
  # With Hermes active no gateway runs to stop the broker, so a running broker is a mismatch too.
  if [ "$state" = hermes ] && [ "$((${#seshat_up[@]} + ${#on_demand_up[@]}))" -gt 0 ]; then
    die "MISMATCH: Hermes is active, but Seshat services run. Run: make harness HARNESS=hermes"
  fi
  if [ "$state" = seshat ] && [ "${#hermes_up[@]}" -gt 0 ]; then
    die "MISMATCH: Seshat is active, but Hermes services run. Run: make harness HARNESS=seshat"
  fi
  if [ "$state" = both ]; then
    local down=()
    for name in "${ALWAYS_ON[@]}"; do
      grep -qx "$name" <<<"$cloud_running" || down+=("$name")
    done
    for name in "${HERMES[@]}"; do
      grep -qx "$name" <<<"$hermes_running" || down+=("$name")
    done
    [ "${#down[@]}" -eq 0 ] ||
      die "MISMATCH: both harnesses are expected, but these services do not run: ${down[*]}. Run: make harness HARNESS=both"
  fi
}

cmd_up() {
  local state service targets=()
  state="$(known_state)"
  if [ "$state" = seshat ] || [ "$state" = both ]; then
    cloud up -d "$@"
    return 0
  fi
  # Hermes is active. --no-deps stops compose from starting the gateway, which caddy, the PWA and
  # (through caddy) filebeat and cloudflared depend on.
  if [ "$#" -eq 0 ]; then
    targets=("${PLATFORM[@]}")
  else
    for service in "$@"; do
      if contains "$service" "${PLATFORM[@]}"; then
        targets+=("$service")
      elif contains "$service" "${ADDONS[@]}"; then
        targets+=("$service")
      elif contains "$service" "${SESHAT[@]}"; then
        echo "harness: Hermes is active, so $service is not started. It starts at: make harness HARNESS=seshat" >&2
      else
        die "unknown service '$service': it is not in the platform, the add-ons or the Seshat harness"
      fi
    done
  fi
  [ "${#targets[@]}" -eq 0 ] || cloud up -d --no-deps "${targets[@]}"
}

cmd_guard() {
  local service state
  state="$(known_state)"
  [ "$state" = hermes ] || return 0
  [ "$#" -gt 0 ] || die "Hermes is active, and this command would start every service. Use: bash infrastructure/scripts/harness.sh up"
  for service in "$@"; do
    if contains "$service" "${SESHAT[@]}"; then
      die "Hermes is active, and $service belongs to the Seshat harness. Run first: make harness HARNESS=seshat"
    fi
  done
}

command="${1:-}"
[ "$#" -eq 0 ] || shift
case "$command" in
  switch) cmd_switch "$@" ;;
  status) cmd_status ;;
  up) cmd_up "$@" ;;
  guard) cmd_guard "$@" ;;
  *) die "usage: harness.sh switch hermes|seshat|both | status | up [SERVICE...] | guard [SERVICE...]" ;;
esac
