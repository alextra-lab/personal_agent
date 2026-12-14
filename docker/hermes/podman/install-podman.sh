#!/bin/bash
# Install the rootless Podman runtime for the Hermes sandboxes (FRE-1841). Idempotent. Run as root.
#
#   sudo docker/hermes/podman/install-podman.sh [--dry-run] [--repo-root DIR] [--admin-home DIR]
#                                               [--image-source DOCKER_IMAGE_ID] [--skip-image]
#                                               [--unreadable-paths FILE]
#
# --dry-run prints every action and changes nothing. It needs no root and no Podman (a test runs it).
# The sandbox image (terminal.docker_image) is built from docker/hermes/sandbox when Docker lacks it, then loaded
# into the Podman store (FRE-1843). --image-source ID tags an existing Docker image with that name instead.
# Before each change to a path that this script did not create, it records the old value in
# /etc/hermes-podman/rollback.env (once: a second run never overwrites an old value). uninstall-podman.sh
# reads that file. It never touches Docker's configuration, Docker's nft tables, sshd or a container.
# It also creates the sandbox output folder (a 128 MB loop file system at /opt/data/output, FRE-1848) and the daily prune.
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
# The sandbox output folder (FRE-1848): a 128 MB loop file system at the host path that config.yaml names as the host side
# of `/output` and that docker-compose.yml binds into `hermes` and `hermes-signal` at the same path. A test compares them.
OUTPUT_DIR=/opt/data/output
OUTPUT_IMG=/var/lib/hermes-output.img
OUTPUT_SIZE=128M
FSTAB=/etc/fstab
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
# The value goes into a file that the check script sources, so it must be a plain qualified name.
if ! grep -qE '^localhost/[A-Za-z0-9._/-]+:[A-Za-z0-9._-]+$' <<<"$IMAGE"; then
  echo "terminal.docker_image must be a qualified localhost/NAME:TAG name: $IMAGE" >&2; exit 1
fi
# The tag ends with the first 12 hex digits of the SHA-256 of the two build inputs of the image (FRE-1843): a
# changed input needs a new tag, so a stale image is never reused. A test computes the same value.
SANDBOX_DIR=$HERMES_DIR/sandbox
SANDBOX_SHA=$(cat "$SANDBOX_DIR/Dockerfile.sandbox" "$SANDBOX_DIR/requirements-sandbox.txt" | sha256sum | cut -d' ' -f1)
want=${SANDBOX_SHA:0:12}
# The build writes the full hash into this label of the image. Only an image that carries it is loaded: a Docker image
# that was tagged by hand (--image-source) or built from older files under the same tag is refused.
SANDBOX_LABEL=org.seshat.hermes-sandbox.inputs-sha256
if [ "${IMAGE##*-}" != "$want" ]; then
  echo "terminal.docker_image must end with -$want (the hash of sandbox/Dockerfile.sandbox and sandbox/requirements-sandbox.txt): $IMAGE" >&2
  exit 1
fi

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
  # --system: useradd then allocates no subuid range of its own. A second range would map container ids
  # outside the range that the nft file blocks.
  run useradd --system --uid "$SB_UID" --user-group --no-create-home --home-dir "$SB_HOME" --shell /usr/sbin/nologin "$SB_USER"
fi
SUBID_LAST=$((SUBID_START + SUBID_COUNT - 1))
for pair in "subuid --del-subuids --add-subuids" "subgid --del-subgids --add-subgids"; do
  read -r f del add <<<"$pair"
  # Remove every range of this user except the one range of the design (a host that got one from useradd).
  while IFS=: read -r n s c; do
    if [ "$n" = "$SB_USER" ] && [ "$s:$c" != "$SUBID_START:$SUBID_COUNT" ]; then
      run usermod "$del" "$s-$((s + c - 1))" "$SB_USER"
    fi
  done < "/etc/$f"
  grep -q "^$SB_USER:$SUBID_START:$SUBID_COUNT$" "/etc/$f" || run usermod "$add" "$SUBID_START-$SUBID_LAST" "$SB_USER"
done
if [ "$DRY" = 0 ]; then
  # Fail loud: the id ranges of the user must be exactly the set that the firewall rule names.
  [ "$(id -u "$SB_USER")" = "$SB_UID" ] || { echo "$SB_USER has not uid $SB_UID" >&2; exit 1; }
  for f in /etc/subuid /etc/subgid; do
    [ "$(grep -c "^$SB_USER:" "$f")" = 1 ] && grep -qx "$SB_USER:$SUBID_START:$SUBID_COUNT" "$f" \
      || { echo "$f must hold exactly one range for $SB_USER: $SUBID_START:$SUBID_COUNT" >&2; exit 1; }
    awk -F: -v u="$SB_USER" -v s="$SUBID_START" -v e="$SUBID_LAST" \
      '$1 != u && $2 <= e && $2 + $3 - 1 >= s {bad = 1} END {exit bad}' "$f" \
      || { echo "$f: another user holds ids inside $SUBID_START-$SUBID_LAST" >&2; exit 1; }
  done
  grep -qF "meta skuid { $SB_UID, $SUBID_START-$SUBID_LAST }" "$HERE/net-block.nft" \
    || { echo "net-block.nft does not name uid $SB_UID and $SUBID_START-$SUBID_LAST" >&2; exit 1; }
fi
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
run install -d -o root -g root -m 755 "$SB_HOME"
# Not on a mounted store: its root belongs to the sandbox user, and a root `install -d` would flip it.
mountpoint -q "$DATA" 2>/dev/null || run install -d -o root -g root -m 755 "$DATA"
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
# The root of the mounted store is a mount point (never a link). Below it root writes nothing: the sandbox user
# owns the tree and could plant a link, so everything inside is made as that user.
if [ "$DRY" = 1 ] || [ "$(stat -c '%U:%a' "$DATA")" != "$SB_USER:700" ]; then
  run chown "$SB_USER:$SB_USER" "$DATA"
  run chmod 700 "$DATA"
fi
run setpriv --reuid "$SB_UID" --regid "$SB_UID" --clear-groups mkdir -p -m 700 "$DATA/tmp"

# --- 4b. The sandbox output folder: a 128 MB loop file system (FRE-1848) -------------------------------------
say "output folder $OUTPUT_DIR"
# A plain directory with files in it would be hidden by the mount, and its files would still be on the root disk:
# stop and let a person look at it. An empty plain directory is fine (the mount covers it).
if [ -d "$OUTPUT_DIR" ] && ! mountpoint -q "$OUTPUT_DIR" 2>/dev/null && [ -n "$(ls -A "$OUTPUT_DIR" 2>/dev/null)" ]; then
  echo "$OUTPUT_DIR exists as a plain directory with files in it, and it is not a mount point: move or delete them, then run again" >&2
  exit 1
fi
# /opt/data holds the (empty, root-owned) directories that Hermes binds read-only into every sandbox. Docker made it.
[ -d "$OUTPUT_DIR" ] || record OUTPUT_DIR_CREATED yes
OUTPUT_PARENT=$(dirname "$OUTPUT_DIR")
[ -d "$OUTPUT_PARENT" ] || run install -d -o root -g root -m 755 "$OUTPUT_PARENT"
# Not on a mounted folder: its root belongs to the sandbox user, and a root `install -d` would flip it.
mountpoint -q "$OUTPUT_DIR" 2>/dev/null || run install -d -o root -g root -m 755 "$OUTPUT_DIR"
if [ ! -e "$OUTPUT_IMG" ]; then
  record OUTPUT_IMG_CREATED yes
  run truncate -s "$OUTPUT_SIZE" "$OUTPUT_IMG"
  run mkfs.ext4 -q -m 0 -L hsoutput "$OUTPUT_IMG"
  run chmod 600 "$OUTPUT_IMG"
fi
# nofail: a damaged image must not stop the boot. x-systemd.before: with nofail alone the mount is not ordered before
# docker.service, so Docker could start `hermes` first and bind the empty plain directory (the compose binds use rslave
# as the second line of defense, and hermes-podman-check compares the device numbers).
OUTPUT_FSTAB_LINE="$OUTPUT_IMG $OUTPUT_DIR ext4 loop,nodev,nosuid,nofail,x-systemd.before=docker.service 0 2"
if ! grep -qxF "$OUTPUT_FSTAB_LINE" "$FSTAB" 2>/dev/null; then
  record OUTPUT_FSTAB_LINE_ADDED yes
  if [ "$DRY" = 1 ]; then echo "+ append to $FSTAB: $OUTPUT_FSTAB_LINE"; else echo "$OUTPUT_FSTAB_LINE" >> "$FSTAB"; fi
  have systemctl && run systemctl daemon-reload
fi
mountpoint -q "$OUTPUT_DIR" 2>/dev/null || run mount "$OUTPUT_DIR"
# The root of the mounted folder belongs to the sandbox user (it writes there). Mode 755: `hermes` and `hermes-signal` run as
# uid 10001, which is neither the owner nor in a group of it (the image drops supplementary groups), so they read as "other".
# Root writes nothing below it.
if [ "$DRY" = 1 ] || [ "$(stat -c '%U:%a' "$OUTPUT_DIR")" != "$SB_USER:755" ]; then
  run chown "$SB_USER:$SB_USER" "$OUTPUT_DIR"
  run chmod 755 "$OUTPUT_DIR"
fi

# --- 5. Configuration, wrapper, check script and units -------------------------------------------------------
say "files"
changed=0
sock_changed=0
cmp -s "$HERE/hermes-podman.socket" "$UNITS/hermes-podman.socket" 2>/dev/null || sock_changed=1
# The API process reads both conf files and the wrapper at its start: a change needs a restart of the unit.
cmp -s "$HERE/containers.conf" "$ETC/containers.conf" 2>/dev/null || changed=1
cmp -s "$HERE/storage.conf" "$ETC/storage.conf" 2>/dev/null || changed=1
cmp -s "$HERE/hermes-podman-start" "$LIBEXEC/hermes-podman-start" 2>/dev/null || changed=1
run install -m 644 "$HERE/containers.conf" "$ETC/containers.conf"
run install -m 644 "$HERE/storage.conf" "$ETC/storage.conf"
run install -m 644 "$HERE/net-block.nft" "$ETC/net-block.nft"
run install -d -m 755 "$LIBEXEC"
run install -m 755 -o root -g root "$HERE/hermes-podman-start" "$LIBEXEC/hermes-podman-start"
run install -m 755 -o root -g root "$HERE/hermes-podman-check" "$LIBEXEC/hermes-podman-check"
for u in hermes-podman.socket hermes-podman.service hermes-podman-netblock.service \
         hermes-podman-check.service hermes-podman-check.timer \
         hermes-podman-canary.service hermes-podman-canary.timer; do
  cmp -s "$HERE/$u" "$UNITS/$u" 2>/dev/null || changed=1
  run install -m 644 "$HERE/$u" "$UNITS/$u"
done
# The prune units run on their own: a change to them must not set `changed`, because that restarts hermes-podman.service
# and kills every sandbox.
for u in hermes-output-prune.service hermes-output-prune.timer; do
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
# A socket unit that changed needs a restart of the socket itself. systemd refuses that while the API runs, so
# stop the API first (the next use of the socket starts it again).
if [ "$sock_changed" = 1 ] && [ "$DRY" = 0 ] && systemctl is-active --quiet hermes-podman.socket; then
  run systemctl stop hermes-podman.service
  run systemctl restart hermes-podman.socket
elif [ "$changed" = 1 ] && [ "$DRY" = 0 ] && systemctl is-active --quiet hermes-podman.service; then
  run systemctl restart hermes-podman.service
fi
if [ "$DRY" = 0 ]; then
  for _ in $(seq 1 30); do [ -S "$SOCK" ] && break; sleep 1; done
  [ -S "$SOCK" ] || { echo "the socket $SOCK did not appear" >&2; exit 1; }
fi

# --- 7. Image, scratch volume, fingerprint -------------------------------------------------------------------
say "image and scratch volume"
# Refuse a Docker image that does not carry the label with the hash of the build inputs.
need_label() {
  local got
  got=$(docker image inspect --format "{{index .Config.Labels \"$SANDBOX_LABEL\"}}" "$1" 2>/dev/null || true)
  if [ "$got" != "$SANDBOX_SHA" ]; then
    echo "the Docker image $1 does not carry the label $SANDBOX_LABEL=$SANDBOX_SHA (read: '${got:-none}'): it was not built from docker/hermes/sandbox. Remove it (docker rmi) and run again" >&2
    exit 1
  fi
}
if [ "$SKIP_IMAGE" = 0 ]; then
  if [ "$DRY" = 1 ]; then
    echo "+ when Docker lacks $IMAGE: docker build --build-arg SANDBOX_INPUTS_SHA256=$SANDBOX_SHA -t $IMAGE -f $SANDBOX_DIR/Dockerfile.sandbox $SANDBOX_DIR (or docker tag ${IMAGE_SRC:-<--image-source>} $IMAGE)"
    echo "+ refuse a Docker image that lacks the label $SANDBOX_LABEL=$SANDBOX_SHA"
    echo "+ docker save $IMAGE | ${PM[*]} load   (when the image is missing; first check the free space of the store)"
    echo "+ after the load: remove the other ${IMAGE%:*}:* tags from Docker (never $IMAGE)"
  elif ! "${PM[@]}" image exists "$IMAGE" 2>/dev/null; then
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
      if [ -n "$IMAGE_SRC" ]; then
        need_label "$IMAGE_SRC"
        docker tag "$IMAGE_SRC" "$IMAGE"
      else
        # The build runs pip: it needs memory, and an earlier build on this host was killed for the lack of it.
        avail_kb=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
        if [ "${avail_kb:-0}" -lt "${SANDBOX_BUILD_MIN_KB:-2097152}" ]; then
          echo "less than 2 GiB of memory available (${avail_kb:-0} kB): not building the sandbox image now" >&2; exit 1
        fi
        docker build --build-arg "SANDBOX_INPUTS_SHA256=$SANDBOX_SHA" -t "$IMAGE" -f "$SANDBOX_DIR/Dockerfile.sandbox" "$SANDBOX_DIR"
      fi
    fi
    need_label "$IMAGE"
    # The store is a 4 GB file system. Podman keeps the layers unpacked, and the older image stays until the
    # fingerprint step below removes it: ask for one and a half times the size of the Docker image.
    size=$(docker image inspect --format '{{.Size}}' "$IMAGE" 2>/dev/null || true)
    avail=$(df --output=avail -B1 "$DATA" 2>/dev/null | tail -n 1 | tr -d ' ' || true)
    # An empty or non-numeric value would make the test below fail inside `if`, which set -e ignores: the load would run.
    if ! [[ "$size" =~ ^[0-9]+$ && "$avail" =~ ^[0-9]+$ ]]; then
      echo "cannot read the size of the image ('$size') or the free space of the store $DATA ('$avail'): not loading it" >&2; exit 1
    fi
    if [ "$avail" -lt $((size + size / 2)) ]; then
      echo "the store $DATA has $avail bytes free; the image needs $((size + size / 2)): not loading it" >&2; exit 1
    fi
    # The tag in Docker's store gives the loaded image its qualified name. A digest pin cannot be looked up
    # after a load (the load keeps the digest in the record but gives no repository name).
    docker save "$IMAGE" | "${PM[@]}" load
    # Older tags of the repository (528 MB each) stay in Docker's store otherwise. Untag only the other names: the tag
    # of the image that was just loaded is never touched, and an image that a container uses is not removed.
    docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -x "${IMAGE%:*}:.*" | grep -vxF "$IMAGE" \
      | while IFS= read -r old; do docker image rm "$old" >/dev/null 2>&1 || true; done || true
  fi
fi
# Hermes reuses a sandbox by label and image NAME only: a reused sandbox keeps its old limits. Remove every
# sandbox when the image or a sandbox setting changed since the last install. This comes before the volume
# step: a sandbox that mounts the old volume would block its removal.
settings=$(grep -E '^  (docker_image|docker_extra_args|container_cpu|container_memory|docker_network|docker_volumes):' \
  "$HERMES_DIR/config.yaml" | tr -d ' ' || true)
if [ "$DRY" = 1 ]; then
  echo "+ fingerprint of the image id, the sandbox settings and the scratch options; remove all sandboxes when it changed"
  echo "+ create the volume $SCRATCH_VOLUME (tmpfs, $SCRATCH_OPTS) through the socket, when it is missing or differs"
  echo "+ remove the older images of the sandbox repository"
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
  cur=$("${PM[@]}" volume inspect --format '{{index .Options "o"}} {{index .Options "type"}} {{index .Options "device"}}' "$SCRATCH_VOLUME" 2>/dev/null || true)
  if [ "$cur" != "$SCRATCH_OPTS tmpfs tmpfs" ]; then
    if [ -n "$cur" ]; then
      # Guard: never remove a volume that a sandbox still mounts (its data would go).
      if "${PM[@]}" ps -a --filter "volume=$SCRATCH_VOLUME" -q | grep -q .; then
        echo "the volume $SCRATCH_VOLUME differs ($cur) and a sandbox mounts it: remove that sandbox, run again" >&2
        exit 1
      fi
      "${PM[@]}" volume rm "$SCRATCH_VOLUME" >/dev/null
    fi
    "${PM[@]}" volume create --driver local --opt type=tmpfs --opt device=tmpfs \
      --opt "o=$SCRATCH_OPTS" "$SCRATCH_VOLUME" >/dev/null
  fi
  # An older image of the repository stays in the 4 GB store otherwise. A sandbox that still uses one blocks
  # its removal: that is not an error here.
  repo=${IMAGE%:*}
  "${PM[@]}" image ls --format '{{.Repository}}:{{.Tag}}' | grep -x "$repo:.*" | grep -vxF "$IMAGE" \
    | while IFS= read -r old; do "${PM[@]}" image rm "$old" >/dev/null 2>&1 || true; done || true
fi

# --- 8. Settings of the recurring check ---------------------------------------------------------------------
say "check"
if [ "$DRY" = 1 ]; then
  echo "+ write $ETC/check.env and $ETC/unreadable-paths; enable hermes-podman-check.timer, hermes-podman-canary.timer and hermes-output-prune.timer"
else
  cat > "$ETC/check.env" <<EOF
IMAGE='$IMAGE'
SB_USER='$SB_USER'
SB_UID='$SB_UID'
SUBID_START='$SUBID_START'
SUBID_COUNT='$SUBID_COUNT'
SCRATCH_VOLUME='$SCRATCH_VOLUME'
SCRATCH_OPTS='$SCRATCH_OPTS'
OUTPUT_DIR='$OUTPUT_DIR'
OUTPUT_CONTAINERS='hermes-hermes-1 hermes-hermes-signal-1'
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
  systemctl enable --now hermes-podman-check.timer hermes-podman-canary.timer hermes-output-prune.timer
fi
say "done. Next: docker/hermes/README.md, section 'Podman sandbox runtime'"
