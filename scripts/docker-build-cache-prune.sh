#!/usr/bin/env bash
# FRE-1880: remove Docker build cache older than 7 days, and log the free disk space around it.
#
# The weekly unit seshat-docker-prune.service runs this script (infrastructure/systemd/).
# It runs one prune, and only this one: the build cache (`builder prune -a` is the build cache
# only; the -a adds the internal and frontend records of BuildKit, not images). It never touches images, containers,
# volumes or networks. Unused tagged images (the sandbox images, the rollback images, the eval
# images) look unused to Docker, so a wider prune would break run_python and the rollback path.
# Guide: docs/guides/DOCKER_DISK_HYGIENE.md.
#
# Environment (for tests): DOCKER_ROOT is the directory whose filesystem is measured.
set -euo pipefail

DOCKER_ROOT="${DOCKER_ROOT:-/var/lib/docker}"

log() {
    printf '%s docker-build-cache-prune: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# Prints "<free bytes> <used percent>" of the filesystem that holds the Docker root.
disk_state() {
    df -B1 --output=avail,pcent "$DOCKER_ROOT" | awk 'NR == 2 { print $1, $2 }'
}

gib() {
    awk -v b="$1" 'BEGIN { printf "%.1f", b / 1073741824 }'
}

read -r free_before pct_before < <(disk_state)
log "free before: $(gib "$free_before") GiB (${free_before} bytes), ${pct_before} used"

status=0
docker builder prune -a -f --filter until=168h || status=$?

read -r free_after pct_after < <(disk_state)
log "free after: $(gib "$free_after") GiB (${free_after} bytes), ${pct_after} used"
log "reclaimed $(gib $((free_after - free_before))) GiB"

if [ "$status" -ne 0 ]; then
    log "prune failed with exit code ${status}"
fi
exit "$status"
