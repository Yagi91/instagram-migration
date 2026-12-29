# n8n Workflow Setup & Credential Guide

All 8 ready-to-import workflow JSON files live in [`n8n/workflows/`](../n8n/workflows/). None of them embed secrets or passwords. All workflows ship with `"active": false` so nothing executes automatically until you verify credentials and run a Dry Run.

## 1. Create Required n8n Credentials

Open n8n (`http://localhost:5678` via SSH tunnel or your Coolify HTTPS URL) and complete initial owner setup, then go to **Credentials → Add Credential**:

### A. Worker Internal API Auth (`Header Auth`)
- **Credential Type:** `Header Auth` (`httpHeaderAuth`)
- **Credential Name:** `Worker Internal API Auth`
- **Name (Header):** `X-API-Token`
- **Value:** Your exact `INTERNAL_API_TOKEN` value from `.env` / Coolify.

### B. Telegram Migration Bot (`Telegram API`)
- **Credential Type:** `Telegram API` (`telegramApi`)
- **Credential Name:** `Telegram Migration Bot`
- **Access Token:** Your `TELEGRAM_BOT_TOKEN` from `@BotFather`.

*(For workflows `05`, `06`, and `08` that send Telegram messages directly from n8n, also make sure `TELEGRAM_CHAT_ID` is passed to the `n8n` container environment or replace `={{ $env.TELEGRAM_CHAT_ID }}` in the Telegram node with your numeric chat ID.)*

## 2. Import the 8 Workflows

In n8n, click **Workflows → Add Workflow → ⋯ → Import from File** for each file in `n8n/workflows/`:

| File | Purpose | Default Trigger |
| --- | --- | --- |
| `01_scheduled_migration.json` | Checks live Dashboard schedule (`/api/schedule/due`) and runs 1 video with async polling when due | 15-minute heartbeat (governed live by Dashboard interval, publish time, & timezone) |
| `02_manual_migration.json` | On-demand Run Next Migration with async polling | Manual Trigger |
| `03_dry_run_validation.json` | Validates next video with FFprobe **without** publishing | Manual Trigger |
| `04_daily_migration_report.json` | Sends daily progress + disk space summary to Telegram | Daily 20:00 `Africa/Douala` |
| `05_failed_execution_notification.json` | Error Workflow alerting Telegram on any failed n8n run | Error Trigger |
| `06_worker_health_monitoring.json` | Polls `http://worker:8000/health` and alerts on outage/low disk | Every 15 minutes |
| `07_database_backup.json` | Runs verified SQLite online backup + 7-day media retention cleanup | Daily 03:00 `Africa/Douala` |
| `08_migration_completion_notification.json` | Checks `/api/statistics` and sends completion notice when queue hits 0 | Daily 21:00 `Africa/Douala` |

## 3. Bind Credentials & Error Workflow

After importing each workflow:
1. Open every HTTP Request node and select **Worker Internal API Auth**.
2. Open every Telegram node (in workflows `05`, `06`, `08`) and select **Telegram Migration Bot**.
3. Open **Workflow Settings** on workflows `01`, `04`, `06`, `07`, and `08` and set **Error Workflow** → `05 - Failed Execution Notification`.
4. Confirm **Timezone** is set to `Africa/Douala` (or your preferred IANA timezone).

## 4. Customizing Publishing Schedule (Live via Dashboard)

Because `01_scheduled_migration.json` checks `GET http://worker:8000/api/schedule/due` every 15 minutes, **all schedule changes made in the Dashboard take effect automatically without editing n8n**:

- **Every 24 hours (default):** Dashboard → **Schedule & Order** → Interval `24`, Preferred Publish Time `10:00`, Timezone `Africa/Douala`.
- **Every 12 hours:** Change Interval to `12` in the Dashboard (publishes at e.g. `10:00` and `22:00` in your chosen timezone).
- **Custom interval / publish time / timezone:** Update directly in the Dashboard; `/api/schedule/due` immediately recalculates the next slot and only returns `is_due: true` when the window arrives and the worker is idle & unpaused.

## 5. Safe Activation Order

1. Run `03 - Dry-Run Validation` manually and verify `outcome: "dry_run_ok"`.
2. Activate monitoring & backup workflows first: `05`, `06`, `07`, `04`, `08`.
3. Test `02 - Manual Run Next Migration` once (`PUBLISHING_PROVIDER=manual` or `mock` first).
4. Only after verifying everything end-to-end, set `AUTO_PUBLISH_ENABLED=true` (when using `official_api`) and activate `01 - Scheduled Instagram Migration`.
