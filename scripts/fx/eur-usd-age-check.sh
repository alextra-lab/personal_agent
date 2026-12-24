#!/usr/bin/env bash
# FRE-1927: warn the owner when the EUR to USD rate is old.
#
# The daily unit seshat-fx-age-check.service runs this script (infrastructure/systemd/). The rate is the
# monthly average of one month, in config/fx/eur_usd.yaml. When that month ended more than 45 days ago, the
# script sends ONE push to the owner's phone, at most one per week. The push names the month and the command
# that fetches the new value. It changes nothing. A failed send leaves no marker, so the next daily run tries
# again.
#
# Channel: the same as scripts/disk-space-check.sh: the ntfy URL that the backup job keeps (FRE-1881) in a
# root-only file, loaded by the unit. The URL holds the secret topic, so it goes to curl on standard input
# and never into argv or a log line.
#
# Environment (the unit sets the URL; a test sets the rest):
#   SESHAT_BACKUP_NTFY_URL   the ntfy URL
#   FX_CHECK_FILE            the rate file (default config/fx/eur_usd.yaml next to this script's repository)
#   FX_CHECK_MAX_AGE_DAYS    push when older than this many days after the month's end (default 45)
#   FX_CHECK_STATE_DIR       holds the marker of the last push (default $STATE_DIRECTORY)
#   FX_CHECK_TODAY           the UTC day, YYYY-MM-DD (default now)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FILE="${FX_CHECK_FILE:-$REPO/config/fx/eur_usd.yaml}"
MAX_AGE="${FX_CHECK_MAX_AGE_DAYS:-45}"
STATE_DIR="${FX_CHECK_STATE_DIR:-${STATE_DIRECTORY:-/var/lib/seshat-fx-age-check}}"
TODAY="${FX_CHECK_TODAY:-$(date -u +%F)}"
NTFY_URL="${SESHAT_BACKUP_NTFY_URL:-}"
MARKER="$STATE_DIR/last-alert-date"
WEEK=7

log() { printf 'eur-usd-age-check: %s\n' "$*"; }

month=$(sed -n 's/^month: *"\([0-9]\{4\}-[0-9]\{2\}\)" *$/\1/p' "$FILE" 2> /dev/null | head -n 1)
if [ -z "$month" ]; then
    log "no month in $FILE, so the age is unknown"
    exit 1
fi
month_end=$(date -u -d "${month}-01 +1 month -1 day" +%F 2> /dev/null) || {
    log "the month '$month' is not a month"
    exit 1
}
age=$((($(date -u -d "$TODAY" +%s) - $(date -u -d "$month_end" +%s)) / 86400))
if [ "$age" -le "$MAX_AGE" ]; then
    log "the rate is for $month, $age days after its end: not older than $MAX_AGE days"
    exit 0
fi

if [ -s "$MARKER" ]; then
    last=$(cat "$MARKER")
    since=$((($(date -u -d "$TODAY" +%s) - $(date -u -d "$last" +%s)) / 86400))
    if [ "$since" -lt "$WEEK" ]; then
        log "the rate is old ($age days), but the push of $last is less than a week old"
        exit 0
    fi
fi

message="The EUR to USD rate of Seshat is for ${month}, ${age} days after the end of that month. The limit is ${MAX_AGE} days. Nothing was changed. To see the new value and the limits it moves, run: uv run python scripts/fx/update_eur_usd.py --check. To update, run it with no flag, then review and commit config/fx/eur_usd.yaml."

if [ -z "$NTFY_URL" ]; then
    log "no ntfy URL is set, so the push was not sent"
    exit 1
fi
if ! printf 'url = "%s"\nrequest = "POST"\nheader = "Title: EUR to USD rate is %s days old"\nheader = "Tags: warning"\ndata = "%s"\n' \
    "$NTFY_URL" "$age" "$message" | curl -4 -sS --fail --max-time 20 -K - -o /dev/null; then
    log "the push failed; the next daily run tries again"
    exit 1
fi
mkdir -p "$STATE_DIR"
printf '%s\n' "$TODAY" > "$MARKER"
log "the rate is $age days old: push sent for $TODAY"
