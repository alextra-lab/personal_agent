#!/bin/bash
# Install the nightly Seshat backup on the host (FRE-1881). Idempotent. Run as root, by master, from a checkout.
#
#   sudo infrastructure/backup/install-seshat-backup.sh [--dry-run] [--public-key FILE --expect-fingerprint FPR]
#                                                       [--ntfy-from-env-file FILE] [--es-password-from-env-file FILE]
#                                                       [--enable-timer] [--enable-restore-timer]
#   sudo ... --set-env NAME          read ONE value from standard input into the env file (a secret never goes in argv);
#                                    SESHAT_BACKUP_NTFY_URL goes to ntfy.env, SESHAT_BACKUP_ES_PASSWORD to es.env, the S3 settings to backup.env
#
# What it does: (1) the two scripts to /usr/local/libexec, the units to /etc/systemd/system, `systemctl daemon-reload`;
# (2) /var/backups/seshat (mode 700) and /etc/seshat-backup (mode 700);
# (3) the env file /etc/seshat-backup/backup.env (mode 600) from env.example when it does not exist yet (the R2
#     settings and the Elasticsearch password), and, with --ntfy-from-env-file, the copy of AGENT_OWNER_NTFY_URL in its OWN
#     file, /etc/seshat-backup/ntfy.env (mode 600), which the failure unit loads alone. With --es-password-from-env-file, the
#     value of ES_BACKUP_PASSWORD of that file (/opt/seshat/.env) goes into es.env (mode 600, loaded by the backup unit ONLY, not
#     by the restore check) as SESHAT_BACKUP_ES_PASSWORD. No value
#     is ever printed;
# (4) with --public-key, the public key file of the backup, checked (armored PUBLIC key, no private key, can encrypt,
#     and the primary fingerprint matches --expect-fingerprint, which is REQUIRED with --public-key) and copied to /etc/seshat-backup (mode 600);
# (5) both folders appended to /etc/hermes-podman/unreadable-paths when that file exists (once);
# (6) only with --enable-timer: `systemctl enable --now seshat-backup.timer`. Enable it after the owner prerequisites
#     exist and one manual run worked. A timer that runs without the bucket fails every night and pushes every night.
#     Only with --enable-restore-timer: the monthly restore check, the same way (after one manual restore check worked).
#
# It never starts the backup or the restore check, never touches Docker, Grafana or Hermes. --dry-run prints each action and changes nothing.
# --root DIR and --no-systemctl are for the test: they put everything under DIR and skip systemctl.
set -euo pipefail

DRY=0
ROOT=""
SYSTEMCTL=1
ENABLE=0
ENABLE_RESTORE=0
ES_FILE=""
PUBKEY=""
EXPECT_FPR=""
NTFY_FILE=""
SET_ENV=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --root) ROOT=${2%/}; shift ;;
    --no-systemctl) SYSTEMCTL=0 ;;
    --enable-timer) ENABLE=1 ;;
    --enable-restore-timer) ENABLE_RESTORE=1 ;;
    --es-password-from-env-file) ES_FILE=$2; shift ;;
    --public-key) PUBKEY=$2; shift ;;
    --expect-fingerprint) EXPECT_FPR=$2; shift ;;
    --ntfy-from-env-file) NTFY_FILE=$2; shift ;;
    --set-env) SET_ENV=$2; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

HERE=$(cd "$(dirname "$0")" && pwd)
LIBEXEC=$ROOT/usr/local/libexec
UNITS=$ROOT/etc/systemd/system
CONF=$ROOT/etc/seshat-backup
ENV_FILE=$CONF/backup.env
NTFY_ENV_FILE=$CONF/ntfy.env
ES_ENV_FILE=$CONF/es.env
KEY_DEST=$CONF/backup-public-key.asc
DATA=$ROOT/var/backups/seshat
UNREADABLE=$ROOT/etc/hermes-podman/unreadable-paths
SETTINGS=(SESHAT_BACKUP_S3_ENDPOINT SESHAT_BACKUP_S3_BUCKET SESHAT_BACKUP_S3_ACCESS_KEY_ID
  SESHAT_BACKUP_S3_SECRET_ACCESS_KEY SESHAT_BACKUP_ES_PASSWORD SESHAT_BACKUP_NTFY_URL)
# The ntfy URL has its own file (the failure unit loads only that one), and so has the Elasticsearch password (only the backup
# unit loads it; the restore check never uses it). Every other setting is in backup.env.
file_of() {
  case "$1" in
    SESHAT_BACKUP_NTFY_URL) echo "$NTFY_ENV_FILE" ;;
    SESHAT_BACKUP_ES_PASSWORD) echo "$ES_ENV_FILE" ;;
    *) echo "$ENV_FILE" ;;
  esac
}

say() { echo "== $*"; }
run() {
  if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi
}
fail() { echo "install-seshat-backup: $*" >&2; exit 1; }

if [ "$DRY" = 0 ] && [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then
  echo "run as root (or use --dry-run)" >&2
  exit 1
fi

# Put NAME=VALUE in its env file: replace the line or append it. The value is never printed. Mode stays 600.
set_env_value() {
  local name=$1 value=$2 found=0 tmp target
  target=$(file_of "$name")
  case " ${SETTINGS[*]} " in *" $name "*) ;; *) fail "not a setting of the backup: $name" ;; esac
  [ -n "$value" ] || fail "the value of $name is empty"
  if [[ $value =~ [[:space:]\"\'\\\`] ]]; then fail "the value of $name holds a space, a quote, a backslash or a backtick"; fi
  if [ "$DRY" = 1 ]; then echo "+ set $name in $target (value not shown)"; return; fi
  [ -f "$target" ] || install -m 600 /dev/null "$target"
  tmp=$(mktemp "$CONF/.env.XXXXXX")
  while IFS= read -r line || [ -n "$line" ]; do
    if [[ $line == "$name="* ]]; then
      printf '%s=%s\n' "$name" "$value" >>"$tmp"
      found=1
    else
      printf '%s\n' "$line" >>"$tmp"
    fi
  done <"$target"
  [ "$found" = 1 ] || printf '%s=%s\n' "$name" "$value" >>"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$target"
}

umask 077

# ---- --set-env: one value from standard input, then stop ------------------------------------------------
if [ -n "$SET_ENV" ]; then
  [ -d "$CONF" ] || fail "$CONF does not exist: run the installer without --set-env first"
  IFS= read -r value || true
  set_env_value "$SET_ENV" "$value"
  echo "set $SET_ENV in $(file_of "$SET_ENV")"
  exit 0
fi

# ---- the public key is checked before anything is written ------------------------------------------------
# The job never checks which key it encrypts to. This fingerprint check is the only proof that the dumps go to the
# owner's key (AC 3b), so a key with no expected fingerprint is refused, also in a dry run.
[ -z "$EXPECT_FPR" ] || [ -n "$PUBKEY" ] || fail "--expect-fingerprint needs --public-key"
if [ -n "$PUBKEY" ]; then
  [ -n "$EXPECT_FPR" ] || fail "--public-key needs --expect-fingerprint FPR (the owner gives the primary fingerprint of the backup key; the job never checks which key it encrypts to)"
  [ -r "$PUBKEY" ] || fail "cannot read the key file $PUBKEY"
  if grep -q 'PRIVATE KEY BLOCK' "$PUBKEY"; then fail "$PUBKEY holds a private key. Give the PUBLIC key file only"; fi
  grep -q 'BEGIN PGP PUBLIC KEY BLOCK' "$PUBKEY" || fail "$PUBKEY is not an armored public key"
  if [ "$DRY" = 0 ]; then
    checkhome=$(mktemp -d)
    trap 'rm -rf "$checkhome"' EXIT
    listing=$(gpg --homedir "$checkhome" --batch --no-tty --show-keys --with-colons "$PUBKEY" 2>/dev/null) ||
      fail "gpg cannot read $PUBKEY"
    # field 12 = key capabilities: an `e` on the primary key or on a subkey can encrypt
    # A here-string, not a pipe: under pipefail `grep -q` can end the pipe early and give a false failure.
    grep -qi 'e' < <(grep -E '^(pub|sub):' <<<"$listing" | cut -d: -f12) || fail "no key in $PUBKEY can encrypt"
    if [ -n "$EXPECT_FPR" ]; then
      want=$(tr -d ' ' <<<"$EXPECT_FPR" | tr '[:lower:]' '[:upper:]')
      have=$(grep '^fpr:' <<<"$listing" | head -n 1 | cut -d: -f10 | tr '[:lower:]' '[:upper:]' || true)
      [ "$have" = "$want" ] || fail "the primary fingerprint of $PUBKEY is not the expected one"
    fi
  fi
fi

say "files"
run install -d -m 755 "$LIBEXEC" "$UNITS"
run install -m 755 "$HERE/seshat-backup" "$LIBEXEC/seshat-backup"
run install -m 755 "$HERE/seshat-restore-check" "$LIBEXEC/seshat-restore-check"
for unit in seshat-backup.service seshat-backup.timer seshat-backup-failure@.service seshat-backup-restore-check.service \
  seshat-backup-restore-check.timer; do
  run install -m 644 "$HERE/$unit" "$UNITS/$unit"
done
run install -d -m 700 "$CONF" "$DATA"

say "env file"
if [ "$DRY" = 1 ]; then
  echo "+ create $ENV_FILE from env.example when it is missing (mode 600)"
elif [ ! -f "$ENV_FILE" ]; then
  grep -v '^#' "$HERE/env.example" | grep -v '^$' >"$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "created $ENV_FILE (values empty: fill them, see docs/guides/SESHAT_BACKUP.md)"
else
  chmod 600 "$ENV_FILE"
  echo "$ENV_FILE exists: left as it is"
fi
if [ -n "$NTFY_FILE" ]; then
  [ -r "$NTFY_FILE" ] || fail "cannot read $NTFY_FILE"
  ntfy=$(grep -m1 '^AGENT_OWNER_NTFY_URL=' "$NTFY_FILE" | cut -d= -f2- || true)
  ntfy=${ntfy#\"}; ntfy=${ntfy%\"}; ntfy=${ntfy#\'}; ntfy=${ntfy%\'}
  [ -n "$ntfy" ] || fail "AGENT_OWNER_NTFY_URL is not set in $NTFY_FILE"
  set_env_value SESHAT_BACKUP_NTFY_URL "$ntfy"
  echo "copied the ntfy URL from $NTFY_FILE into $NTFY_ENV_FILE (value not shown)"
fi

if [ -n "$ES_FILE" ]; then
  [ -r "$ES_FILE" ] || fail "cannot read $ES_FILE"
  espw=$(grep -m1 '^ES_BACKUP_PASSWORD=' "$ES_FILE" | cut -d= -f2- || true)
  espw=${espw#\"}; espw=${espw%\"}; espw=${espw#\'}; espw=${espw%\'}
  [ -n "$espw" ] || fail "ES_BACKUP_PASSWORD is not set in $ES_FILE"
  set_env_value SESHAT_BACKUP_ES_PASSWORD "$espw"
  echo "copied ES_BACKUP_PASSWORD from $ES_FILE into $ES_ENV_FILE as SESHAT_BACKUP_ES_PASSWORD (value not shown)"
fi

if [ -n "$PUBKEY" ]; then
  say "public key"
  run install -m 600 "$PUBKEY" "$KEY_DEST"
fi

say "unreadable paths of the Podman sandbox"
if [ -f "$UNREADABLE" ] || [ "$DRY" = 1 ]; then
  for p in /var/backups/seshat /etc/seshat-backup; do
    if [ "$DRY" = 1 ]; then
      echo "+ append $p to $UNREADABLE when it is not there yet"
    elif ! grep -qxF "$p" "$UNREADABLE"; then
      printf '%s\n' "$p" >>"$UNREADABLE"
      echo "added $p"
    fi
  done
else
  echo "no $UNREADABLE yet: add /var/backups/seshat and /etc/seshat-backup when the Podman runtime is installed"
fi

if [ "$SYSTEMCTL" = 1 ]; then
  say "systemd"
  run systemctl daemon-reload
  if [ "$ENABLE" = 1 ]; then
    run systemctl enable --now seshat-backup.timer
  else
    echo "the backup timer is NOT enabled. After one good manual run: systemctl enable --now seshat-backup.timer"
  fi
  if [ "$ENABLE_RESTORE" = 1 ]; then
    run systemctl enable --now seshat-backup-restore-check.timer
  else
    echo "the restore-check timer is NOT enabled. After one good manual restore check: systemctl enable --now seshat-backup-restore-check.timer"
  fi
fi
echo "done"
