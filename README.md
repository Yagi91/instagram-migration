# Self-Hosted Instagram Content Migration System

A production-ready, low-footprint, self-hosted system that gradually migrates your own Instagram videos and captions from an old Instagram account to a new Instagram account—running continuously on your Ubuntu/Debian VPS via Docker Compose and Coolify with zero paid cloud storage or database subscriptions.

---

## Administrator Quick-Start Guide

1. **Clone & configure environment:**
   ```bash
   git clone https://github.com/Yagi91/instagram-migration.git
   cd instagram-migration
   cp .env.example .env
   ```
   Edit `.env` and set strong random values for `INTERNAL_API_TOKEN`, `DASHBOARD_ADMIN_PASSWORD`, `DASHBOARD_SESSION_SECRET`, and `N8N_ENCRYPTION_KEY`, plus your Telegram bot token/chat ID. Leave `PUBLISHING_PROVIDER=manual` and `AUTO_PUBLISH_ENABLED=false` for safe initial verification.

2. **Start the stack locally or on your VPS:**
   ```bash
   docker compose up -d --build
   docker compose ps
   ```

3. **Open the Dashboard & n8n (via SSH tunnel or Coolify HTTPS):**
   - Dashboard: `http://localhost:8000` (sign in with `DASHBOARD_ADMIN_USERNAME` / `DASHBOARD_ADMIN_PASSWORD`)
   - n8n: `http://localhost:5678`

4. **Import your Instagram data export:**
   - Download your official Instagram account data (JSON format) from Meta Accounts Center.
   - Upload the `.zip` archive in the Dashboard (**Import Content → Upload ZIP**) or copy it into `/data/imports/` and trigger **Run Server Import**.

5. **Run a Dry Run (publishes nothing):**
   - Click **Dry Run** in the dashboard (or run workflow `03_dry_run_validation.json` in n8n) to verify FFprobe validation on your first queued video.

6. **Import n8n workflows & start gradual migration:**
   - Import the 8 workflows in `n8n/workflows/` following [docs/N8N_SETUP.md](docs/N8N_SETUP.md).
   - Enable `05`, `06`, `07`, `04`, and `08` for monitoring and backups, then activate `01_scheduled_migration.json` when ready.

---

## Architecture

```text
n8n Scheduler (n8nio/n8n:3.7.6, Africa/Douala)
  │  HTTP Request Node over private Docker network (X-API-Token)
  ▼
Internal FastAPI Worker (Python 3.12, Uvicorn, non-root UID 1000)
  ├── SQLite Migration Queue (WAL mode, Alembic migrations, atomic single-job lock)
  ├── Local Media Storage (/data/database, /data/imports, /data/media, /data/backups)
  ├── FFprobe Inspection & Conditional FFmpeg Conversion (quality-preserving)
  ├── Pluggable Publishing Adapter (Official Graph API | Manual Approval | Mock)
  ├── Publication Verification & Crash Recovery (NEEDS_REVIEW on uncertain state)
  ├── Telegram Bot Notifications & Authorized Admin Commands
  └── Lightweight Responsive Dashboard (Mobile + Desktop, Light/Dark theme)
```

- **Separation of concerns:** Python FastAPI worker owns all business logic, queue locking, FFmpeg processing, credential isolation, and crash recovery. n8n owns scheduling, workflow orchestration, execution history, and alerting.
- **No Execute Command in n8n:** `n8n-nodes-base.executeCommand` is explicitly excluded; n8n communicates with `http://worker:8000` strictly over the private `migration_internal` bridge network.
- **Zero external buckets or paid DBs:** All persistent data stays inside local Docker volumes on your VPS.

---

## Repository Structure

```text
instagram-migration/
├── app/
│   ├── adapters/
│   │   ├── acquisition/        # Export ZIP/folder importer & optional Instaloader adapter
│   │   └── publishing/         # Provider-independent interface, Official Graph API, Manual, Mock
│   ├── api/                    # FastAPI routes, Pydantic validation, auth dependencies
│   ├── core/                   # Settings validation, exceptions, secret-redacting logging, auth
│   ├── dashboard/              # Server-rendered responsive HTML/CSS/JS admin UI
│   ├── database/               # SQLAlchemy 2.x + SQLite WAL session manager
│   ├── models/                 # MigrationRecord, SystemState, ActivityLog, WorkerTask
│   ├── notifications/          # Telegram Bot API notifier & authorized command handler
│   ├── schemas/                # Pydantic v2 request/response schemas
│   ├── services/               # StorageService, MediaProcessor, QueueService, MigrationEngine
│   └── main.py                 # FastAPI application factory & crash-recovery lifespan
├── migrations/                 # Alembic migration environment & initial schema
├── n8n/workflows/              # 8 importable secret-free n8n workflow JSON files
├── scripts/                    # Container entrypoint, SQLite online backup & restore scripts
├── tests/                      # Comprehensive pytest automated test suite
├── docs/                       # Coolify deployment, n8n setup, Instagrapi risk analysis
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── alembic.ini
├── pyproject.toml
├── .env.example
├── .gitignore
├── .dockerignore
└── README.md
```

---

## Installation & Local Development

### Prerequisites (Local Dev without Docker)
- Python 3.12+
- `ffmpeg` and `ffprobe` on `PATH`
- `sqlite3` CLI (for backup/restore shell scripts)

### Run Locally
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env
# Set APP_ENV=development and DATA_DIR=./data in .env for local testing
export APP_ENV=development
export DATA_DIR=$(pwd)/data
alembic upgrade head
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload
```

### Run Automated Tests & CI
```bash
pytest -v
```
All tests run against isolated temporary `/data` directories, real local FFmpeg-generated MP4/MKV clips, and mocked HTTP/publishing adapters—zero real Instagram credentials required and zero real content published. GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) automatically runs `pip check`, Alembic migration checks, n8n workflow validation, Docker Compose validation, `pytest`, and a Docker build check on every push.

---

## Environment Variable Configuration

All settings are documented in [`.env.example`](.env.example) and validated by Pydantic at startup (in `APP_ENV=production`, placeholder secrets and untrusted Meta endpoints are rejected immediately):

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `production` | `development`, `testing`, or `production` |
| `TZ` / `GENERIC_TIMEZONE` | `Africa/Douala` | Default timezone for worker and n8n |
| `INTERNAL_API_TOKEN` | *(required)* | Shared token between n8n HTTP Request credentials and worker `/api/*` |
| `DASHBOARD_ADMIN_USERNAME` / `PASSWORD` | `admin` / *(required)* | Dashboard administrator login (supports plain secret or `scrypt$...` hash) |
| `DASHBOARD_SESSION_SECRET` | *(required)* | HMAC secret signing revocable HttpOnly dashboard cookies + CSRF tokens |
| `DASHBOARD_COOKIE_SECURE` | `true` | Set `true` behind Coolify HTTPS; `false` only over `localhost` SSH tunnel |
| `DASHBOARD_LOGIN_MAX_ATTEMPTS` | `5` | Sliding-window brute-force protection limit (default window: 15 min) |
| `PUBLISHING_PROVIDER` | `manual` | `manual`, `official_api`, `webhook`, or `mock` |
| `AUTO_PUBLISH_ENABLED` | `false` | Safety switch—disabled by default so setup/tests never publish automatically |
| `DESTINATION_INSTAGRAM_ACCOUNT_ID` | *(empty)* | Destination IG Business Account ID (for `official_api`) |
| `INSTAGRAM_ACCESS_TOKEN` | *(empty)* | Meta Graph API access token (isolated inside worker container only) |
| `INSTAGRAM_UPLOAD_MODE` | `resumable` | `resumable` (streamed direct VPS upload via `rupload.facebook.com`, no S3) or `video_url` |
| `PUBLISHING_WEBHOOK_URL` / `SECRET` | *(empty)* | Optional HTTPS webhook bridge endpoint & HMAC-SHA256 signing secret (`webhook` mode) |
| `PUBLISHING_INTERVAL_HOURS` | `24` | `12`, `24`, or custom hours between posts (evaluated live via `/api/schedule/due`) |
| `MIGRATION_ORDERING` | `oldest_first` | `oldest_first`, `newest_first`, or `manual` |
| `CAPTION_TRANSFORM_ENABLED` | `false` | Optional prefix/suffix/hashtag stripping (off by default) |
| `MIN_FREE_DISK_SPACE_MB` | `2048` | Suspends imports/downloads if free VPS disk drops below threshold |
| `PUBLISHED_MEDIA_RETENTION_DAYS` | `7` | Days to retain staged media **after** confirmed publication |
| `MAX_INFRA_RETRIES` | `3` | Bounded exponential backoff retries for transient network/5xx errors |
| `INSTALOADER_ENABLED` | `false` | Optional Method B adapter for authorized public video acquisition |
| `TELEGRAM_BOT_TOKEN` / `CHAT_ID` | *(empty)* | Telegram notifications |
| `TELEGRAM_AUTHORIZED_ADMIN_IDS` | *(empty)* | Comma-separated numeric Telegram user IDs allowed to issue bot commands |

---

## Coolify Deployment

See the full Netcup VPS + Coolify deployment guide in [docs/COOLIFY_DEPLOYMENT.md](docs/COOLIFY_DEPLOYMENT.md).

Summary:
1. Create a **Docker Compose** resource in Coolify pointing to `https://github.com/Yagi91/instagram-migration.git`.
2. Add your secrets and account variables in Coolify's **Environment Variables** tab (set `DASHBOARD_TRUST_PROXY_HEADERS=true` when behind Coolify's Traefik reverse proxy so login rate limiting tracks real client IPs).
3. Access securely via Coolify HTTPS reverse proxy (recommended for mobile) **or** keep ports bound to `127.0.0.1` and connect via SSH tunnel (no custom domain needed).

---

## Importing Source Content

### Method A: Official Instagram Data Export (Recommended)
1. In Instagram / Meta Accounts Center → **Your information and permissions → Download your information** → select **Posts & Reels** in **JSON** format.
2. Upload the `.zip` archive via the Dashboard (**Import Content → Upload ZIP**) or copy the ZIP/extracted folder into `/data/imports/` and click **Run Server Import** (or `POST /api/import`).
3. The importer automatically:
   - Extracts only eligible video files (`.mp4`, `.mov`, `.m4v`, `.mkv`, `.webm`, `.avi`).
   - Fixes Meta's Latin-1-encoded UTF-8 mojibake so emojis and accented characters in captions are preserved verbatim.
   - Preserves original publication timestamps, shortcodes, and URLs.
   - Deduplicates by `(source_account, source_shortcode)` **and** `media_sha256` content hash.
   - Keeps the original archive intact inside `/data/imports/`.

### Method B: Authorized Public Acquisition (Optional Instaloader)
- Set `INSTALOADER_ENABLED=true` and `SOURCE_INSTAGRAM_USERNAME=<handle>` only for accounts you own or have permission to migrate.
- Acquires video posts and Reels in read-only mode without ever modifying, liking, or deleting anything on the source account.
- If Instagram rate-limits or challenges access, acquisition immediately suspends the workflow and alerts Telegram—never attempts to bypass restrictions.

---

## Configuring Publishing Providers

Publishing is decoupled behind `app/adapters/publishing/base.py`:

1. **Official Instagram Content Publishing API (`PUBLISHING_PROVIDER=official_api`):**
   - Requires an Instagram **Business** account connected to a Meta Developer App with `instagram_basic` / `instagram_content_publish` permissions.
   - Streams video bytes in 1 MiB chunks directly from disk to `https://rupload.facebook.com` (never loads full video files into RAM) and validates every Graph/upload URL against strict trusted Meta HTTPS hosts before attaching credentials.
   - Polls container processing status until `FINISHED`, calls `media_publish`, and verifies the live post permalink before marking `PUBLISHED`.
2. **Manual Publishing & Approval (`PUBLISHING_PROVIDER=manual` — Default Fallback):**
   - Requires zero Meta Developer registration and works on any Instagram account type.
   - Validates each video, stages it into `AWAITING_APPROVAL`, sends a Telegram notification with caption snippet, and lets you preview and mark it published once posted natively.
3. **HTTPS Webhook Bridge (`PUBLISHING_PROVIDER=webhook`):**
   - Streams validated videos to a signed HTTPS bridge (e.g., Buffer/Metricool/Make/Zapier webhook) so you can use a Meta-approved partner without registering your own Meta Developer App.
4. **Mock Adapter (`PUBLISHING_PROVIDER=mock`):**
   - Used for local testing and CI/pytest verification; publishes nothing externally.

For a full, honest evaluation of publishing alternatives without Meta Developer registration and why unofficial Private APIs are excluded from the core stack, see [docs/PUBLISHING_ALTERNATIVES.md](docs/PUBLISHING_ALTERNATIVES.md) and [docs/INSTAGRAPI_ANALYSIS.md](docs/INSTAGRAPI_ANALYSIS.md).

---

## Telegram Bot Setup

1. Message `@BotFather` on Telegram → `/newbot` → copy the Bot Token into `TELEGRAM_BOT_TOKEN`.
2. Send a message to your new bot, then retrieve your numeric user/chat ID (e.g. via `@userinfobot` or `https://api.telegram.org/bot<TOKEN>/getUpdates`).
3. Set `TELEGRAM_CHAT_ID` and `TELEGRAM_AUTHORIZED_ADMIN_IDS` (comma-separated numeric user IDs).
4. Optional interactive admin commands (`/status`, `/pause`, `/resume`, `/run_next`, `/last_error`): register the webhook at `https://<your-worker-domain>/api/telegram/webhook` with `secret_token=<TELEGRAM_WEBHOOK_SECRET>`. Unauthorized Telegram user IDs are strictly rejected, and credentials/tokens are scrubbed from all outgoing messages.

---

## Configuring n8n

See [docs/N8N_SETUP.md](docs/N8N_SETUP.md) for importing all 8 workflows, creating the `Worker Internal API Auth` (`X-API-Token`) and `Telegram Migration Bot` credentials, and safely activating scheduled runs.

---

## Using the Dashboard

Sign in on desktop or mobile to:
- View real-time progress bar, discovered/published/remaining/failed/needs-review counts, worker status, next scheduled slot, estimated completion date, available VPS disk space, provider badge, and activity log.
- Filter/search the queue by status, shortcode, or caption.
- **Pause / Resume**, **Run Next**, **Dry Run**, **Import Content**, **Export CSV**.
- **Preview Video** in-browser, **Edit Destination Caption** (original caption always stays intact in SQLite), set **Manual Order**, **Approve**, **Retry**, **Skip**, or **Reconcile** uncertain publications.
- Switch between Light and Dark themes (persisted per browser).

---

## Starting, Pausing, Resuming & Handling Verification

- **Starting migration:** Verify a Dry Run passes first, then set `AUTO_PUBLISH_ENABLED=true` (in `.env` or Dashboard → **Schedule & Order**) and activate `01_scheduled_migration.json` in n8n.
- **Pausing & resuming:** Click **Pause** / **Resume** in the Dashboard, send `/pause` / `/resume` in Telegram, or call `POST /api/migration/pause` / `POST /api/migration/resume`.
- **Instagram verification / security challenges / expired tokens / rate limits:** The worker **never retries** security challenges or account restrictions. It immediately pauses all publishing, preserves the current record, logs a sanitized error, and sends a Telegram **Action Required** alert. Resolve the issue manually in Instagram (or refresh `INSTAGRAM_ACCESS_TOKEN`), then click **Resume** in the Dashboard.
- **Reconciling uncertain publications (`NEEDS_REVIEW`):** If the worker crashes mid-upload/verification or receives an ambiguous timeout during `media_publish`, the record is marked `NEEDS_REVIEW` instead of auto-retrying (preventing duplicates). Check your destination Instagram profile manually, then click **Reconcile** in the Dashboard to either **Mark Published**, **Requeue**, or **Skip**.

---

## Worker HTTP API & OpenAPI Docs

Interactive OpenAPI documentation is automatically served at `/docs` and `/openapi.json` (remember to keep the worker behind HTTPS/SSH tunnel). Key endpoints:

- `GET /health` *(unauthenticated healthcheck)*
- `GET /api/status`, `GET /api/statistics`, `GET /api/logs`, `GET /api/export`
- `GET /api/migrations`, `GET /api/migrations/{id}`, `GET /api/media/{id}`
- `POST /api/import`, `POST /api/import/upload`
- `POST /api/migrations/next` *(supports `?async_mode=true` + `GET /api/jobs/{task_id}` polling)*
- `POST /api/migrations/{id}/approve`, `retry`, `skip`, `reconcile`
- `PATCH /api/migrations/{id}/caption`, `order`, `PATCH /api/settings/schedule`
- `POST /api/migration/pause`, `resume`, `dry-run`
- `POST /api/maintenance/backup`, `cleanup`, `POST /api/reports/daily`

---

## Database Backup & Restoration

### Automated Daily Backups
Workflow `07_database_backup.json` triggers `POST /api/maintenance/backup` daily at 03:00 `Africa/Douala`, storing integrity-checked snapshots under `/data/backups/`.

### Manual CLI Backup & Restore
```bash
# Create verified online WAL-safe backup
docker exec instagram-migration-worker /app/scripts/backup_db.sh

# List available backups
docker exec instagram-migration-worker ls -lh /data/backups/

# Restore from a specific backup (automatically takes a pre-restore snapshot first)
docker exec instagram-migration-worker /app/scripts/restore_db.sh /data/backups/migration_backup_YYYYMMDDTHHMMSSZ.sqlite
```

---

## Troubleshooting

- **Worker fails to start in production:** Check container logs (`docker compose logs worker`) — Pydantic rejects placeholder values (`replace-with-...`, `change-me`) when `APP_ENV=production`.
- **Dashboard login loop over HTTP:** If testing over plain HTTP via SSH tunnel (`http://localhost:8000`), set `DASHBOARD_COOKIE_SECURE=false`. Keep `true` when behind Coolify HTTPS.
- **n8n cannot reach worker:** Confirm both containers are on `migration_internal`, worker status is `healthy`, and the `Worker Internal API Auth` credential sends header `X-API-Token` matching `INTERNAL_API_TOKEN`.
- **Large video fails Official Graph API upload:** Verify `INSTAGRAM_UPLOAD_MODE=resumable`, confirm destination account is an Instagram Business account, and inspect `/api/logs` for Meta error codes.

---

## Updating Dependencies

1. Check latest compatible releases on PyPI and `n8nio/n8n` stable Docker tags.
2. Update pinned versions in `requirements.txt` and `docker-compose.yml`.
3. Run `pytest -v` and `alembic upgrade head` locally before rebuilding on Coolify:
   ```bash
   docker compose build --pull
   docker compose up -d
   ```

---

## Known Limitations

- **Official Instagram Content Publishing API account requirement:** Automated publishing via Meta's official API requires a **Business** (professional) Instagram account and a valid access token; personal accounts must use `PUBLISHING_PROVIDER=manual`.
- **Instagram music library tracks:** Videos published via the official API cannot attach Instagram's in-app music library; audio must already be embedded in the video file.
- **Meta resumable upload edge cases:** Some Meta Graph API versions occasionally return `ProcessingFailedError` on very large (>35–50 MB) Reels uploads; the worker records these safely without duplicate publishing and supports manual fallback.
- **Instaloader on VPS IPs:** Instagram aggressively throttles anonymous requests from datacenter IPs; official Instagram Data Export (Method A) is strongly preferred for bulk migration.

---

## Expected Resource Consumption

Designed for a small Netcup VPS (e.g., 2 vCPU / 2–4 GB RAM):

| Service | Idle RAM | Peak RAM | CPU Limit |
| --- | --- | --- | --- |
| `worker` (FastAPI + SQLite) | ~65–95 MB | ~350–600 MB (during rare FFmpeg transcode) | 1.5 vCPU cap |
| `n8n` (Community Edition 3.7.6) | ~180–260 MB | ~450–650 MB | 1.0 vCPU cap |
| **Total Stack** | **~250–360 MB** | **~0.8–1.2 GB** | Lightweight |
