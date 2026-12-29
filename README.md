# Self-Hosted Instagram Content Migration System

A production-ready, low-footprint, self-hosted system that gradually migrates your own Instagram videos and captions from an old Instagram account to a new Instagram account—running continuously on your Netcup Ubuntu/Debian VPS via Docker Compose and Coolify with zero paid cloud storage or database subscriptions, full iPhone Safari manageability, and encrypted at-rest credentials.

---

## Administrator Quick-Start Guide (Desktop or iPhone)

1. **Deploy via Coolify or Docker Compose:**
   ```bash
   git clone https://github.com/Yagi91/instagram-migration.git
   cd instagram-migration
   cp .env.example .env
   ```
   Set strong random values for `INTERNAL_API_TOKEN`, `DASHBOARD_ADMIN_PASSWORD`, `DASHBOARD_SESSION_SECRET`, `CREDENTIALS_ENCRYPTION_KEY`, and `N8N_ENCRYPTION_KEY`. Keep `PUBLISHING_PROVIDER=manual` and `AUTO_PUBLISH_ENABLED=false` for safe initial setup.
   ```bash
   docker compose up -d --build
   docker compose ps
   ```
   *(All 8 bundled n8n workflows are auto-imported idempotently and inactive on first boot via `scripts/bootstrap_n8n_workflows.sh`.)*

2. **Open the Mobile-First Setup Wizard (`/setup`):**
   - Sign in at your Coolify HTTPS URL (recommended for iPhone) or `http://localhost:8000` (SSH tunnel).
   - Complete the guided **9-Step First-Time Setup Wizard**:
     1. Confirm Administrator security & `.env` settings.
     2. Configure your source Instagram username/profile URL + run **Incremental Lazy Discovery** OR upload an official Instagram Data Export `.zip`.
     3. Set your destination Instagram account.
     4. Choose & connect your publishing provider (`upload_post` for automated publishing without registering your own Meta Developer App, `official_api`, `webhook`, or `manual` for Personal accounts).
     5. Add Telegram notifications (encrypted at rest) & send a test alert.
     6. Configure schedule interval (12h / 24h / 72h / custom), preferred time, timezone (`Africa/Douala`), and queue order.
     7. Verify SQLite WAL, FFmpeg/FFprobe, VPS disk space, and provider connectivity.
     8. Preview your first video thumbnail & caption and run **Dry-Run Validation** (publishes nothing).
     9. Complete setup with explicit approval.

3. **Run the Single-Video Live Acceptance Test:**
   - Follow [`docs/LIVE_ACCEPTANCE_TEST.md`](docs/LIVE_ACCEPTANCE_TEST.md) to migrate **exactly one** authorized video and confirm it live on Instagram before enabling recurring scheduling.

4. **Bind 2 n8n Credentials & Activate:**
   - Follow [`docs/N8N_SETUP.md`](docs/N8N_SETUP.md) to create `Worker Internal API Auth` + `Telegram Migration Bot` in n8n, activate monitoring/backup workflows (`04`–`08`), and finally activate `01 - Scheduled Instagram Migration`.

---

## Architecture

```text
n8n Scheduler (n8nio/n8n:3.7.6, idempotent workflow bootstrap, Africa/Douala)
  │  HTTP Request Node over private Docker network (X-API-Token)
  ▼
Internal FastAPI Worker (Python 3.12, Uvicorn, non-root UID 1000)
  ├── SQLite Migration Queue (WAL mode, Alembic 0001→0002, atomic single-job lock)
  ├── Encrypted Credential Vault (Fernet AES-128-CBC + HMAC in SQLite & /data/credentials/)
  ├── Source Content Discovery (Official Data Export ZIP/Folder + Incremental Lazy Instaloader)
  ├── Local Media Storage (/data/database, /data/imports, /data/media/{pending,processed,failed,thumbnails}, /data/backups)
  ├── FFprobe Inspection, Conditional FFmpeg Conversion & JPEG Thumbnail Generation
  ├── Optional Standard Outbound HTTP/HTTPS Proxy (disabled by default; zero IP rotation)
  ├── Pluggable Publishing Adapters:
  │     ├── upload_post   (Third-Party Meta-Approved API — automated, no own Meta Dev App, mobile OAuth)
  │     ├── official_api  (Meta Graph API v27.0 streaming resumable upload to rupload.facebook.com)
  │     ├── webhook       (Hardened HTTPS bridge: SHA-256 digest, DNS-rebinding defense, status polling & signed callbacks)
  │     ├── manual        (Semi-Automated fallback — free forever, supports Personal IG accounts)
  │     └── mock          (Deterministic local testing adapter)
  ├── Action Required Center (Auto-Pause on Auth/Challenge/Restriction + Verified Resume)
  ├── Telegram Bot Notifications (with direct mobile deep links) & Authorized Admin Commands
  └── Mobile-First 7-Section Dashboard + 9-Step Setup Wizard (Light/Dark theme, iPhone Safari friendly)
```

---

## Repository Structure

```text
instagram-migration/
├── app/
│   ├── adapters/
│   │   ├── acquisition/        # InstagramExportAdapter & incremental/lazy Instaloader adapter
│   │   └── publishing/         # Base interface + catalog, upload_post, official_api, webhook, manual, mock
│   ├── api/                    # FastAPI REST endpoints, Pydantic validation, auth dependencies
│   ├── core/                   # Settings, Fernet crypto, SSRF/DNS-rebinding network guard, security, exceptions
│   ├── dashboard/              # 7-section mobile-first HTML/CSS/JS UI + 9-step Setup Wizard
│   ├── database/               # SQLAlchemy 2.x + SQLite WAL session manager
│   ├── models/                 # MigrationRecord, SystemState, AccountConnection, InterventionIssue, WebhookCallbackNonce, ActivityLog, WorkerTask
│   ├── notifications/          # Telegram Bot API notifier (mobile deep links) & authorized command handler
│   ├── schemas/                # Pydantic v2 request/response schemas
│   ├── services/               # StorageService, MediaProcessor, QueueService, MigrationEngine
│   └── main.py                 # FastAPI application factory, security headers & crash recovery
├── migrations/                 # Alembic migrations (0001_initial → 0002_phase3_accounts_issues)
├── n8n/workflows/              # 8 secret-free workflows with deterministic IDs (inactive by default)
├── scripts/                    # Worker entrypoint, idempotent n8n bootstrap & entrypoint, SQLite backup/restore
├── tests/                      # Automated pytest suite (export, media, security, Phase 3 operational tests)
├── docs/                       # Audit, Coolify deployment, n8n setup, publishing alternatives, Instagrapi analysis, live acceptance runbook
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt
├── .github/workflows/ci.yml
└── .env.example
```

---

## Publishing Providers (Honest Capabilities)

| Provider | Own Meta App Required? | Personal Account? | Automated? | Subscription / Cost |
| --- | --- | --- | --- | --- |
| **`upload_post`** | **No** | No (Business/Creator required by Meta) | **Yes** (direct upload + status polling + mobile OAuth reconnect) | Free tier: 10 uploads/mo; paid from ~\$16/mo |
| **`official_api`** | **Yes** (free Meta App) | No (Business/Creator required by Meta) | **Yes** (streaming resumable upload to `rupload.facebook.com`) | \$0 |
| **`webhook`** | **No** (via bridge) | No (Meta API rule) | **Yes** (status polling or signed replay-protected callback) | Depends on external bridge |
| **`manual`** *(default)* | **No** | **Yes** | Semi-automated (prepares video/caption + Telegram alert + 1-tap copy) | \$0 forever |
| **`unofficial_private_api`** (`instagrapi`) | — | — | **Intentionally Unsupported** (high VPS IP checkpoint/ban risk; violates Meta ToS) | — |

See full details in [`docs/PUBLISHING_ALTERNATIVES.md`](docs/PUBLISHING_ALTERNATIVES.md), [`docs/INSTAGRAPI_ANALYSIS.md`](docs/INSTAGRAPI_ANALYSIS.md), and [`docs/REQUIREMENTS_AUDIT.md`](docs/REQUIREMENTS_AUDIT.md).

---

## Mobile Dashboard Navigation (iPhone & Desktop)

- **Overview (`/`):** Uncluttered progress bar, provider automation mode banner, Action Required alerts, next scheduled slot, ETA, Pause/Resume/Run Next/Dry Run, and Next Video preview.
- **Accounts (`/accounts`):** Source username/URL setup, accessibility check, incremental lazy discovery, Destination provider credentials (encrypted at rest, never shown raw), Test Connection, Mobile OAuth Reconnect, Disconnect, and live Provider Readiness Matrix.
- **Migration Queue (`/queue`):** Status filter pills, search, **video thumbnails**, in-browser video preview, 1-tap **Copy Caption**, Edit Destination Caption, Manual Order, Approve, Reconcile, Retry, and Skip.
- **Action Required (`/action-required`):** Dedicated intervention center listing expired auth, Instagram verification prompts, source restrictions, uncertain publications, invalid media, low disk, and proxy errors with recommended fixes and 1-tap mobile actions.
- **Schedule (`/schedule`):** 12h / 24h / 48h / 72h / custom intervals, preferred time, timezone (`Africa/Douala`), queue ordering, live `/api/schedule/due` preview, and explicit Automatic Publishing switch.
- **Activity (`/activity`):** System diagnostics (SQLite WAL, FFmpeg/FFprobe, VPS disk), CSV export, SQLite backup, retention cleanup, and filterable activity logs.
- **Settings (`/settings`):** Encrypted Telegram notification setup + test, optional standard Outbound HTTP/HTTPS Proxy + test, Dashboard vs Docker `.env` configuration scope map, and Setup Wizard launcher.

---

## Local Development & Automated Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pip check

# Run full automated test suite (uses mocked publishers & local FFmpeg fixtures — publishes nothing)
pytest -v

# Start local dev worker
export APP_ENV=development
export DATA_DIR=$(pwd)/data
alembic upgrade head
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload
```

---

## Documentation Index

- [Requirements Audit (Honest Baseline vs Phase 3)](docs/REQUIREMENTS_AUDIT.md)
- [Coolify & Netcup VPS Deployment Guide](docs/COOLIFY_DEPLOYMENT.md)
- [n8n Idempotent Bootstrap & Credential Setup](docs/N8N_SETUP.md)
- [Live Single-Video Acceptance Test Runbook](docs/LIVE_ACCEPTANCE_TEST.md)
- [Publishing Alternatives Without Meta Developer Registration](docs/PUBLISHING_ALTERNATIVES.md)
- [Instagrapi Risk & Maintenance Analysis](docs/INSTAGRAPI_ANALYSIS.md)
