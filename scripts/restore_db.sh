#!/usr/bin/env sh
# Safe SQLite restoration script with integrity check and automatic pre-restore snapshot.
set -eu

if [ $# -lt 1 ]; then
  echo "Usage: $0 <path-to-backup.sqlite>" >&2
  exit 1
fi

BACKUP_FILE="$1"
DATA_DIR="${DATA_DIR:-/data}"
DB_PATH="${DATA_DIR}/database/migration.sqlite"
BACKUP_DIR="${DATA_DIR}/backups"

if [ ! -f "${BACKUP_FILE}" ]; then
  echo "ERROR: Backup file does not exist: ${BACKUP_FILE}" >&2
  exit 1
fi

INTEGRITY="$(sqlite3 "${BACKUP_FILE}" "PRAGMA integrity_check;")"
if [ "${INTEGRITY}" != "ok" ]; then
  echo "ERROR: Refusing to restore corrupt backup (${INTEGRITY})" >&2
  exit 1
fi

mkdir -p "${DATA_DIR}/database" "${BACKUP_DIR}"

if [ -f "${DB_PATH}" ]; then
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  PRE_SNAPSHOT="${BACKUP_DIR}/migration_backup_${STAMP}_pre_restore.sqlite"
  sqlite3 "${DB_PATH}" ".timeout 30000" ".backup '${PRE_SNAPSHOT}'"
  echo "Pre-restore safety snapshot saved: ${PRE_SNAPSHOT}"
fi

# Restore atomically via SQLite backup API (safe even when WAL files exist)
sqlite3 "${BACKUP_FILE}" ".timeout 30000" ".backup '${DB_PATH}'"
sqlite3 "${DB_PATH}" "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null

POST_CHECK="$(sqlite3 "${DB_PATH}" "PRAGMA integrity_check;")"
if [ "${POST_CHECK}" != "ok" ]; then
  echo "ERROR: Restored database failed integrity check: ${POST_CHECK}" >&2
  exit 1
fi

echo "Database restored and verified successfully from: ${BACKUP_FILE}"
