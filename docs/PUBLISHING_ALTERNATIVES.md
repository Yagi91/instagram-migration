# Instagram Publishing Providers & Alternatives (Honest 2026 Evaluation)

This document compares all four categories of Instagram video publishing, clearly separating what works automatically, what requires your own Meta Developer App, what requires a third-party service, and what is unsupported.

## 1. Provider Comparison Matrix

| Category | Built-In Provider | Own Meta Dev App Required? | Supports Personal IG Account? | External Subscription? | Automation Level | Status in This App |
| --- | --- | --- | --- | --- | --- | --- |
| **Third-Party Authorized Publishing** | **`upload_post`** (Upload-Post API) | **No** (uses Upload-Post's Meta-approved OAuth app) | **No** (Business or Creator required by Meta) | Free tier: **10 uploads/month** (no card); paid plans from ~\$16/mo for daily migration | **Fully automated** (direct VPS streaming upload + status polling + mobile OAuth reconnect) | **Implemented & Tested** (`app/adapters/publishing/upload_post.py`) |
| **Official Supported Publishing** | **`official_api`** (Meta Graph API v27.0) | **Yes** (free Meta Developer App) | **No** (Business or Creator required by Meta) | **None (\$0)** — Meta Graph API has no API fee | **Fully automated** (1 MiB streaming upload to `rupload.facebook.com` + permalink verification) | **Implemented & Tested** (`app/adapters/publishing/official_api.py`) |
| **Third-Party Authorized Bridge** | **`webhook`** (Verified HTTPS Bridge) | **No** (depends on receiving bridge such as Make, Zapier, Buffer/Metricool bridge) | **No** (Meta API rule for any partner bridge) | Depends on external bridge/SaaS | **Fully automated** (HMAC-signed + SHA-256 digest + status polling or replay-protected signed callback) | **Implemented & Tested** (`app/adapters/publishing/webhook_adapter.py`) |
| **Manual Publishing (Fallback)** | **`manual`** (Default) | **No** | **Yes** (Personal, Creator, & Business) | **None (\$0 forever)** | **Semi-automated** (auto-schedules, validates via FFmpeg, notifies Telegram, 1-tap copy caption, manual native IG upload + Approve) | **Implemented & Tested** (`app/adapters/publishing/manual_approval.py`) |
| **Testing Only** | **`mock`** | No | N/A | None | Simulated locally (never touches Instagram) | **Implemented & Tested** (`app/adapters/publishing/mock_adapter.py`) |
| **Unofficial Private API** | *Not enabled* (`instagrapi` / `aiograpi`) | No | Technically yes (high ban risk) | None (often requires residential proxies) | Fragile / violates Meta ToS | **Intentionally Unsupported** (see `INSTAGRAPI_ANALYSIS.md`) |

---

## 2. Why Automated Publishing Cannot Target a Personal Account

Meta discontinued programmatic publishing for Personal Instagram accounts (Basic Display API deprecated in December 2024). In 2026:
- **Every compliant automated Instagram publishing method**—whether Meta's Official API directly (`official_api`) or a Meta-approved partner (`upload_post`, Buffer, Metricool, Make, Zapier)—requires converting your destination Instagram account to a free **Professional (Business or Creator)** profile in Instagram app settings (takes ~30 seconds, reversible at any time).
- If you must keep the destination account strictly as a **Personal** account, **`manual`** (semi-automated) is the only ToS-compliant, zero-ban-risk option.

---

## 3. Recommended Provider Choice by Situation

1. **You want automated publishing WITHOUT registering your own Meta Developer App:**
   - Convert the destination Instagram account to a free **Creator** or **Business** account.
   - Select **`upload_post`** in **Dashboard → Accounts** (or Setup Wizard Step 4).
   - Connect Instagram via Upload-Post's Meta-approved mobile OAuth screen (can be reconnected anytime directly from your iPhone via the **Reconnect Account** button).
   - **Throughput note:** Upload-Post's free tier includes **10 uploads/month** (e.g., set schedule interval to `72` hours for gradual free migration, or upgrade to a paid plan ~\$16/mo for 1 video every 24h/12h).
2. **You want \$0/month unlimited daily automated publishing (up to 100/day) with zero third-party SaaS:**
   - Convert the destination Instagram account to a free **Business** account and register a free Meta Developer App.
   - Select **`official_api`** in **Dashboard → Accounts**. Streams directly from your Netcup VPS to `https://rupload.facebook.com`.
3. **You must keep a Personal Instagram account or want zero external accounts/subscriptions:**
   - Keep **`manual`** (default). The system still automates discovery, deduplication, FFmpeg validation, scheduling, mobile video/caption staging, Telegram reminders, and history tracking.
