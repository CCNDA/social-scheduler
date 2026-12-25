#!/bin/bash
# Consistent SQLite WAL hot backup with integrity check and 30-backup retention.
# NEVER use raw `cp` on an active SQLite WAL database.
#
# Usage:
#   SOCIAL_STATE_DIR=/srv/social-scheduler/state \
#   SOCIAL_BACKUP_DIR=/srv/social-scheduler/backups \
#   bash tools/backup_sqlite.sh
#
# Restore procedure (see README.md for full guide):
#   1. Stop dispatcher cron and php-fpm
#   2. Move existing social.sqlite, social.sqlite-wal, social.sqlite-shm aside
#   3. Copy verified backup file into place as social.sqlite
#   4. Verify `PRAGMA integrity_check;` returns `ok`
#   5. Fix ownership/permissions (chown / chmod 600 or 640)
#   6. Restart php-fpm and dispatcher cron
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -f "$REPO_ROOT/.env" ]; then
  while IFS='=' read -r k v; do
    [[ -z "$k" || "$k" =~ ^[[:space:]]*# ]] && continue
    k=$(printf '%s' "$k" | tr -d '[:space:]')
    case "$k" in
      SOCIAL_STATE_DIR|SOCIAL_BACKUP_DIR|SOCIAL_BACKUP_RETENTION)
        v=$(printf '%s' "$v" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
        if [ -z "${!k:-}" ]; then
          export "$k=$v"
        fi
        ;;
    esac
  done < "$REPO_ROOT/.env"
fi

STATE_DIR="${SOCIAL_STATE_DIR:-$REPO_ROOT/state}"
BACKUP_DIR="${SOCIAL_BACKUP_DIR:-$STATE_DIR/backups}"
RETENTION_COUNT="${SOCIAL_BACKUP_RETENTION:-30}"
if ! [[ "$RETENTION_COUNT" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: SOCIAL_BACKUP_RETENTION must be an integer >= 1 (got: $RETENTION_COUNT)" >&2
  exit 1
fi
DB_PATH="$STATE_DIR/social.sqlite"

if [ ! -f "$DB_PATH" ]; then
  echo "ERROR: SQLite database not found: $DB_PATH" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" 2>/dev/null || true
STAMP="$(date +%Y%m%d-%H%M%S)"
FINAL_DEST="$BACKUP_DIR/social-${STAMP}.sqlite"
if [ -e "$FINAL_DEST" ]; then
  SUFFIX=1
  while [ -e "$BACKUP_DIR/social-${STAMP}-${SUFFIX}.sqlite" ]; do
    SUFFIX=$((SUFFIX + 1))
  done
  FINAL_DEST="$BACKUP_DIR/social-${STAMP}-${SUFFIX}.sqlite"
fi
TMP_DEST="${FINAL_DEST}.$$.tmp"
trap 'rm -f "${TMP_DEST:-}"' EXIT

if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB_PATH" ".timeout 5000" ".backup '$TMP_DEST'"
  check_out=$(sqlite3 "$TMP_DEST" "PRAGMA integrity_check;")
else
  PYBIN=$(command -v python3 || command -v python || true)
  if [ -z "$PYBIN" ]; then
    echo "ERROR: Neither sqlite3 nor python3 found for hot backup" >&2
    exit 1
  fi
  check_out=$("$PYBIN" - "$DB_PATH" "$TMP_DEST" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path, timeout=5.0)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    res = dst.execute("PRAGMA integrity_check;").fetchone()[0]
    print(res)
finally:
    dst.close()
    src.close()
PY
)
fi

if [ "$check_out" != "ok" ]; then
  rm -f "$TMP_DEST"
  echo "ERROR: Backup integrity check failed: $check_out" >&2
  exit 2
fi

mv "$TMP_DEST" "$FINAL_DEST"
chmod 600 "$FINAL_DEST" 2>/dev/null || true

# Retain only the newest RETENTION_COUNT backups
mapfile -t backups < <(ls -1t "$BACKUP_DIR"/social-*.sqlite 2>/dev/null || true)
if [ "${#backups[@]}" -gt "$RETENTION_COUNT" ]; then
  for ((i=RETENTION_COUNT; i<${#backups[@]}; i++)); do
    rm -f "${backups[$i]}"
  done
fi

echo "OK: hot backup verified -> $FINAL_DEST (total kept: $(ls -1 "$BACKUP_DIR"/social-*.sqlite | wc -l | tr -d ' '))"
