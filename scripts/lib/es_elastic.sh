# Shared by the host scripts that talk to Elasticsearch as `elastic` (FRE-361). Source it, do not run it.
#
#   source "$SCRIPT_DIR/lib/es_elastic.sh"
#   es_load_elastic_password        # sets _ES_PASSWORD (may be empty); exits on an unsafe value
#   es_curl -fsS "$ES_URL/..."      # curl, with the credential when there is one
#
# The password is ELASTIC_PASSWORD in the environment, or that name in ES_SETUP_ENV_FILE (default
# /opt/seshat/.env.elasticsearch). The file is read, never sourced. The password goes to curl through
# a config file descriptor, so it is in no argument list and no message holds it. With security off,
# Elasticsearch ignores the user.
#
# A password may hold only [A-Za-z0-9._~+=-]. Compose interpolates `$` in .env, Grafana expands `$` in
# provisioning, and a quote or a backslash breaks a curl config line. The bootstrap script uses the
# same rule (es_password_chars_ok) and the same reader (env_value).

# env_value <file> <NAME>: print the value of NAME=value in a file. Never sources the file.
# A surrounding pair of quotes is removed. Prints nothing when the name is absent or empty.
env_value() {
  local file="$1" name="$2" line value
  [[ -r "$file" ]] || return 0
  line="$(grep -E "^${name}=" "$file" | tail -n 1 || true)"
  value="${line#"${name}="}"
  if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then
    value="${value:1:${#value}-2}"
  fi
  printf '%s' "$value"
}

# es_password_chars_ok <value>: true when the value holds only [A-Za-z0-9._~+=-].
es_password_chars_ok() {
  [[ "$1" =~ ^[A-Za-z0-9._~+=-]+$ ]]
}

# es_load_elastic_password: set _ES_PASSWORD. A file that exists but cannot be read gives a message
# (no value) and the script goes on without a credential. That is right with security off. With
# security on, Elasticsearch answers 401 and the message says why.
es_load_elastic_password() {
  local file="${ES_SETUP_ENV_FILE:-/opt/seshat/.env.elasticsearch}"
  _ES_PASSWORD="${ELASTIC_PASSWORD:-}"
  if [[ -z "$_ES_PASSWORD" ]]; then
    if [[ -e "$file" && ! -r "$file" ]]; then
      echo "! $file exists but this account cannot read it: no Elasticsearch credential is sent." \
        "Read access is needed once security is on (docs/guides/ES_SECURITY.md)." >&2
    else
      _ES_PASSWORD="$(env_value "$file" ELASTIC_PASSWORD)"
    fi
  fi
  if [[ -n "$_ES_PASSWORD" ]] && ! es_password_chars_ok "$_ES_PASSWORD"; then
    echo "x ELASTIC_PASSWORD holds a character outside [A-Za-z0-9._~+=-]; refused (value not printed)" >&2
    exit 1
  fi
}

es_curl() {
  if [[ -n "${_ES_PASSWORD:-}" ]]; then
    curl -K <(printf 'user = "elastic:%s"\n' "$_ES_PASSWORD") "$@"
  else
    curl "$@"
  fi
}
