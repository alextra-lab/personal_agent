#!/usr/bin/env bash
# Write /opt/seshat/.env.hermes for the Hermes compose project (FRE-1839).
#
#   docker/hermes/write-env.sh
#
# Reads, and never prints, these values:
#   pass show hermes/signal-number   the bot number (E.164), first line
#   pass show hermes/owner-number    the owner's primary number (E.164), first line
#   pass show hermes/owner-uuid      OPTIONAL: the owner's Signal account id (UUID). Signal can hide the
#                                    number, so an envelope may carry only the UUID (README, step 6)
#   AGENT_EXA_API_KEY, AGENT_BRAVE_API_KEY, AGENT_LINEAR_API_KEY   by name from Seshat's .env
# Writes, mode 600, atomically:
#   SIGNAL_ACCOUNT, SIGNAL_ALLOWED_USERS (the number, then ",<uuid>" when the entry exists),
#   EXA_API_KEY, BRAVE_SEARCH_API_KEY, HERMES_PROVIDER_LINEAR_API_KEY
# The Linear variable has that name on purpose: Hermes strips names of that form from every sandbox
# (see docker/hermes/config.yaml, mcp_servers.linear).
# The output file is gitignored (the `.env.*` rule). Seshat's .env is parsed as text and never sourced.
#
# Test hooks (tests/scripts/test_hermes_signal.py runs the script with fake inputs only):
#   PASS_BIN          the `pass` program (default: pass)
#   SESHAT_ENV_FILE   the source env file (default: /opt/seshat/.env)
#   HERMES_ENV_FILE   the output file (default: /opt/seshat/.env.hermes)
set -euo pipefail
umask 077

PASS_BIN="${PASS_BIN:-pass}"
SRC="${SESHAT_ENV_FILE:-/opt/seshat/.env}"
OUT="${HERMES_ENV_FILE:-/opt/seshat/.env.hermes}"

die() {
    printf 'write-env: %s\n' "$*" >&2
    exit 1
}

# Print the value of NAME from the env file, read the way python-dotenv reads it: the LAST `NAME=value`
# line wins, an optional `export ` prefix is allowed, a quoted value ends at its closing quote (anything
# after it is ignored), and an unquoted value ends at the first ` #` (a comment) with trailing blanks
# removed. Never evaluates the file.
env_value() {
    local name="$1" line value
    line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}=" "$SRC" | tail -n 1 || true)"
    [ -n "$line" ] || return 0
    value="${line#*=}"
    value="${value%$'\r'}"
    value="${value#"${value%%[![:space:]]*}"}"
    case "$value" in
        \"*) value="${value#\"}"; value="${value%%\"*}" ;;
        \'*) value="${value#\'}"; value="${value%%\'*}" ;;
        *)
            value="$(printf '%s' "$value" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//')"
            ;;
    esac
    printf '%s' "$value"
}

pass_value() {
    local entry="$1" value
    value="$("$PASS_BIN" show "$entry" 2>/dev/null | head -n 1)" || value=""
    printf '%s' "${value%$'\r'}"
}

# A value goes into a compose env_file between single quotes, which compose reads literally. A single
# quote or a newline inside the value would break that, so refuse it. The message names the variable only.
check_plain() {
    local name="$1" value="$2"
    [ -n "$value" ] || die "$name is empty or missing"
    case "$value" in
        *\'*) die "$name contains a single quote" ;;
        *$'\n'*) die "$name contains a newline" ;;
    esac
}

[ -r "$SRC" ] || die "cannot read the Seshat env file"

signal_number="$(pass_value hermes/signal-number)"
owner_number="$(pass_value hermes/owner-number)"
exa_key="$(env_value AGENT_EXA_API_KEY)"
brave_key="$(env_value AGENT_BRAVE_API_KEY)"
linear_key="$(env_value AGENT_LINEAR_API_KEY)"
owner_uuid="$(pass_value hermes/owner-uuid)"

check_plain "pass hermes/signal-number" "$signal_number"
check_plain "pass hermes/owner-number" "$owner_number"
check_plain "AGENT_EXA_API_KEY" "$exa_key"
check_plain "AGENT_BRAVE_API_KEY" "$brave_key"
check_plain "AGENT_LINEAR_API_KEY" "$linear_key"

e164='^\+[1-9][0-9]{6,14}$'
[[ "$signal_number" =~ $e164 ]] || die "pass hermes/signal-number is not an E.164 number"
[[ "$owner_number" =~ $e164 ]] || die "pass hermes/owner-number is not an E.164 number"
[ "$signal_number" != "$owner_number" ] || die "the bot number and the owner number are the same"

allowed="$owner_number"
if [ -n "$owner_uuid" ]; then
    uuid_re='^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    [[ "$owner_uuid" =~ $uuid_re ]] || die "pass hermes/owner-uuid is not a UUID"
    allowed="$owner_number,$owner_uuid"
fi

out_dir="$(dirname "$OUT")"
tmp="$(mktemp "$out_dir/.env.hermes.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
chmod 600 "$tmp"
{
    printf "SIGNAL_ACCOUNT='%s'\n" "$signal_number"
    printf "SIGNAL_ALLOWED_USERS='%s'\n" "$allowed"
    printf "EXA_API_KEY='%s'\n" "$exa_key"
    printf "BRAVE_SEARCH_API_KEY='%s'\n" "$brave_key"
    printf "HERMES_PROVIDER_LINEAR_API_KEY='%s'\n" "$linear_key"
} >"$tmp"
mv -f "$tmp" "$OUT"
trap - EXIT
printf 'write-env: wrote %s (mode %s, 5 variables)\n' "$OUT" "$(stat -c '%a' "$OUT")"
