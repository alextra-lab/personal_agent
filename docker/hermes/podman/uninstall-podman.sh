#!/bin/bash
# Roll back install-podman.sh (FRE-1841). Run as root.
#
#   sudo docker/hermes/podman/uninstall-podman.sh [--dry-run] [--purge]
#
# It restores the old values that install-podman.sh recorded in /etc/hermes-podman/rollback.env, stops and
# removes the units, deletes the nft table of the sandbox user, unmounts the store and removes its fstab line.
# --purge also deletes the store file (every image and volume of the sandbox runtime).
# Not done, on purpose: the packages and the user stay (remove them with apt and userdel when no other use
# remains). Docker's tables, configuration, sshd and every container are not touched.
# Before the uninstall, change docker-compose.yml back (README, "Rollback") and recreate `hermes`.
set -euo pipefail

DRY=0
PURGE=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --purge) PURGE=1 ;;
    *) echo "unknown argument: $a" >&2; exit 2 ;;
  esac
done

ETC=/etc/hermes-podman
STATE=$ETC/rollback.env
UNITS=/etc/systemd/system
DATA=/var/lib/hermes-sandbox/data
STORE_IMG=/var/lib/hermes-sandbox-store.img
SB_USER=hermes-sandbox

run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }
if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "run as root (or use --dry-run)" >&2; exit 1; fi
if [ ! -r "$STATE" ]; then echo "no $STATE: nothing was recorded, so no old value can be restored" >&2; fi

# 1. Stop. The API goes first (it stops every sandbox), the check timers before them.
for u in hermes-podman-check.timer hermes-podman-canary.timer hermes-podman.socket hermes-podman.service \
         hermes-podman-netblock.service; do
  run systemctl disable --now "$u" || true
done
run nft delete table inet hermes_sandbox_block || true
for u in hermes-podman.socket hermes-podman.service hermes-podman-netblock.service hermes-podman-check.service \
         hermes-podman-check.timer hermes-podman-canary.service hermes-podman-canary.timer; do
  run rm -f "$UNITS/$u"
done
run rm -f /usr/local/libexec/hermes-podman-start /usr/local/libexec/hermes-podman-check
run systemctl daemon-reload

# 2. The store.
if [ "$DRY" = 1 ] || mountpoint -q "$DATA" 2>/dev/null; then run umount "$DATA"; fi
if grep -q "^FSTAB_LINE_ADDED=yes" "$STATE" 2>/dev/null; then
  run sed -i "\|^$STORE_IMG |d" /etc/fstab
fi
if [ "$PURGE" = 1 ]; then run rm -f "$STORE_IMG"; else echo "kept $STORE_IMG (use --purge to delete it)"; fi

# 3. Old values. The state file holds one KEY=value line each. GATE_* and SEARXNG hold "mode uid:gid path".
if [ -r "$STATE" ]; then
  while IFS='=' read -r key val; do
    case "$key" in
      GATE_*|SEARXNG)
        read -r mode owner path <<<"$val"
        run chmod "$mode" "$path"; run chown "$owner" "$path" ;;
      SB_HOME_OWNER)
        read -r mode owner <<<"$val"
        run chmod "$mode" /var/lib/hermes-sandbox; run chown "$owner" /var/lib/hermes-sandbox ;;
      NEW_cron_deny) run rm -f /etc/cron.deny ;;
      NEW_at_deny)   run rm -f /etc/at.deny ;;
      NETAVARK_*)    run systemctl enable "$val" || true ;;
    esac
  done < "$STATE"
fi
# Remove the sandbox user from the deny lists (when the files stay).
for f in /etc/cron.deny /etc/at.deny; do
  [ -e "$f" ] && run sed -i "/^$SB_USER\$/d" "$f"
done
run rm -rf "$ETC"
echo "rolled back. The packages and the user $SB_USER remain."
