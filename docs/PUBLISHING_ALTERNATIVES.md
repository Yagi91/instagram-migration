# Instagram Publishing Alternatives Without Meta Developer Registration

This document evaluates publishing options for administrators who cannot—or prefer not to—register a Meta Developer App and obtain Instagram Content Publishing API credentials.

## Summary Comparison

| Option | Own Meta Dev App Required? | Account Type Required | Automated? | ToS & Account Safety | Honest Limitations |
| --- | --- | --- | --- | --- | --- |
| **1. Manual Publishing & Approval (`PUBLISHING_PROVIDER=manual`, default)** | **No** | Personal, Creator, or Business | Semi-automated (prepares video, caption & schedule; human posts) | **100% safe** | Requires opening Instagram manually to upload each staged video and clicking Approve in the dashboard. |
| **2. Meta Business Suite (Native Free Scheduler)** | **No** | Professional (Business or Creator) | Manual batch scheduling (no public API) | **100% safe** (official Meta tool) | No automation API; you upload validated videos from your VPS/dashboard into Meta Business Suite Planner manually (up to 75 days ahead). |
| **3. Webhook Bridge (`PUBLISHING_PROVIDER=webhook`) → Pre-Approved SaaS (Buffer, Metricool, Publer, Make/Zapier)** | **No** (uses vendor's approved Meta App) | Professional (Business or Creator) | Automated (via bridge) | **Safe** (uses official API via Meta partner) | Destination account **still** must be Business/Creator; free plans impose queue/post limits (e.g., Buffer Free: 10 queued slots per channel); media leaves your VPS to the bridge/vendor; webhooks/API access on some tools require paid plans. |
| **4. Self-Hosted Open-Source Schedulers (Postiz, Mixpost)** | **Yes — STILL required** | Business / Creator | Automated once approved | Safe if using official API | Despite being open-source and self-hosted, **every** self-hosted scheduler still requires you to create your own Meta Developer App for Instagram. Also requires 2–4 GB RAM + Postgres/MySQL + Redis. |
| **5. Unofficial Private APIs (`instagrapi`, `aiograpi`) & Browser Automation (Playwright)** | **No** | Any | Automated (fragile) | **High risk / violates Meta ToS** | Frequent security checkpoints, CAPTCHAs, action blocks, and account bans—especially from VPS datacenter IPs (Netcup/Hetzner/AWS). Intentionally **not** supported in core. See [INSTAGRAPI_ANALYSIS.md](INSTAGRAPI_ANALYSIS.md). |

---

## Key Takeaway (Honest Reality in 2026)

There is **no zero-risk, fully unattended, self-hosted way to publish to a Personal Instagram account without Meta Developer registration**:
- Meta restricts programmatic publishing to **Professional (Business/Creator) accounts** via the official Instagram Content Publishing API.
- Any compliant third-party service (Buffer, Metricool, Publer, Make, Zapier) avoids *your* Meta Developer registration only by routing through *their* Meta Developer App—which still requires converting your destination Instagram account to a Business/Creator profile and accepting their free-tier caps or subscription cost.
- Unofficial private API libraries (`instagrapi`) and headless browsers bypass Meta Developer registration at the cost of violating Meta's Terms of Use and exposing a newly created destination account to immediate checkpoints or suspension.

---

## Supported Built-In Paths in This System

### Path 1: Manual Publishing & Approval Fallback (`PUBLISHING_PROVIDER=manual` — Default)
- **Best for:** Personal destination accounts, zero-cost operation, and initial validation.
- **How it works:**
  1. On each scheduled slot (driven by your Dashboard schedule + n8n heartbeat), the worker validates the next video via FFprobe/FFmpeg and moves it to `AWAITING_APPROVAL`.
  2. The worker sends a **Telegram Ready for Manual Approval** notification with the video shortcode, caption snippet, and dashboard link (`DASHBOARD_PUBLIC_URL`).
  3. On your phone or computer, open the Dashboard, preview/download the prepared video, copy the exact preserved caption, post it natively in the Instagram app, and click **Approve** (recording the destination URL).
  4. The worker records `PUBLISHED`, tracks progress, and cleans up staged media after 7 days.

### Path 2: Generic HTTPS Webhook Bridge (`PUBLISHING_PROVIDER=webhook`)
- **Best for:** Connecting this self-hosted queue/FFmpeg engine to an external pre-approved Meta partner or custom automation bridge without registering your own Meta Developer App.
- **How it works:**
  1. Set `PUBLISHING_PROVIDER=webhook`, `PUBLISHING_WEBHOOK_URL=https://...`, and `PUBLISHING_WEBHOOK_SECRET=<strong-random-secret>`.
  2. On each scheduled slot, the worker streams the validated MP4 directly as `multipart/form-data` (`video`, `caption`, `metadata`) with an HMAC-SHA256 `X-Migration-Signature: sha256=<hex>` header and `X-Migration-Idempotency-Key`.
  3. The receiving bridge returns `{"post_id": "...", "post_url": "..."}` (or `{"status": "awaiting_approval"}` if staging for review).
  4. In production, `PUBLISHING_WEBHOOK_URL` is strictly validated to require `https://` and reject loopback/private/link-local IPs to prevent SSRF.

### Path 3: Official Instagram Content Publishing API (`PUBLISHING_PROVIDER=official_api`)
- **Best for:** Fully automated, zero-subscription VPS publishing to your own Instagram **Business** account once you register a free Meta Developer App.
- Uses **streaming resumable uploads** directly from your VPS to `https://rupload.facebook.com` (strictly host-validated before sending `INSTAGRAM_ACCESS_TOKEN`), requiring no external cloud storage buckets.
