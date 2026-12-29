# n8n Workflow Initialization & Credential Setup Guide

All 8 bundled workflow JSON files live in [`n8n/workflows/`](../n8n/workflows/) with stable deterministic IDs (`IgMigWf01Sched01` through `IgMigWf08Compl08`). None embed secrets or credentials, and all ship `"active": false`.

## 1. Automatic Idempotent Workflow Bootstrap (Zero Manual 8-File Import)

When deployed via `docker-compose.yml` (local Docker Compose or Coolify), the `n8n` container runs [`scripts/n8n_entrypoint.sh`](../scripts/n8n_entrypoint.sh) → [`scripts/bootstrap_n8n_workflows.sh`](../scripts/bootstrap_n8n_workflows.sh) before starting n8n:

- **First startup:** Automatically imports all 8 workflows in a single batched CLI pass (`n8n import:workflow --separate --activeState=false`). Every workflow starts **inactive** so nothing publishes before you finish setup.
- **Subsequent restarts / Coolify redeployments:** Exports existing workflow IDs and names first, skips any workflow that already exists, creates **zero duplicates**, and **never overwrites** your edits.
- **Opt-out:** Set `N8N_AUTO_BOOTSTRAP_WORKFLOWS=false` in `.env` / Coolify to disable startup initialization.
- **Explicit Reset (only when approved):** Run manually inside the container:
  ```bash
  docker exec -it instagram-migration-n8n sh /opt/bootstrap_n8n_workflows.sh --workflows-dir /opt/workflows --force
  ```

## 2. Minimal Manual Post-Deploy Steps (2 Credentials Only)

Because n8n credentials are encrypted per instance using `N8N_ENCRYPTION_KEY` and must never be committed to Git, you only need to create **2 credentials** once in the n8n UI:

1. **Worker Internal API Auth (`Header Auth`):**
   - **Credential Type:** `Header Auth`
   - **Name:** `Worker Internal API Auth`
   - **Header Name:** `X-API-Token`
   - **Header Value:** Your exact `INTERNAL_API_TOKEN` from Coolify / `.env`
2. **Telegram Migration Bot (`Telegram API`):** *(optional — needed for n8n workflows `05`, `06`, `08`)*
   - **Credential Type:** `Telegram API`
   - **Name:** `Telegram Migration Bot`
   - **Access Token:** Your `TELEGRAM_BOT_TOKEN` from `@BotFather`

Then open each imported workflow in n8n and select the newly created credential on its HTTP Request / Telegram nodes (and set Workflow Settings → Error Workflow → `05 - Failed Execution Notification` on workflows `01`, `04`, `06`, `07`, `08`).

## 3. Bundled Workflows

| ID | File | Purpose | Default State |
| --- | --- | --- | --- |
| `IgMigWf01Sched01` | `01_scheduled_migration.json` | 15-min heartbeat checking live Dashboard schedule (`GET /api/schedule/due`), triggering async `POST /api/migrations/next` when due | Inactive |
| `IgMigWf02Manul02` | `02_manual_migration.json` | Manual one-off Run Next Migration with async job polling | Inactive |
| `IgMigWf03Dryrn03` | `03_dry_run_validation.json` | Dry-Run validation (FFprobe check without publishing) | Inactive |
| `IgMigWf04Daily04` | `04_daily_migration_report.json` | Daily 20:00 `Africa/Douala` Telegram progress & disk summary | Inactive |
| `IgMigWf05Error05` | `05_failed_execution_notification.json` | Error Trigger alerting Telegram on any failed workflow run | Inactive |
| `IgMigWf06HlthM06` | `06_worker_health_monitoring.json` | 15-min health probe (`GET http://worker:8000/health`) | Inactive |
| `IgMigWf07Bckup07` | `07_database_backup.json` | Daily 03:00 SQLite verified backup + 7-day media retention cleanup | Inactive |
| `IgMigWf08Compl08` | `08_migration_completion_notification.json` | Daily check notifying Telegram once remaining videos hit 0 | Inactive |

## 4. Safe Activation Order

1. Complete the Dashboard **Setup Wizard (`/setup`)** and run the **[Live Single-Video Acceptance Test](LIVE_ACCEPTANCE_TEST.md)**.
2. Activate monitoring & backup workflows first: `05`, `06`, `07`, `04`, `08`.
3. Only after verifying your first live video on Instagram and enabling automatic publishing in Dashboard → **Schedule**, activate **`01 - Scheduled Instagram Migration`**.
