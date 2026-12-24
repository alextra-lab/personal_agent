#!/usr/bin/env bash
# FRE-1987: keep the two newest rollback images of each image name, remove the older ones.
#
#   docker-rollback-prune.sh            remove
#   docker-rollback-prune.sh --dry-run  print what it would remove, remove nothing
#
# A rollback tag is `<name>:rollback-<yyyymmdd><letter>`, for example seshat-gateway:rollback-20261224h.
# "Newest" is the order of the tag name, not the creation date of the image (a rollback tag points
# at an old build). A tag that does not have this form is never touched. An image that a container
# uses (running or stopped) stays. The script runs `docker rmi <name>:<tag>` only: no -f, no prune,
# no volume. Docker itself refuses to remove an image that a container needs.
#
# `make rebuild` and `make rebuild-pwa` call it after a good deploy, and ignore its exit code.
# Environment: ROLLBACK_KEEP is the number of tags to keep for each name (default 2).
set -euo pipefail

KEEP="${ROLLBACK_KEEP:-2}"
DRY=0
[ "${1:-}" != "--dry-run" ] || DRY=1

log() { printf 'docker-rollback-prune: %s\n' "$*"; }

images=$(docker image ls --format '{{.Repository}}:{{.Tag}}') || { log "docker image ls failed"; exit 1; }

status=0
# Sort by name, then by tag, newest tag first; skip the first KEEP of each name.
while IFS= read -r ref; do
    [ -n "$ref" ] || continue
    # A failed lookup counts as "in use": the image stays.
    if ! users=$(docker ps -a -q --filter "ancestor=$ref") || [ -n "$users" ]; then
        log "keep $ref (a container uses it, or Docker could not say)"
        status=1
        continue
    fi
    if [ "$DRY" = 1 ]; then
        log "would remove $ref"
    elif docker rmi "$ref" > /dev/null; then
        log "removed $ref"
    else
        log "could not remove $ref"
        status=1
    fi
done < <(
    printf '%s\n' "$images" |
        awk -F: '
            $NF ~ /^rollback-[0-9]{8}[a-z]*$/ { name = $0; sub(/:[^:]*$/, "", name); print name "\t" $NF; next }
            $NF ~ /rollback-/ { print "skip: " $0 " (the tag is not in the form rollback-yyyymmdd<letter>)" > "/dev/stderr" }' |
        sort -t$'\t' -k1,1 -k2,2r |
        awk -F'\t' -v keep="$KEEP" '$1 != last { n = 0; last = $1 } { n++; if (n > keep) print $1 ":" $2 }'
)
exit "$status"
