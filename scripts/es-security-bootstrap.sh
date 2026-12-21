#!/usr/bin/env bash
# Create the Elasticsearch roles and users of the clients (FRE-361).
#
# Run it once as `elastic`, after the flip (ES_SECURITY_ENABLED=true, then
# `up -d --no-deps elasticsearch`). It is idempotent: a PUT of a role and a POST of a user replace
# the stored definition. Re-run it after a password rotation.
#
# It reads each password from the file that the client of that password reads. Values are never
# printed, never put in a command line (curl reads its credential from a config file descriptor,
# and jq reads the password from its environment), and never sourced into the shell.
#
#   ES_BOOTSTRAP_ELASTIC_ENV_FILE  (default /opt/seshat/.env.elasticsearch)  ELASTIC_PASSWORD
#   ES_BOOTSTRAP_ENV_FILE          (default /opt/seshat/.env)                 ES_GATEWAY_PASSWORD
#                                       ES_DEV_BROKER_PASSWORD, ES_FILEBEAT_PASSWORD, ES_FILEBEAT_HERMES_PASSWORD,
#                                       GRAFANA_ES_PASSWORD, ES_BACKUP_PASSWORD
#   ES_BOOTSTRAP_CADDY_ENV_FILE    (default /opt/seshat/.env.caddy)           ES_TOOLS_RO_BASIC
#                                       (base64 of "seshat_tools_ro:<password>"; the script decodes it)
#
# The `elastic` password is the one stored in the cluster, not the ELASTIC_PASSWORD of a later start:
# the bootstrap password works only until the first change of the user (docs/guides/ES_SECURITY.md).
#
# Usage:
#   bash scripts/es-security-bootstrap.sh
#   ES_URL=http://localhost:9201 ES_BOOTSTRAP_ENV_FILE=/path/env bash scripts/es-security-bootstrap.sh

set -euo pipefail
umask 077

ES_URL="${ES_URL:-http://localhost:9200}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
ROLES_FILE="${ES_BOOTSTRAP_ROLES_FILE:-$PROJECT_ROOT/docker/elasticsearch/security-roles.json}"
ELASTIC_ENV_FILE="${ES_BOOTSTRAP_ELASTIC_ENV_FILE:-/opt/seshat/.env.elasticsearch}"
MAIN_ENV_FILE="${ES_BOOTSTRAP_ENV_FILE:-/opt/seshat/.env}"
CADDY_ENV_FILE="${ES_BOOTSTRAP_CADDY_ENV_FILE:-/opt/seshat/.env.caddy}"

# user:role  <-  password variable, file
USERS=(seshat_gateway seshat_dev_broker filebeat_caddy filebeat_hermes grafana_es seshat_backup seshat_tools_ro)

declare -A PASSWORDS=()
failures=0

fail() {
  echo "  x $*" >&2
  failures=$((failures + 1))
}

# env_value and es_password_chars_ok come from the shared helper, so the host scripts read and
# check a password the same way.
# shellcheck source=lib/es_elastic.sh
source "$SCRIPT_DIR/lib/es_elastic.sh"

# check_secret <label> <value>: a password must be usable inside a curl config line.
check_secret() {
  local label="$1" value="$2"
  if [[ -z "$value" ]]; then
    fail "$label is missing or empty"
    return 1
  fi
  if [[ ${#value} -lt 12 ]]; then
    fail "$label is shorter than 12 characters"
    return 1
  fi
  if ! es_password_chars_ok "$value"; then
    fail "$label holds a character outside [A-Za-z0-9._~+=-]"
    return 1
  fi
}

load_passwords() {
  local elastic gateway broker filebeat filebeat_hermes grafana backup basic decoded
  elastic="$(env_value "$ELASTIC_ENV_FILE" ELASTIC_PASSWORD)"
  gateway="$(env_value "$MAIN_ENV_FILE" ES_GATEWAY_PASSWORD)"
  broker="$(env_value "$MAIN_ENV_FILE" ES_DEV_BROKER_PASSWORD)"
  filebeat="$(env_value "$MAIN_ENV_FILE" ES_FILEBEAT_PASSWORD)"
  filebeat_hermes="$(env_value "$MAIN_ENV_FILE" ES_FILEBEAT_HERMES_PASSWORD)"
  grafana="$(env_value "$MAIN_ENV_FILE" GRAFANA_ES_PASSWORD)"
  backup="$(env_value "$MAIN_ENV_FILE" ES_BACKUP_PASSWORD)"
  basic="$(env_value "$CADDY_ENV_FILE" ES_TOOLS_RO_BASIC)"
  decoded=""
  if [[ -n "$basic" ]]; then
    decoded="$(printf '%s' "$basic" | base64 -d 2>/dev/null || true)"
    if [[ "$decoded" != seshat_tools_ro:* ]]; then
      fail "ES_TOOLS_RO_BASIC is not base64 of seshat_tools_ro:<password>"
      decoded=""
    else
      decoded="${decoded#seshat_tools_ro:}"
    fi
  fi
  check_secret "ELASTIC_PASSWORD" "$elastic" || true
  check_secret "ES_GATEWAY_PASSWORD" "$gateway" || true
  check_secret "ES_DEV_BROKER_PASSWORD" "$broker" || true
  check_secret "ES_FILEBEAT_PASSWORD" "$filebeat" || true
  check_secret "ES_FILEBEAT_HERMES_PASSWORD" "$filebeat_hermes" || true
  check_secret "GRAFANA_ES_PASSWORD" "$grafana" || true
  check_secret "ES_BACKUP_PASSWORD" "$backup" || true
  check_secret "ES_TOOLS_RO_BASIC (password part)" "$decoded" || true
  PASSWORDS[elastic]="$elastic"
  PASSWORDS[seshat_gateway]="$gateway"
  PASSWORDS[seshat_dev_broker]="$broker"
  PASSWORDS[filebeat_caddy]="$filebeat"
  PASSWORDS[filebeat_hermes]="$filebeat_hermes"
  PASSWORDS[grafana_es]="$grafana"
  PASSWORDS[seshat_backup]="$backup"
  PASSWORDS[seshat_tools_ro]="$decoded"
}

# es_call <user> <method> <path>: one request as <user>. The body, if any, comes from stdin.
# The credential goes to curl through a config file descriptor, so it is in no argument list.
# Prints the HTTP status. The response body goes to $RESPONSE_FILE.
es_call() {
  local user="$1" method="$2" path="$3" status
  status="$(curl -sS --max-time 30 -o "$RESPONSE_FILE" -w '%{http_code}' \
    -K <(printf 'user = "%s:%s"\n' "$user" "${PASSWORDS[$user]}") \
    -X "$method" "$ES_URL$path" \
    -H 'Content-Type: application/json' \
    --data-binary @- 2> /dev/null || printf '000')"
  printf '%s' "$status"
}

error_summary() {
  # The error type and reason only. An Elasticsearch error never echoes a password.
  jq -r '(.error.type // "none") + ": " + ((.error.reason // "") | tostring)' "$RESPONSE_FILE" 2> /dev/null \
    || echo "unreadable response"
}

load_passwords
if [[ ! -r "$ROLES_FILE" ]]; then
  fail "roles file is not readable: $ROLES_FILE"
fi
if [[ "$failures" -gt 0 ]]; then
  echo "x refused: fix the names above (names only; values are never printed)" >&2
  exit 1
fi

WORK_DIR="$(mktemp -d)"
RESPONSE_FILE="$WORK_DIR/response.json"
trap 'rm -rf "$WORK_DIR"' EXIT

echo "=== Elasticsearch security bootstrap at $ES_URL ==="

# 1. The elastic user must work. A 401 is a wrong password or a security-off cluster.
status="$(es_call elastic GET /_security/_authenticate < /dev/null)"
if [[ "$status" != "200" ]]; then
  echo "x elastic is refused (HTTP $status): $(error_summary)" >&2
  echo "  Is ES_SECURITY_ENABLED=true and the cluster restarted? Is it the stored elastic password?" >&2
  exit 1
fi
echo "  ok elastic"

# 2. Roles.
for role in $(jq -r '.roles | keys[]' "$ROLES_FILE"); do
  status="$(jq -c --arg r "$role" '.roles[$r]' "$ROLES_FILE" | es_call elastic PUT "/_security/role/$role")"
  if [[ "$status" =~ ^2[0-9][0-9]$ ]]; then
    echo "  ok role $role"
  else
    fail "role $role: HTTP $status $(error_summary)"
  fi
done

# 3. Users. The password goes to jq through its environment, never its arguments.
for user in "${USERS[@]}"; do
  status="$(PW="${PASSWORDS[$user]}" jq -nc --arg role "$user" \
    '{password: $ENV.PW, roles: [$role], enabled: true}' | es_call elastic POST "/_security/user/$user")"
  if [[ "$status" =~ ^2[0-9][0-9]$ ]]; then
    echo "  ok user $user"
  else
    fail "user $user: HTTP $status $(error_summary)"
  fi
done

# 4. Each user must authenticate with its own password, once.
for user in "${USERS[@]}"; do
  status="$(es_call "$user" GET /_security/_authenticate < /dev/null)"
  if [[ "$status" != "200" ]]; then
    fail "authenticate $user: HTTP $status $(error_summary)"
    continue
  fi
  reported="$(jq -r '.username' "$RESPONSE_FILE")"
  roles="$(jq -r '.roles | join(",")' "$RESPONSE_FILE")"
  if [[ "$reported" == "$user" && "$roles" == "$user" ]]; then
    echo "  ok authenticate $user"
  else
    fail "authenticate $user: the cluster reports a different user or roles"
  fi
done

if [[ "$failures" -gt 0 ]]; then
  echo "x $failures step(s) failed" >&2
  exit 1
fi
echo "=== done ==="
