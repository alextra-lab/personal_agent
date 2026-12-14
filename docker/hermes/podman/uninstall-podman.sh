#!/bin/bash
# Roll back install-podman.sh (FRE-1841). Run as root.
#
#   sudo docker/hermes/podman/uninstall-podman.sh [--dry-run] [--purge]
#
# It restores the old values that install-podman.sh recorded in /etc/hermes-podman/rollback.env, stops and
# removes the units, deletes the nft table of the sandbox user, unmounts the store and the sandbox output folder
# (/opt/data/output, FRE-1848) and removes their fstab lines.
# --purge also deletes the store file (every image and volume of the sandbox runtime) and the output file system
# (every file that a sandbox left in /output).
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

# HERMES_PODMAN_ROOT is a prefix for every system path below. A test sets it to a temporary tree (and puts fake
# systemctl, nft, mountpoint and umount on PATH). On a host it stays empty.
ROOT=${HERMES_PODMAN_ROOT:-}
ETC=$ROOT/etc/hermes-podman
STATE=$ETC/rollback.env
UNITS=$ROOT/etc/systemd/system
LIBEXEC=$ROOT/usr/local/libexec
SB_HOME=$ROOT/var/lib/hermes-sandbox
DATA=$SB_HOME/data
STORE_IMG=$ROOT/var/lib/hermes-sandbox-store.img
OUTPUT_DIR=$ROOT/opt/data/output
OUTPUT_IMG=$ROOT/var/lib/hermes-output.img
FSTAB=$ROOT/etc/fstab
SB_USER=hermes-sandbox

run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }
if [ "$DRY" = 0 ] && [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then echo "run as root (or use --dry-run)" >&2; exit 1; fi
if [ ! -r "$STATE" ]; then echo "no $STATE: nothing was recorded, so no old value can be restored" >&2; fi

# 1. Stop. The API goes first (it stops every sandbox), the check timers before them.
for u in hermes-podman-check.timer hermes-podman-canary.timer hermes-output-prune.timer hermes-podman.socket hermes-podman.service \
         hermes-podman-netblock.service; do
  run systemctl disable --now "$u" || true
done
run nft delete table inet hermes_sandbox_block || true
for u in hermes-podman.socket hermes-podman.service hermes-podman-netblock.service hermes-podman-check.service \
         hermes-podman-check.timer hermes-podman-canary.service hermes-podman-canary.timer hermes-output-prune.service hermes-output-prune.timer; do
  run rm -f "$UNITS/$u"
done
run rm -f "$LIBEXEC/hermes-podman-start" "$LIBEXEC/hermes-podman-check"
run systemctl daemon-reload

# 2. The store.
# A failed unmount (the store is busy) must not stop the restore of the old values below: remember it, go on,
# and exit 1 at the end.
umount_failed=0
if [ "$DRY" = 1 ] || mountpoint -q "$DATA" 2>/dev/null; then
  run umount "$DATA" || { echo "could not unmount $DATA (busy): unmount it by hand" >&2; umount_failed=1; }
fi
if grep -q "^FSTAB_LINE_ADDED=yes" "$STATE" 2>/dev/null; then
  run sed -i "\|^$STORE_IMG |d" "$FSTAB"
fi
if [ "$PURGE" = 1 ]; then run rm -f "$STORE_IMG"; else echo "kept $STORE_IMG (use --purge to delete it)"; fi

# The sandbox output folder (FRE-1848). The same rule: a busy unmount does not stop the restore.
if [ "$DRY" = 1 ] || mountpoint -q "$OUTPUT_DIR" 2>/dev/null; then
  run umount "$OUTPUT_DIR" || { echo "could not unmount $OUTPUT_DIR (busy): stop hermes and hermes-signal, unmount it by hand" >&2; umount_failed=1; output_umount_failed=1; }
fi
if grep -q "^OUTPUT_FSTAB_LINE_ADDED=yes" "$STATE" 2>/dev/null; then
  run sed -i "\|^$OUTPUT_IMG |d" "$FSTAB"
fi
# The mount point directory goes only when the install created it and nothing is in it (rmdir refuses otherwise).
if grep -q "^OUTPUT_DIR_CREATED=yes" "$STATE" 2>/dev/null && ! mountpoint -q "$OUTPUT_DIR" 2>/dev/null; then
  run rmdir "$OUTPUT_DIR" 2>/dev/null || true
fi
if [ "$PURGE" = 1 ] && [ "${output_umount_failed:-0}" = 1 ]; then
  # The unmount failed: the file system is in use, so keep its image (rm would leave a mounted file system without a name).
  echo "kept $OUTPUT_IMG: $OUTPUT_DIR is still mounted. Unmount it by hand, then delete the file" >&2
elif [ "$PURGE" = 1 ]; then run rm -f "$OUTPUT_IMG"; else echo "kept $OUTPUT_IMG (use --purge to delete it)"; fi

# 3. Old values. The state file holds one KEY=value line each. GATE_* and SEARXNG hold "mode uid:gid path".
if [ -r "$STATE" ]; then
  while IFS='=' read -r key val; do
    case "$key" in
      GATE_*|SEARXNG)
        read -r mode owner path <<<"$val"
        run chmod "$mode" "$path"; run chown "$owner" "$path" ;;
      SB_HOME_OWNER)
        read -r mode owner <<<"$val"
        run chmod "$mode" "$SB_HOME"; run chown "$owner" "$SB_HOME" ;;
      NEW_cron_deny) run rm -f "$ROOT/etc/cron.deny" ;;
      NEW_at_deny)   run rm -f "$ROOT/etc/at.deny" ;;
      NETAVARK_*)    run systemctl enable "$val" || true ;;
    esac
  done < "$STATE"
fi
# Remove the sandbox user from the deny lists (when the files stay).
for f in "$ROOT/etc/cron.deny" "$ROOT/etc/at.deny"; do
  [ -e "$f" ] && run sed -i "/^$SB_USER\$/d" "$f"
done
# The files that install-podman.sh wrote. unreadable-paths stays: the admin curated it, and a later install
# reads it again.
for f in rollback.env check.env containers.conf storage.conf net-block.nft net-block.expected fingerprint; do
  run rm -f "$ETC/$f"
done
run rmdir "$ETC" 2>/dev/null || echo "kept $ETC/unreadable-paths (delete it by hand when it is not needed)"
echo "rolled back. The packages and the user $SB_USER remain."
if [ "$umount_failed" = 1 ]; then exit 1; fi
