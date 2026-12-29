#!/usr/bin/env sh
# Safe online SQLite backup script (WAL-compatible) with integrity verification and pruning.
set -eu

DATA_DIR="${DATA_DIR:-/data}"
DB_PATH="${DATA_DIR}/database/migration.sqlite"
BACKUP_DIR="${DATA_DIR}/backups"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-30}"

if [ ! -f "${DB_PATH}" ]; then
  echo "ERROR: Database not found at ${DB_PATH}" >&2
  exit 1
fi

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/migration_backup_${TIMESTAMP}.sqlite"

# Use SQLite online backup API so WAL transactions are safely snapshotted
sqlite3 "${DB_PATH}" ".timeout 30000" ".backup '${OUT_FILE}'"

INTEGRITY="$(sqlite3 "${OUT_FILE}" "PRAGMA integrity_check;")"
if [ "${INTEGRITY}" != "ok" ]; then
  echo "ERROR: Backup integrity check failed: ${INTEGRITY}" >&2
  rm -f "${OUT_FILE}"
  exit 1
fi

# Prune backups older than retention period
find "${BACKUP_DIR}" -maxdepth 1 -type f -name "migration_backup_*.sqlite" -mtime "+${RETENTION_DAYS}" -delete

echo "Backup created and verified: ${OUT_FILE}"
