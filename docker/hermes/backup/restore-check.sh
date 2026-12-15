#!/bin/bash
# Prove that a local Hindsight dump restores (FRE-1857, AC3a): restore it into a THROWAWAY container of the pinned
# pgvector image (no network, removed at the end), then compare the row count of EVERY table with the live database.
#
#   restore-check.sh DUMP_FILE [LIVE_CONTAINER]        LIVE_CONTAINER default: hermes-hindsight-db-1
#
# It reads the live database with one SELECT per table (counts only) and writes nothing to it. Run it when no turn runs:
# a retain between the dump and the check changes the live counts, and the check then reports a difference. It prints
# no row, only table names and counts. The image is the one of `hindsight-db` in docker-compose.yml (one source).
set -euo pipefail

DUMP=${1:?usage: restore-check.sh DUMP_FILE [LIVE_CONTAINER]}
LIVE=${2:-hermes-hindsight-db-1}
HERE=$(cd "$(dirname "$0")" && pwd)
IMAGE=${RESTORE_CHECK_IMAGE:-$(sed -n 's/^ *image: *\(pgvector\/pgvector:[^ ]*\).*/\1/p' "$HERE/../docker-compose.yml" | head -n 1)}
[ -n "$IMAGE" ] || { echo "cannot read the pgvector image from docker-compose.yml" >&2; exit 1; }
[ -s "$DUMP" ] || { echo "no such dump: $DUMP" >&2; exit 1; }

NAME=hindsight-restore-check-$$
cleanup() { docker stop "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# One query for all tables: a count for each base table of every schema except the system ones.
COUNTS="select table_schema || '.' || table_name, (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text from information_schema.tables where table_type = 'BASE TABLE' and table_schema not in ('pg_catalog', 'information_schema') order by 1"

echo "== throwaway container from $IMAGE (no network)"
docker run -d --rm --network none --name "$NAME" -e POSTGRES_USER=hindsight -e POSTGRES_DB=hindsight \
  -e POSTGRES_HOST_AUTH_METHOD=trust "$IMAGE" >/dev/null
for _ in $(seq 1 90); do
  # The entrypoint runs a temporary server on the socket only for the init, then starts the real one on TCP.
  if docker exec "$NAME" psql -h 127.0.0.1 -U hindsight -d hindsight -Atc 'select 1' >/dev/null 2>&1; then break; fi
  sleep 1
done
docker exec "$NAME" psql -h 127.0.0.1 -U hindsight -d hindsight -Atc 'select 1' >/dev/null || { echo "the throwaway database did not start" >&2; exit 1; }

echo "== restore $DUMP"
docker exec -i "$NAME" pg_restore -U hindsight -d hindsight --exit-on-error <"$DUMP"

restored=$(docker exec "$NAME" psql -U hindsight -d hindsight -Atc "$COUNTS")
live=$(docker exec "$LIVE" psql -U hindsight -d hindsight -Atc "$COUNTS")
tables=$(wc -l <<<"$live")
[ "$tables" -gt 0 ] || { echo "the live database has no table" >&2; exit 1; }
echo "== row counts per table (restored | live)"
diff_out=$(diff <(echo "$restored") <(echo "$live") || true)
paste -d' ' <(echo "$restored") <(echo "$live" | cut -d'|' -f2) | sed 's/|/ /' | column -t
if [ -n "$diff_out" ]; then
  echo "MISMATCH: the restored counts differ from the live counts:" >&2
  echo "$diff_out" >&2
  exit 1
fi
echo "OK: $tables tables, every row count matches"
