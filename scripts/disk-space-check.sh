#!/usr/bin/env bash
# FRE-1987: warn the owner before the server disk is full.
#
# The hourly unit seshat-disk-check.service runs this script (infrastructure/systemd/).
# Below the limit it runs one `df` and nothing else. Above the limit it sends ONE push to the
# owner's phone, at most one per UTC day. The push says how full the disk is and names the parts
# that are safe to remove, largest first: Docker build cache, unused images, merged worktrees.
# It removes nothing. A failed send leaves no marker, so the next hourly run tries again.
#
# Channel: the push goes to the ntfy URL that the backup job already keeps (FRE-1881) in a
# root-only file, /etc/seshat-backup/ntfy.env. The unit loads that file. The URL holds the secret
# topic, so it goes to curl on standard input and never into argv or a log line.
#
# Environment (the unit sets the URL; a test sets the rest):
#   SESHAT_BACKUP_NTFY_URL   the ntfy URL
#   DISK_CHECK_PATH          filesystem to measure (default /)
#   DISK_CHECK_LIMIT_PCT     push above this percent used (default 85)
#   DISK_CHECK_STATE_DIR     holds the marker of the last push (default $STATE_DIRECTORY)
#   DISK_CHECK_REPO          the repository whose worktrees count (default /opt/seshat)
#   DISK_CHECK_MAIN_REF      "merged" means merged into this ref (default origin/main)
#   DISK_CHECK_TODAY         the UTC day, YYYY-MM-DD (default now)
set -euo pipefail

DISK_PATH="${DISK_CHECK_PATH:-/}"
LIMIT="${DISK_CHECK_LIMIT_PCT:-85}"
STATE_DIR="${DISK_CHECK_STATE_DIR:-${STATE_DIRECTORY:-/var/lib/seshat-disk-check}}"
REPO="${DISK_CHECK_REPO:-/opt/seshat}"
MAIN_REF="${DISK_CHECK_MAIN_REF:-origin/main}"
TODAY="${DISK_CHECK_TODAY:-$(date -u +%F)}"
NTFY_URL="${SESHAT_BACKUP_NTFY_URL:-}"
MARKER="$STATE_DIR/last-alert-date"

log() { printf 'disk-space-check: %s\n' "$*"; }

read -r pct avail < <(df -B1 --output=pcent,avail "$DISK_PATH" | awk 'NR == 2 { gsub("%", "", $1); print $1, $2 }')
if [ "$pct" -le "$LIMIT" ]; then
    log "${pct}% used, at or below the limit of ${LIMIT}%"
    exit 0
fi
if [ "$(cat "$MARKER" 2> /dev/null || true)" = "$TODAY" ]; then
    log "${pct}% used, above the limit; the push for ${TODAY} is already sent"
    exit 0
fi

human() { awk -v b="$1" 'BEGIN { if (b >= 1073741824) printf "%.1f GiB", b / 1073741824; else printf "%d MiB", b / 1048576 }'; }

# Docker prints sizes such as "9.2GB (60%)" (decimal units). Prints bytes, or -1 when Docker gives no value.
docker_bytes() { # docker_bytes TYPE
    local line
    line=$(timeout 60 docker system df --format '{{.Type}}|{{.Reclaimable}}' 2> /dev/null | awk -F'|' -v t="$1" '$1 == t { print $2 }') || line=""
    awk -v s="$line" 'BEGIN {
        if (s == "") { print -1; exit }
        u = s; sub(/^[0-9.]+/, "", u); sub(/[ (].*/, "", u)
        m["B"] = 1; m["kB"] = 1e3; m["KB"] = 1e3; m["MB"] = 1e6; m["GB"] = 1e9; m["TB"] = 1e12
        printf "%d", (s + 0) * ((u in m) ? m[u] : 1)
    }'
}

# Bytes of the worktrees under the repository whose branch is merged into MAIN_REF.
merged_worktree_bytes() {
    local path branch dirs=()
    while IFS=$'\t' read -r path branch; do
        case "$path" in "$REPO"/.claude/worktrees/*) ;; *) continue ;; esac
        [ -d "$path" ] && [ -n "$branch" ] || continue
        git -C "$REPO" merge-base --is-ancestor "$branch" "$MAIN_REF" 2> /dev/null && dirs+=("$path")
    done < <(git -C "$REPO" worktree list --porcelain 2> /dev/null |
        awk 'BEGIN { RS = ""; FS = "\n" } { p = b = ""
            for (i = 1; i <= NF; i++) { if ($i ~ /^worktree /) p = substr($i, 10); if ($i ~ /^branch refs\/heads\//) b = substr($i, 19) }
            print p "\t" b }')
    [ "${#dirs[@]}" -gt 0 ] || { echo 0; return; }
    echo $(($(timeout 120 du -skc -- "${dirs[@]}" 2> /dev/null | tail -n 1 | cut -f1) * 1024))
}

text=""
while IFS=$'\t' read -r bytes label; do
    size="size unknown"
    [ "$bytes" -lt 0 ] || size=$(human "$bytes")
    text+="${text:+, }${label} ${size}"
done < <(
    {
        printf '%s\t%s\n' "$(docker_bytes 'Build Cache')" "Docker build cache"
        printf '%s\t%s\n' "$(docker_bytes 'Images')" "unused images"
        printf '%s\t%s\n' "$(merged_worktree_bytes)" "merged worktrees"
    } | sort -rn
)

message="The server disk is ${pct} percent full, with $(human "$avail") free. Elasticsearch places no new index above 90 percent. These parts are safe to remove, largest first: ${text}. Nothing was removed. Keep the sandbox images and the two newest rollback images. See docs/guides/DOCKER_DISK_HYGIENE.md."

if [ -z "$NTFY_URL" ]; then
    log "no ntfy URL is set, so the push was not sent"
    exit 1
fi
if ! printf 'url = "%s"\nrequest = "POST"\nheader = "Title: Server disk %s percent full"\nheader = "Tags: warning"\nheader = "Priority: high"\ndata = "%s"\n' \
    "$NTFY_URL" "$pct" "$message" | curl -4 -sS --fail --max-time 20 -K - -o /dev/null; then
    log "the push failed; the next hourly run tries again"
    exit 1
fi
mkdir -p "$STATE_DIR"
printf '%s\n' "$TODAY" > "$MARKER"
log "${pct}% used: push sent for ${TODAY}"
