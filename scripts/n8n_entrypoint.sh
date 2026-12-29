#!/bin/sh
# Wrapper entrypoint for self-hosted n8n:
# Runs idempotent bundled workflow initialization once (never overwrites user edits,
# imports workflows inactive by default) before handing off to n8n's official entrypoint.
set -eu

if [ "${N8N_AUTO_BOOTSTRAP_WORKFLOWS:-true}" = "true" ] && [ -f /opt/bootstrap_n8n_workflows.sh ]; then
  echo "[n8n-entrypoint] Running idempotent workflow initialization..."
  if ! sh /opt/bootstrap_n8n_workflows.sh --workflows-dir /opt/workflows; then
    echo "[n8n-entrypoint] WARNING: Workflow bootstrap encountered an error; continuing n8n startup." >&2
  fi
fi

exec /docker-entrypoint.sh "$@"
