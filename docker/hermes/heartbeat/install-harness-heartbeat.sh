#!/bin/bash
# Install the harness heartbeat on the host (FRE-1857, review). Idempotent. Run as root, by master, from a checkout.
#
#   sudo docker/hermes/heartbeat/install-harness-heartbeat.sh [--dry-run] [--enable-timer]
#
# What it does: the root-owned folder /var/log/harness-heartbeat (755; `filebeat-hermes` mounts it read-only; nothing of the
# Hermes stack reaches it), the script to /usr/local/libexec, the two units to /etc/systemd/system, `systemctl daemon-reload`. Only
# with --enable-timer: `systemctl enable --now harness-heartbeat.timer`. It never touches Docker, Grafana or Hermes.
# --dry-run prints each action and changes nothing. --root DIR and --no-systemctl are for the test.
set -euo pipefail

DRY=0
ROOT=""
SYSTEMCTL=1
ENABLE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --root) ROOT=${2%/}; shift ;;
    --no-systemctl) SYSTEMCTL=0 ;;
    --enable-timer) ENABLE=1 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

HERE=$(cd "$(dirname "$0")" && pwd)
LIBEXEC=$ROOT/usr/local/libexec
UNITS=$ROOT/etc/systemd/system

run() {
  if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi
}

if [ "$DRY" = 0 ] && [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then
  echo "run as root (or use --dry-run)" >&2
  exit 1
fi

run install -d -m 755 "$LIBEXEC" "$UNITS"
# Root-owned, so nobody of the Hermes stack can write in it. The root of a test (--root) is not root-owned: install -d keeps
# the invoking user there.
run install -d -m 755 "$ROOT/var/log/harness-heartbeat"
run install -m 755 "$HERE/harness-heartbeat" "$LIBEXEC/harness-heartbeat"
for unit in harness-heartbeat.service harness-heartbeat.timer; do
  run install -m 644 "$HERE/$unit" "$UNITS/$unit"
done
if [ "$SYSTEMCTL" = 1 ]; then
  run systemctl daemon-reload
  if [ "$ENABLE" = 1 ]; then
    run systemctl enable --now harness-heartbeat.timer
  else
    echo "the timer is NOT enabled. After the shipper has been rebuilt: systemctl enable --now harness-heartbeat.timer"
  fi
fi
echo "done"
