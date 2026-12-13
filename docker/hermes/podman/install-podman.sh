#!/bin/bash
# Install the rootless Podman runtime for the Hermes sandboxes (FRE-1841). Idempotent. Run as root.
#
#   sudo docker/hermes/podman/install-podman.sh [--dry-run] [--repo-root DIR] [--admin-home DIR]
#                                               [--image-source DOCKER_IMAGE_ID] [--skip-image]
#                                               [--unreadable-paths FILE]
#
# --dry-run prints every action and changes nothing. It needs no root and no Podman (a test runs it).
# Before each change to a path that this script did not create, it records the old value in
# /etc/hermes-podman/rollback.env (once: a second run never overwrites an old value). uninstall-podman.sh
# reads that file. It never touches Docker's configuration, Docker's nft tables, sshd or a container.
# Design: docs/superpowers/specs/2026-12-13-hermes-podman-sandbox-design.md. Runbook: docker/hermes/README.md.
set -euo pipefail

DRY=0
SKIP_IMAGE=0
ADMIN_HOME=""
REPO=""
IMAGE_SRC=""
PATHS_FILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --skip-image) SKIP_IMAGE=1 ;;
    --repo-root) REPO=$2; shift ;;
    --admin-home) ADMIN_HOME=$2; shift ;;
    --image-source) IMAGE_SRC=$2; shift ;;
    --unreadable-paths) PATHS_FILE=$2; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

HERE=$(cd "$(dirname "$0")" && pwd)
HERMES_DIR=$(dirname "$HERE")
if [ -z "$REPO" ]; then
  # A worktree has its own checkout: the gates belong to the main repository root.
  common=$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
  if [ -n "$common" ]; then REPO=$(dirname "$common"); else REPO=$(cd "$HERE/../../.." && pwd); fi
fi
if [ -z "$ADMIN_HOME" ] && [ -n "${SUDO_USER:-}" ]; then
  ADMIN_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
fi

SB_USER=hermes-sandbox
SB_UID=48500
SUBID_START=300000
SUBID_COUNT=65536          # the nft file names the same range: a test compares them
HERMES_UID=10001           # the uid of the `hermes` container (x-hermes-uid in docker-compose.yml)
SB_HOME=/var/lib/hermes-sandbox
DATA=$SB_HOME/data
STORE_IMG=/var/lib/hermes-sandbox-store.img
STORE_SIZE=4G
ETC=/etc/hermes-podman
LIBEXEC=/usr/local/libexec
UNITS=/etc/systemd/system
STATE=$ETC/rollback.env
SOCK=/run/hermes-podman/podman.sock
SCRATCH_VOLUME=seshat_hermes_scratch
SCRATCH_OPTS="size=768m,mode=1777"   # equals driver_opts `o` in docker-compose.yml: a test compares them
SEARXNG_UID=977
SEARXNG_FILE=docker/searxng/settings.yml
PM=(podman --remote --url "unix://$SOCK")

say() { echo "== $*"; }
run() {
  if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi
}
# Write a value to the rollback file once.
record() {
  local key=$1 val=$2
  if [ "$DRY" = 1 ]; then echo "+ record $key=$val"; return; fi
  grep -q "^$key=" "$STATE" 2>/dev/null || printf '%s=%s\n' "$key" "$val" >> "$STATE"
}
have() { command -v "$1" >/dev/null 2>&1; }

if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "run as root (or use --dry-run)" >&2; exit 1; fi

# The image name and the Docker image it is tagged from come from config.yaml (one source of truth).
IMAGE=$(sed -n 's/^  docker_image: *//p' "$HERMES_DIR/config.yaml" | head -n 1 | sed 's/ *#.*//')
case "$IMAGE" in localhost/*) ;; *) echo "terminal.docker_image must be a localhost/ name: $IMAGE" >&2; exit 1 ;; esac
[ -n "$IMAGE_SRC" ] || IMAGE_SRC=$(grep -oE '[0-9a-f]{12}$' <<<"$IMAGE" || true)

say "repository root: $REPO; admin home: ${ADMIN_HOME:-<none>}; image: $IMAGE"
run install -d -m 755 "$ETC"
if [ "$DRY" = 0 ]; then touch "$STATE"; chmod 600 "$STATE"; fi

# --- 1. Directory gates and the mode of one settings file (before anything else) -----------------------
say "directory gates"
for d in "$REPO" "$ADMIN_HOME"; do
  [ -n "$d" ] && [ -d "$d" ] || continue
  key=GATE_$(tr -c 'A-Za-z0-9\n' '_' <<<"$d")
  record "$key" "$(stat -c '%a %u:%g %n' "$d")"
done
[ -d "$REPO" ] && run chmod o-rx "$REPO"
[ -n "$ADMIN_HOME" ] && [ -d "$ADMIN_HOME" ] && run chmod 700 "$ADMIN_HOME"
if [ -f "$REPO/$SEARXNG_FILE" ] && [ -n "$ADMIN_HOME" ]; then
  admin_gid=$(stat -c '%g' "$ADMIN_HOME")
  record SEARXNG "$(stat -c '%a %u:%g %n' "$REPO/$SEARXNG_FILE")"
  run chown "$SEARXNG_UID:$admin_gid" "$REPO/$SEARXNG_FILE"
  run chmod 660 "$REPO/$SEARXNG_FILE"
fi

# --- 2. Packages ---------------------------------------------------------------------------------------------
say "packages"
PKGS=(podman uidmap crun conmon)
missing=()
for p in "${PKGS[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ "${#missing[@]}" -gt 0 ]; then
  run apt-get install -y --no-install-recommends "${missing[@]}"
else
  echo "present: ${PKGS[*]}"
fi
# The package script of netavark enables three units that this design does not use.
n=0
for u in netavark-dhcp-proxy.socket netavark-dhcp-proxy.service netavark-firewalld-reload.service; do
  n=$((n + 1))
  if have systemctl && systemctl is-enabled "$u" >/dev/null 2>&1; then
    record "NETAVARK_$n" "$u"
    run systemctl disable --now "$u"
  fi
done

# --- 3. The user ---------------------------------------------------------------------------------------------
say "user $SB_USER"
if ! getent passwd "$SB_USER" >/dev/null; then
  run useradd --uid "$SB_UID" --user-group --no-create-home --home-dir "$SB_HOME" --shell /usr/sbin/nologin "$SB_USER"
fi
grep -q "^$SB_USER:$SUBID_START:$SUBID_COUNT$" /etc/subuid 2>/dev/null \
  || run usermod --add-subuids "$SUBID_START-$((SUBID_START + SUBID_COUNT - 1))" "$SB_USER"
grep -q "^$SB_USER:$SUBID_START:$SUBID_COUNT$" /etc/subgid 2>/dev/null \
  || run usermod --add-subgids "$SUBID_START-$((SUBID_START + SUBID_COUNT - 1))" "$SB_USER"
run passwd -l "$SB_USER"
# No cron job and no at job for this user: both would run outside the mount namespace and the firewall order.
for f in /etc/cron.deny /etc/at.deny; do
  if [ ! -e "$f" ]; then record "NEW_$(basename "$f" | tr -c 'A-Za-z0-9\n' '_')" yes; fi
  grep -qx "$SB_USER" "$f" 2>/dev/null || { [ "$DRY" = 1 ] && echo "+ append $SB_USER to $f" || echo "$SB_USER" >> "$f"; }
done

# --- 4. The home is root-owned, and the store is a size-limited file system -------------------------------
say "home and store"
if [ -d "$SB_HOME" ] && ! mountpoint -q "$DATA" 2>/dev/null; then
  record SB_HOME_OWNER "$(stat -c '%a %u:%g' "$SB_HOME")"
  # Only the known skeleton and cache entries. The user runs nothing as a login user, so it needs none.
  for e in .bash_logout .bashrc .profile .cache .config .local; do
    [ -e "$SB_HOME/$e" ] && run rm -rf "${SB_HOME:?}/$e"
  done
fi
run install -d -o root -g root -m 755 "$SB_HOME" "$DATA"
if [ ! -e "$STORE_IMG" ]; then
  run truncate -s "$STORE_SIZE" "$STORE_IMG"
  run mkfs.ext4 -q -m 0 -L hsstore "$STORE_IMG"
  run chmod 600 "$STORE_IMG"
fi
FSTAB_LINE="$STORE_IMG $DATA ext4 loop,nodev,nosuid,nofail 0 2"
if ! grep -qxF "$FSTAB_LINE" /etc/fstab 2>/dev/null; then
  record FSTAB_LINE_ADDED yes
  if [ "$DRY" = 1 ]; then echo "+ append to /etc/fstab: $FSTAB_LINE"; else echo "$FSTAB_LINE" >> /etc/fstab; fi
  have systemctl && run systemctl daemon-reload
fi
mountpoint -q "$DATA" 2>/dev/null || run mount "$DATA"
run chown "$SB_USER:$SB_USER" "$DATA"
run chmod 700 "$DATA"
run install -d -o "$SB_USER" -g "$SB_USER" -m 700 "$DATA/tmp"

# --- 5. Configuration, wrapper, check script and units -------------------------------------------------------
say "files"
run install -m 644 "$HERE/containers.conf" "$ETC/containers.conf"
run install -m 644 "$HERE/storage.conf" "$ETC/storage.conf"
run install -m 644 "$HERE/net-block.nft" "$ETC/net-block.nft"
run install -d -m 755 "$LIBEXEC"
run install -m 755 -o root -g root "$HERE/hermes-podman-start" "$LIBEXEC/hermes-podman-start"
run install -m 755 -o root -g root "$HERE/hermes-podman-check" "$LIBEXEC/hermes-podman-check"
changed=0
for u in hermes-podman.socket hermes-podman.service hermes-podman-netblock.service \
         hermes-podman-check.service hermes-podman-check.timer \
         hermes-podman-canary.service hermes-podman-canary.timer; do
  cmp -s "$HERE/$u" "$UNITS/$u" 2>/dev/null || changed=1
  run install -m 644 "$HERE/$u" "$UNITS/$u"
done
have systemctl && run systemctl daemon-reload

# --- 6. The firewall rule first, then the socket -------------------------------------------------------------
say "start"
run systemctl enable --now hermes-podman-netblock.service
# A second run with a changed file: the unit is already active, so load the file again (it is repeatable).
run nft -f "$ETC/net-block.nft"
if [ "$DRY" = 0 ]; then
  nft list table inet hermes_sandbox_block | sed -E 's/counter packets [0-9]+ bytes [0-9]+/counter/' > "$ETC/net-block.expected"
else
  echo "+ save the normalized rule to $ETC/net-block.expected"
fi
have systemctl && run systemctl reset-failed hermes-podman.socket hermes-podman.service 2>/dev/null || true
run systemctl enable --now hermes-podman.socket
# An API process that runs an older unit file keeps it: restart it (this stops every sandbox).
if [ "$changed" = 1 ] && [ "$DRY" = 0 ] && systemctl is-active --quiet hermes-podman.service; then
  run systemctl restart hermes-podman.service
fi
if [ "$DRY" = 0 ]; then
  for _ in $(seq 1 30); do [ -S "$SOCK" ] && break; sleep 1; done
  [ -S "$SOCK" ] || { echo "the socket $SOCK did not appear" >&2; exit 1; }
fi

# --- 7. Image, scratch volume, fingerprint -------------------------------------------------------------------
say "image and scratch volume"
if [ "$SKIP_IMAGE" = 0 ]; then
  if [ "$DRY" = 1 ]; then
    echo "+ docker tag $IMAGE_SRC $IMAGE; docker save $IMAGE | ${PM[*]} load   (when the image is missing)"
  elif ! "${PM[@]}" image exists "$IMAGE" 2>/dev/null; then
    # The tag in Docker's store gives the loaded image its qualified name. A digest pin cannot be looked up
    # after a load (the load keeps the digest in the record but gives no repository name).
    docker tag "$IMAGE_SRC" "$IMAGE"
    docker save "$IMAGE" | "${PM[@]}" load
  fi
fi
if [ "$DRY" = 1 ]; then
  echo "+ create the volume $SCRATCH_VOLUME (tmpfs, $SCRATCH_OPTS) through the socket, when it is missing or differs"
else
  cur=$("${PM[@]}" volume inspect --format '{{index .Options "o"}} {{index .Options "type"}} {{index .Options "device"}}' "$SCRATCH_VOLUME" 2>/dev/null || true)
  if [ "$cur" != "$SCRATCH_OPTS tmpfs tmpfs" ]; then
    if [ -n "$cur" ]; then "${PM[@]}" volume rm -f "$SCRATCH_VOLUME"; fi
    "${PM[@]}" volume create --driver local --opt type=tmpfs --opt device=tmpfs \
      --opt "o=$SCRATCH_OPTS" "$SCRATCH_VOLUME" >/dev/null
  fi
fi
# Hermes reuses a sandbox by label and image NAME only: a reused sandbox keeps its old limits. Remove every
# sandbox when the image or a sandbox setting changed since the last install.
settings=$(grep -E '^  (docker_image|docker_extra_args|container_cpu|container_memory|docker_network|docker_volumes):' \
  "$HERMES_DIR/config.yaml" | tr -d ' ' || true)
if [ "$DRY" = 1 ]; then
  echo "+ fingerprint of the image id, the sandbox settings and the scratch options; remove all sandboxes when it changed"
else
  imgid=$("${PM[@]}" image inspect --format '{{.Id}}' "$IMAGE" 2>/dev/null || echo none)
  fp=$(printf '%s\n%s\n%s\n' "$imgid" "$settings" "$SCRATCH_OPTS" | sha256sum | cut -d' ' -f1)
  if [ "$(cat "$ETC/fingerprint" 2>/dev/null || true)" != "$fp" ]; then
    ids=$("${PM[@]}" ps -a -q)
    # shellcheck disable=SC2086
    [ -z "$ids" ] || "${PM[@]}" rm -f $ids >/dev/null
    echo "$fp" > "$ETC/fingerprint"
    echo "fingerprint changed: every sandbox removed (Hermes creates a new one)"
  fi
fi

# --- 8. Settings of the recurring check ---------------------------------------------------------------------
say "check"
if [ "$DRY" = 1 ]; then
  echo "+ write $ETC/check.env and $ETC/unreadable-paths; enable hermes-podman-check.timer and hermes-podman-canary.timer"
else
  cat > "$ETC/check.env" <<EOF
IMAGE=$IMAGE
SB_UID=$SB_UID
SUBID_START=$SUBID_START
SUBID_COUNT=$SUBID_COUNT
SCRATCH_VOLUME=$SCRATCH_VOLUME
SCRATCH_OPTS=$SCRATCH_OPTS
EOF
  # Paths that must stay unreadable for the sandbox user. The list names real files of this host, so it stays on
  # the host and never goes into git. The seed holds the two env files that the repository documents; the admin
  # adds the rest with --unreadable-paths FILE (one path per line) or by editing the file. A line that is already
  # there is not added again, and no line is ever removed.
  [ -e "$ETC/unreadable-paths" ] || echo "# One absolute path per line. The check fails when the sandbox user can read one of them." > "$ETC/unreadable-paths"
  { echo "$REPO/.env"; echo "$REPO/.env.hermes"; [ -z "$PATHS_FILE" ] || cat "$PATHS_FILE"; } | while IFS= read -r p; do
    [ -n "$p" ] && ! grep -qxF "$p" "$ETC/unreadable-paths" && echo "$p" >> "$ETC/unreadable-paths"
  done || true
  chmod 600 "$ETC/check.env" "$ETC/unreadable-paths"
  systemctl enable --now hermes-podman-check.timer hermes-podman-canary.timer
fi
say "done. Next: docker/hermes/README.md, section 'Podman sandbox runtime'"
