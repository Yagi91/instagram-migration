# Live Single-Video Acceptance Test Runbook

> **Important Safety Rule:** Do **NOT** activate `01 - Scheduled Instagram Migration` or set `AUTO_PUBLISH_ENABLED=true` until this explicit, administrator-authorized single-video live acceptance test succeeds and you have visually confirmed the published Reel on your destination Instagram account.

This procedure verifies every production link—source content acquisition, FFprobe/FFmpeg validation, destination provider authentication, actual publication, independent publication verification, Telegram notification, SQLite recording, and duplicate prevention—using **exactly one** authorized video.

---

## Prerequisites

1. Stack deployed on your Netcup VPS via Coolify (`worker` and `n8n` both **Healthy**).
2. `AUTO_PUBLISH_ENABLED=false` (default) and n8n workflow `01 - Scheduled Instagram Migration` is **Inactive**.
3. You are signed into the mobile/desktop Dashboard at `https://ig-migrate.yourdomain.com` (or via SSH tunnel `http://localhost:8000`).
4. Telegram notifications configured in **Settings** (verified via **Send Test Alert**).

---

## Step-by-Step Procedure (Migrates Exactly 1 Video)

### Step 1: Complete Setup Wizard Steps 1–7
1. Open `/setup` on your phone or desktop.
2. **Step 2 (Source):** Configure your source account username/URL and run **Discover Videos Now (Lazy)**, OR upload your official Instagram Data Export `.zip`. Confirm at least 1 video appears in **Migration Queue**.
3. **Step 3 & 4 (Destination & Provider):**
   - For automated migration **without your own Meta Developer App**: select **Upload-Post (`upload_post`)**, enter your Upload-Post Profile Username + API Key, tap **Save Provider & Test**, and link your destination Business/Creator Instagram account via **Mobile OAuth Link** if not already linked.
   - For **Official Meta API (`official_api`)**: enter your Destination IG Business Account ID + Graph API Access Token, and tap **Save Provider & Test**.
   - For **Personal Instagram accounts (`manual`)**: select **Manual Publishing & Approval** (semi-automated fallback).
4. **Step 7 (Diagnostics):** Verify `SQLite WAL = OK`, `FFmpeg & FFprobe = OK`, `VPS Free Disk = OK`, and `Destination Auth = CONNECTED`.

### Step 2: Run Dry-Run Validation (Publishes Nothing)
1. Open **Schedule** (or Setup Step 8) and tap **Dry Run Next**.
2. Confirm the toast returns `dry_run_ok` and the first video transitions cleanly with its thumbnail and preserved original caption visible in **Migration Queue**.
3. Verify on Instagram that **nothing** was posted.

### Step 3: Authorize Exactly ONE Real Video Migration
1. Confirm `AUTO_PUBLISH_ENABLED` is still **false** so n8n cannot trigger additional videos.
2. Pick the exact test video's `#id` in **Migration Queue** (optionally set its `Manual Order = 1` and ordering = `manual` if you want to pick a specific test clip).
3. Trigger a single explicitly authorized run using either:
   - **Option A (Dashboard — Manual Trigger):**
     - If using `manual` provider: tap **Run Next** on Overview → record enters `AWAITING_APPROVAL` → Telegram alerts you → preview video, tap **Copy Caption**, post natively in the Instagram app, tap **Approve**, and paste the live Reel URL.
     - If using `upload_post`, `official_api`, or `webhook`: execute one explicit single-item API trigger (or enable `force_publish: true` once for that single `migration_id` via n8n workflow `02 - Manual Run Next Migration` or `curl`):
       ```bash
       curl -sS -X POST "http://127.0.0.1:8000/api/migrations/next" \
         -H "X-API-Token: $INTERNAL_API_TOKEN" \
         -H "Content-Type: application/json" \
         -d '{"force_publish": true, "migration_id": 1}'
       ```
4. Wait for completion (for `upload_post` / `official_api`, the worker streams the MP4, polls status until confirmed published, and verifies the post).

### Step 4: Verify Real Publication & Duplicate Safety
Confirm ALL 6 checks before proceeding:
- [ ] Open the destination Instagram profile on your phone: the single test video is live with the exact expected caption, video quality, and audio.
- [ ] In **Migration Queue**, record `#1` shows status `PUBLISHED` with a valid clickable **Published Post ↗** link.
- [ ] You received a **Telegram Published** alert showing `Progress: 1 / N`.
- [ ] **Action Required** shows `0 Open` issues.
- [ ] **Duplicate Prevention Check:** Tap **Dry Run Next** again—verify it selects video `#2`, **never** video `#1`.
- [ ] **Persistence Check:** Restart the `worker` container in Coolify and confirm record `#1` remains `PUBLISHED` and your destination provider still shows `CONNECTED` without re-entering credentials.

### Step 5: Enable Gradual Recurring Migration
Only after all 6 checks pass:
1. Open **Schedule** → choose your cadence (e.g., `24` hours, `10:00`, `Africa/Douala`, or `72` hours if staying within Upload-Post's 10/month free tier) → check **Enable automatic publishing** → **Save Schedule**.
2. Open **Setup Wizard Step 9** → tap **Complete Setup**.
3. Open **n8n** → verify credentials (`Worker Internal API Auth` + `Telegram Migration Bot`) → activate monitoring/backup workflows (`04`, `05`, `06`, `07`, `08`) → finally activate **`01 - Scheduled Instagram Migration`**.
