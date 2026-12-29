# Coolify Deployment Guide (Netcup Ubuntu/Debian VPS)

This guide covers deploying the self-hosted Instagram Content Migration System on your Netcup VPS using **Coolify** and **Docker Compose**—with zero cloud storage buckets, zero paid database services, and strict network isolation.

## 1. Security Architecture on Coolify

- **Private Docker Network (`migration_internal`):** `n8n` communicates with the FastAPI worker exclusively over `http://worker:8000` inside the private bridge network.
- **SQLite & Media Stay Local:** All database files, imported archives, staged videos, credentials, logs, and backups persist inside the local `migration_data` Docker volume mounted at `/data`.
- **No Docker Socket Mounting:** Neither container mounts `/var/run/docker.sock`.
- **Two Secure Access Options (No Custom Domain Required for Option B):**
  - **Option A — HTTPS via Coolify Proxy (Recommended for mobile + desktop):** Assign a Coolify domain or nip.io/sslip.io HTTPS hostname with automatic Let's Encrypt TLS to the `worker` dashboard (port `8000`) and optionally `n8n` (port `5678`). Both require authentication (Dashboard Admin Login + n8n User Auth; internal `/api/*` endpoints require `INTERNAL_API_TOKEN`).
  - **Option B — Private SSH Tunnel (Zero public ports, no domain needed):** Keep `WORKER_BIND_HOST=127.0.0.1` and `N8N_BIND_HOST=127.0.0.1` and access both services through an encrypted SSH tunnel from desktop or mobile (e.g., Termius):
    ```bash
    ssh -L 8000:127.0.0.1:8000 -L 5678:127.0.0.1:5678 user@your-netcup-vps-ip
    ```
    Then open `http://localhost:8000` (Dashboard) and `http://localhost:5678` (n8n).

## 2. Step-by-Step Coolify Setup

1. **Create a new Resource in Coolify:**
   - Open your Coolify dashboard → **Projects** → select your project/environment → **+ New Resource**.
   - Choose **Public Repository** or **Private Repository (GitHub App)** and enter:
     `https://github.com/Yagi91/instagram-migration.git`
   - Select **Build Pack:** `Docker Compose`.
   - Keep **Docker Compose Location:** `/docker-compose.yml`.

2. **Generate Strong Secrets (on your VPS or locally):**
   ```bash
   # Run once to generate 3 unique 32-byte hex secrets:
   python3 -c "import secrets; print('INTERNAL_API_TOKEN=' + secrets.token_hex(32)); print('DASHBOARD_SESSION_SECRET=' + secrets.token_hex(32)); print('N8N_ENCRYPTION_KEY=' + secrets.token_hex(24))"
   ```

3. **Configure Environment Variables in Coolify:**
   Open the **Environment Variables** tab in Coolify and add (at minimum):
   - `APP_ENV=production`
   - `TZ=Africa/Douala`
   - `GENERIC_TIMEZONE=Africa/Douala`
   - `INTERNAL_API_TOKEN=<generated>`
   - `DASHBOARD_ADMIN_USERNAME=admin`
   - `DASHBOARD_ADMIN_PASSWORD=<strong-password>`
   - `DASHBOARD_SESSION_SECRET=<generated>`
   - `DASHBOARD_COOKIE_SECURE=true` *(set `false` ONLY if accessing via `http://localhost:8000` SSH tunnel)*
   - `DASHBOARD_TRUST_PROXY_HEADERS=true` *(enable when behind Coolify's Traefik proxy so login rate limiting tracks real client IPs)*
   - `DASHBOARD_PUBLIC_URL=https://ig-migrate.yourdomain.com` *(optional; included in Telegram manual-approval notifications)*
   - `N8N_ENCRYPTION_KEY=<generated>`
   - `SOURCE_INSTAGRAM_USERNAME=<old_handle>`
   - `DESTINATION_INSTAGRAM_USERNAME=<new_handle>`
   - `PUBLISHING_PROVIDER=manual` *(switch to `official_api` once Graph API token is verified)*
   - `AUTO_PUBLISH_ENABLED=false` *(keep `false` until after dry-run testing!)*
   - `TELEGRAM_BOT_TOKEN=<your_bot_token>`
   - `TELEGRAM_CHAT_ID=<your_chat_id>`
   - `TELEGRAM_AUTHORIZED_ADMIN_IDS=<your_numeric_telegram_user_id>`

4. **Configure Domains (if using Option A — Coolify HTTPS Proxy):**
   - For the `worker` service (port `8000`): set e.g. `https://ig-migrate.yourdomain.com` (or Coolify's auto-generated `sslip.io` HTTPS URL).
   - For the `n8n` service (port `5678`): set e.g. `https://n8n-migrate.yourdomain.com` and update `N8N_HOST`, `N8N_PROTOCOL=https`, and `WEBHOOK_URL=https://n8n-migrate.yourdomain.com/`.
   - **Important:** Never expose port `8000` directly to `0.0.0.0` without Coolify's HTTPS reverse proxy. Keep `WORKER_BIND_HOST=127.0.0.1` unless Coolify's proxy handles the container port internally over the Docker network (Coolify routes via internal container port `8000`, so you can even omit host port publishing in Coolify if desired).

5. **Deploy & Verify Health:**
   - Click **Deploy** in Coolify.
   - Confirm both `worker` and `n8n` show **Healthy** in Coolify container logs.
   - Verify `/health` returns `"status": "ok"`, `"database_journal_mode": "wal"`, `"ffmpeg_ok": true`.

6. **Uploading Large Instagram Export Archives to the VPS:**
   - Small/medium archives can be uploaded directly in the Dashboard → **Import Content** → **Upload ZIP**.
   - For multi-gigabyte Instagram exports, copy directly into the Docker volume via `scp` + `docker cp`:
     ```bash
     scp instagram-export.zip user@your-vps:/tmp/
     ssh user@your-vps "docker cp /tmp/instagram-export.zip instagram-migration-worker:/data/imports/ && rm -f /tmp/instagram-export.zip"
     ```
   - Then open the Dashboard → **Import Content** → **Run Server Import** to index all videos into SQLite.

## 3. VPS Backup Off-Site Sync (Recommended)

The daily n8n workflow (`07_database_backup.json`) writes verified SQLite snapshots to `/data/backups/`. You can optionally pull backups to your local computer over SSH:
```bash
docker cp instagram-migration-worker:/data/backups ./local-backups
```
