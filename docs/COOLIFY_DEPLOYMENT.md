# Coolify Deployment Guide (Netcup Ubuntu/Debian VPS)

This guide deploys the complete Instagram Content Migration System on your existing Netcup VPS using **Coolify** and **Docker Compose**—with zero paid databases, zero S3/GCS buckets, automatic idempotent n8n workflow initialization, encrypted at-rest credentials, and full iPhone/mobile management.

## 1. Security & Persistence Architecture

- **Private Docker Network (`migration_internal`):** `n8n` talks to FastAPI exclusively over `http://worker:8000`.
- **100% Local Persistence:** SQLite WAL database, encrypted credentials (`/data/credentials/destination_credentials.enc`), video thumbnails, staged videos, imports, logs, and backups stay in the persistent `migration_data` Docker volume. n8n data stays in `n8n_data`. Both survive container restarts, VPS reboots, and Coolify redeployments.
- **No Docker Socket Mounting:** Neither container mounts `/var/run/docker.sock`; both enforce `no-new-privileges:true` and strict CPU/RAM limits (1.5 GiB total max across both containers).
- **Two Secure Access Options (No Custom Domain Required for Option B):**
  - **Option A — Coolify HTTPS Reverse Proxy (Recommended for iPhone Safari):** Attach a custom domain or Coolify `sslip.io` HTTPS hostname with automatic Let's Encrypt TLS to `worker` (port `8000`) and optionally `n8n` (port `5678`). Set `DASHBOARD_COOKIE_SECURE=true`, `DASHBOARD_TRUST_PROXY_HEADERS=true`, and `DASHBOARD_PUBLIC_URL=https://ig-migrate.yourdomain.com` so Telegram alerts include direct 1-tap links to `/action-required`.
  - **Option B — Private SSH Tunnel (Zero Public Ports):** Leave `WORKER_BIND_HOST=127.0.0.1` and `N8N_BIND_HOST=127.0.0.1`, set `DASHBOARD_COOKIE_SECURE=false`, and connect from desktop or iPhone (e.g., Termius):
    ```bash
    ssh -L 8000:127.0.0.1:8000 -L 5678:127.0.0.1:5678 user@your-netcup-vps-ip
    ```

## 2. Step-by-Step Coolify Setup

1. **Create Resource in Coolify:**
   - **Projects → + New Resource → Git Repository** → `https://github.com/Yagi91/instagram-migration.git`
   - **Build Pack:** `Docker Compose` · **Compose File:** `/docker-compose.yml`
2. **Generate Required Secrets:**
   ```bash
   python3 -c "import secrets; print('INTERNAL_API_TOKEN=' + secrets.token_hex(32)); print('DASHBOARD_SESSION_SECRET=' + secrets.token_hex(32)); print('CREDENTIALS_ENCRYPTION_KEY=' + __import__('base64').urlsafe_b64encode(secrets.token_bytes(32)).decode()); print('N8N_ENCRYPTION_KEY=' + secrets.token_hex(24))"
   ```
3. **Set Required Coolify Environment Variables:**
   *(Accounts, publishing provider credentials, schedule, outbound proxy, and Telegram can all be configured live in the mobile Dashboard Setup Wizard after deployment—you only need security/runtime vars in Coolify!)*
   - `APP_ENV=production`
   - `TZ=Africa/Douala`
   - `GENERIC_TIMEZONE=Africa/Douala`
   - `INTERNAL_API_TOKEN=<generated>`
   - `DASHBOARD_ADMIN_USERNAME=admin`
   - `DASHBOARD_ADMIN_PASSWORD=<strong-password-or-scrypt-hash>`
   - `DASHBOARD_SESSION_SECRET=<generated>`
   - `CREDENTIALS_ENCRYPTION_KEY=<generated>` *(optional; derived from session secret if omitted)*
   - `DASHBOARD_COOKIE_SECURE=true` *(or `false` for localhost SSH tunnel)*
   - `DASHBOARD_TRUST_PROXY_HEADERS=true` *(when behind Coolify Traefik)*
   - `DASHBOARD_PUBLIC_URL=https://ig-migrate.yourdomain.com`
   - `N8N_ENCRYPTION_KEY=<generated>`
   - `N8N_AUTO_BOOTSTRAP_WORKFLOWS=true`
   - `PUBLISHING_PROVIDER=manual` *(safe default; switch anytime inside Dashboard → Accounts)*
   - `AUTO_PUBLISH_ENABLED=false` *(keep `false` until after Live Acceptance Test)*
4. **Deploy:**
   - Click **Deploy**. Coolify builds the `worker` image (`python:3.12.16-slim-bookworm`), automatically runs Alembic migrations (`0001` → `0002`), and starts `n8n:3.7.6` which idempotently auto-imports all 8 bundled workflows (inactive by default).
   - Confirm both services report **Healthy** (`GET /health` returns `"status": "ok"`).
5. **Finish Setup from Your iPhone or Desktop:**
   - Open your Dashboard URL, sign in, and follow the **9-Step First-Time Setup Wizard (`/setup`)**.
   - In n8n, create the 2 credentials documented in [`docs/N8N_SETUP.md`](N8N_SETUP.md).
   - Complete the single-video **[Live Acceptance Test](LIVE_ACCEPTANCE_TEST.md)** before activating recurring scheduling.

## 3. Uploading Large Instagram Data Export Archives

- Small/medium archives: upload directly inside **Setup Wizard Step 2** or **Migration Queue → Import ZIP**.
- Multi-gigabyte exports: copy straight into the persistent volume via SSH:
  ```bash
  scp instagram-export.zip user@your-vps:/tmp/
  ssh user@your-vps "docker cp /tmp/instagram-export.zip instagram-migration-worker:/data/imports/ && rm -f /tmp/instagram-export.zip"
  ```
  Then select the staged file in **Accounts → Upload Export ZIP → Import Selected Path**.
