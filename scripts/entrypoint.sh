#!/usr/bin/env sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
mkdir -p \
  "${DATA_DIR}/database" \
  "${DATA_DIR}/imports" \
  "${DATA_DIR}/media/pending" \
  "${DATA_DIR}/media/processed" \
  "${DATA_DIR}/media/failed" \
  "${DATA_DIR}/credentials" \
  "${DATA_DIR}/logs" \
  "${DATA_DIR}/backups"

echo "[entrypoint] Running Alembic database migrations..."
alembic upgrade head

echo "[entrypoint] Starting Instagram Migration Worker on 0.0.0.0:8000..."
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers 1
