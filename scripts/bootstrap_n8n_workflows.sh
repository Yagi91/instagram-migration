#!/bin/sh
# =============================================================================
# Idempotent n8n Workflow Bootstrap Script (n8n Community Edition 3.x)
#
# Guarantees:
#   - Never imports duplicate workflows (checks existing deterministic IDs & names)
#   - Never overwrites administrator-customized workflows unless --force is passed
#   - Batches missing workflows into one fast CLI call (--separate --activeState=false)
#   - Imports all workflows INACTIVE by default
#   - Contains zero hardcoded credentials or secrets
# =============================================================================
set -eu

WORKFLOWS_DIR="/opt/workflows"
FORCE=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --workflows-dir)
      WORKFLOWS_DIR="$2"
      shift 2
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--workflows-dir DIR] [--force] [--dry-run]"
      exit 0
      ;;
    *)
      echo "[n8n-bootstrap] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [ ! -d "$WORKFLOWS_DIR" ]; then
  echo "[n8n-bootstrap] Workflows directory not found: $WORKFLOWS_DIR (skipping)"
  exit 0
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

EXISTING_JSON="$TMP_DIR/existing_workflows.json"
STAGE_DIR="$TMP_DIR/to_import"
mkdir -p "$STAGE_DIR"
echo "[]" > "$EXISTING_JSON"

# Export existing workflows from n8n SQLite database (non-fatal on brand-new DB)
if n8n export:workflow --all --output="$EXISTING_JSON" >/dev/null 2>&1; then
  :
else
  echo "[]" > "$EXISTING_JSON"
fi

IMPORTED=0
SKIPPED=0
TOTAL=0

for wf_file in "$WORKFLOWS_DIR"/*.json; do
  [ -e "$wf_file" ] || continue
  TOTAL=$((TOTAL + 1))

  META="$(node -e '
    const fs = require("fs");
    const existingRaw = fs.readFileSync(process.argv[1], "utf8").trim() || "[]";
    let existing = [];
    try {
      const parsed = JSON.parse(existingRaw);
      existing = Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      existing = [];
    }
    const wf = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
    const id = String(wf.id || "").trim();
    const name = String(wf.name || "").trim();
    const existsById = id && existing.some((item) => String(item.id || "").trim() === id);
    const existsByName = name && existing.some((item) => String(item.name || "").trim() === name);
    const status = (existsById || existsByName) ? "EXISTS" : "MISSING";
    console.log(status + "\t" + id + "\t" + name);
  ' "$EXISTING_JSON" "$wf_file")"

  STATUS="$(printf '%s' "$META" | cut -f1)"
  WF_ID="$(printf '%s' "$META" | cut -f2)"
  WF_NAME="$(printf '%s' "$META" | cut -f3)"

  if [ "$STATUS" = "EXISTS" ] && [ "$FORCE" -ne 1 ]; then
    echo "[n8n-bootstrap] SKIP existing workflow ${WF_ID:-unknown} (${WF_NAME}) — preserving customizations"
    SKIPPED=$((SKIPPED + 1))
    continue
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[n8n-bootstrap] DRY-RUN would import ${WF_ID:-unknown} (${WF_NAME}) from ${wf_file}"
    IMPORTED=$((IMPORTED + 1))
    continue
  fi

  echo "[n8n-bootstrap] STAGE (inactive) ${WF_ID:-unknown} (${WF_NAME})"
  cp "$wf_file" "$STAGE_DIR/$(basename "$wf_file")"
  IMPORTED=$((IMPORTED + 1))
done

if [ "$DRY_RUN" -eq 0 ] && [ "$IMPORTED" -gt 0 ]; then
  n8n import:workflow --separate --input="$STAGE_DIR" --activeState=false
fi

echo "[n8n-bootstrap] Complete: total=${TOTAL}, imported=${IMPORTED}, skipped=${SKIPPED}, force=${FORCE}"
