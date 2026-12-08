#!/bin/bash
# Consistent SQLite WAL hot backup with integrity check and 30-day retention.
# NEVER use raw `cp` on an active SQLite WAL database.
#
# Usage:
#   SOCIAL_STATE_DIR=/srv/social-scheduler/state \
#   SOCIAL_BACKUP_DIR=/srv/social-scheduler/backups \
#   bash tools/backup_sqlite.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -f "$REPO_ROOT/.env" ]; then
  while IFS='=' read -r k v; do
    [[ -z "$k" || "$k" =~ ^[[:space:]]*# ]] && continue
    k=$(printf '%s' "$k" | tr -d '[:space:]')
    v=$(printf '%s' "$v" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
    if [ -z "${!k:-}" ]; then
      export "$k=$v"
    fi
  done < "$REPO_ROOT/.env"
fi

STATE_DIR="${SOCIAL_STATE_DIR:-$REPO_ROOT/state}"
BACKUP_DIR="${SOCIAL_BACKUP_DIR:-$STATE_DIR/backups}"
RETENTION_COUNT="${SOCIAL_BACKUP_RETENTION:-30}"
DB_PATH="$STATE_DIR/social.sqlite"

if [ ! -f "$DB_PATH" ]; then
  echo "ERROR: SQLite database not found: $DB_PATH" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
TMP_DEST="$BACKUP_DIR/.social-${STAMP}.sqlite.tmp"
FINAL_DEST="$BACKUP_DIR/social-${STAMP}.sqlite"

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
