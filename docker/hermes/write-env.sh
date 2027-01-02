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
#   AGENT_EXA_API_KEY, AGENT_BRAVE_API_KEY   by name from Seshat's .env
#   HERMES_WEB_HOST                          by name from Seshat's .env: the Webapp hostname (FRE-1842)
#   pass show hermes/webapp-username         the Webapp sign-in name
#   pass show hermes/webapp-password-hash    the scrypt hash of the Webapp password (README, "Webapp: the password")
#   pass show hermes/webapp-secret           the token-signing secret (it must stay the same, or each restart
#                                            signs the owner out)
#   pass show hermes/ANTHROPIC-API-KEY       OPTIONAL, the three vendor keys of the model providers (FRE-1845). The
#   pass show hermes/OPENAI-API-KEY          entry names keep their own spelling (hyphen or underscore). An entry
#   pass show hermes/SCALEWAY_SECRET_KEY     that is missing or empty is skipped with a warning (the name of the
#                                            entry only), and the script goes on. `pass hermes/OVH-API-KEY` is not read
#                                            here since FRE-2049 (Hermes has no OVH provider). It is still the
#                                            Hindsight embedding key (hindsight/env.example).
# Writes, mode 600, atomically:
#   SIGNAL_ACCOUNT, SIGNAL_ALLOWED_USERS (the number, then ",<uuid>" when the entry exists),
#   EXA_API_KEY, BRAVE_SEARCH_API_KEY,
#   HERMES_WEBAPP_PUBLIC_URL (https:// plus HERMES_WEB_HOST), HERMES_DASHBOARD_BASIC_AUTH_USERNAME,
#   HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH, HERMES_DASHBOARD_BASIC_AUTH_SECRET,
#   HERMES_ANTHROPIC_KEY, HERMES_OPENAI_KEY, HERMES_SCALEWAY_KEY (eleven variables in all)
# The vendor keys go out under names that Hermes does not scan. The script never writes the built-in key
# names of Anthropic and OpenAI: they would turn on speech-to-text and the credential pool of Hermes (config.yaml, `providers`).
# The Webapp values are required: without them the script stops, and a Hermes that is started from an old file
# has no Webapp. The hash has `$` characters. Compose reads a single-quoted env_file value literally.
# Hermes has no Linear access (owner, 2026-12-13): the script reads no Linear key and writes none.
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

web_host="$(env_value HERMES_WEB_HOST)"
web_user="$(pass_value hermes/webapp-username)"
web_hash="$(pass_value hermes/webapp-password-hash)"
web_secret="$(pass_value hermes/webapp-secret)"
signal_number="$(pass_value hermes/signal-number)"
owner_number="$(pass_value hermes/owner-number)"
exa_key="$(env_value AGENT_EXA_API_KEY)"
brave_key="$(env_value AGENT_BRAVE_API_KEY)"
owner_uuid="$(pass_value hermes/owner-uuid)"
anthropic_key="$(pass_value hermes/ANTHROPIC-API-KEY)"
openai_key="$(pass_value hermes/OPENAI-API-KEY)"
scaleway_key="$(pass_value hermes/SCALEWAY_SECRET_KEY)"

check_plain "pass hermes/signal-number" "$signal_number"
check_plain "pass hermes/owner-number" "$owner_number"
check_plain "AGENT_EXA_API_KEY" "$exa_key"
check_plain "AGENT_BRAVE_API_KEY" "$brave_key"
check_plain "HERMES_WEB_HOST" "$web_host"
check_plain "pass hermes/webapp-username" "$web_user"
check_plain "pass hermes/webapp-password-hash" "$web_hash"
check_plain "pass hermes/webapp-secret" "$web_secret"

e164='^\+[1-9][0-9]{6,14}$'
[[ "$signal_number" =~ $e164 ]] || die "pass hermes/signal-number is not an E.164 number"
[[ "$owner_number" =~ $e164 ]] || die "pass hermes/owner-number is not an E.164 number"
[ "$signal_number" != "$owner_number" ] || die "the bot number and the owner number are the same"

# The Webapp sign-in (FRE-1842). Shapes only: the checks never print a value.
host_re='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'
[[ "$web_host" =~ $host_re ]] || die "HERMES_WEB_HOST is not a host name"
case "$web_host" in
    example.com | *.example.com | *.example.test | *.invalid) die "HERMES_WEB_HOST is a placeholder" ;;
esac
user_re='^[A-Za-z0-9._-]{1,64}$'
[[ "$web_user" =~ $user_re ]] || die "pass hermes/webapp-username is not a plain name"
# scrypt$n$r$p$<salt>$<hash>, as plugins.dashboard_auth.basic.hash_password prints it (base64 parts).
hash_re='^scrypt\$[0-9]+\$[0-9]+\$[0-9]+\$[A-Za-z0-9+/=_-]+\$[A-Za-z0-9+/=_-]+$'
[[ "$web_hash" =~ $hash_re ]] || die "pass hermes/webapp-password-hash is not a scrypt hash"
secret_re='^[A-Za-z0-9]{32,}$'
[[ "$web_secret" =~ $secret_re ]] || die "pass hermes/webapp-secret is not 32 or more letters and digits"

allowed="$owner_number"
if [ -n "$owner_uuid" ]; then
    uuid_re='^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    [[ "$owner_uuid" =~ $uuid_re ]] || die "pass hermes/owner-uuid is not a UUID"
    allowed="$owner_number,$owner_uuid"
fi

# A vendor key is optional: a missing entry gives a warning and no line, and the provider has no key then.
# A value that is present must be plain, as above. The messages name the entry, never the value.
vendor_key_re='^[A-Za-z0-9._~+/=-]+$'
count=8
vendor_lines=""
add_vendor() {
    local entry="$1" var="$2" value="$3"
    if [ -z "$value" ]; then
        printf 'write-env: warning: pass %s is missing or empty, %s is not written\n' "$entry" "$var" >&2
        return 0
    fi
    check_plain "pass $entry" "$value"
    # An API key is one token. A space, a backslash, a quote, a $ or a `#` is a damaged paste, and compose or the
    # shell would read it in another way than the vendor does. The message names the entry and never the value.
    [[ "$value" =~ $vendor_key_re ]] || die "pass $entry is not one plain token (letters, digits and . _ ~ + / = - only)"
    vendor_lines+="${var}='${value}'"$'\n'
    count=$((count + 1))
}
add_vendor hermes/ANTHROPIC-API-KEY HERMES_ANTHROPIC_KEY "$anthropic_key"
add_vendor hermes/OPENAI-API-KEY HERMES_OPENAI_KEY "$openai_key"
add_vendor hermes/SCALEWAY_SECRET_KEY HERMES_SCALEWAY_KEY "$scaleway_key"

out_dir="$(dirname "$OUT")"
tmp="$(mktemp "$out_dir/.env.hermes.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
chmod 600 "$tmp"
{
    printf "SIGNAL_ACCOUNT='%s'\n" "$signal_number"
    printf "SIGNAL_ALLOWED_USERS='%s'\n" "$allowed"
    printf "EXA_API_KEY='%s'\n" "$exa_key"
    printf "BRAVE_SEARCH_API_KEY='%s'\n" "$brave_key"
    printf "HERMES_WEBAPP_PUBLIC_URL='https://%s'\n" "$web_host"
    printf "HERMES_DASHBOARD_BASIC_AUTH_USERNAME='%s'\n" "$web_user"
    printf "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH='%s'\n" "$web_hash"
    printf "HERMES_DASHBOARD_BASIC_AUTH_SECRET='%s'\n" "$web_secret"
    printf '%s' "$vendor_lines"
} >"$tmp"
mv -f "$tmp" "$OUT"
trap - EXIT
printf 'write-env: wrote %s (mode %s, %s variables)\n' "$OUT" "$(stat -c '%a' "$OUT")" "$count"
