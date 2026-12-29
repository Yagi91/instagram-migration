# Instagrapi Investigation & Risk Analysis (Unofficial Publishing Option)

> **Architectural Decision:** The core migration architecture does **not** depend on `instagrapi` or any unofficial private API library. Publishing is isolated behind `app/adapters/publishing/base.py` (`PublishingAdapter`), with **Official Instagram Content Publishing API** (`official_api`), **Manual Publishing & Approval** (`manual`), and **Mock** (`mock`) implemented out of the box.

## 1. Maintenance & Ecosystem Status (2026)

- **Repository:** `subzeroid/instagrapi` (MIT-licensed Python wrapper around Instagram's reverse-engineered mobile Private API).
- **Maintenance pattern:** The repository remains public and receives periodic updates, increasingly alongside its maintainers' commercial SaaS (`HikerAPI`) and async sibling (`aiograpi`). Notably, the original `@instagrapi` Telegram support group was restricted by Meta and replaced by `@aiograpi_support`, underscoring active enforcement by Meta against unofficial Private API ecosystems.
- **Explicit PyPI warning:** The library's own PyPI project listing notes that *"Private API automation is fragile in production because account trust, proxies, device state, challenges, and rate limits can change independently."*

## 2. Python 3.12 Compatibility

- `instagrapi` runs on Python 3.12, though video/Reels uploads via `clip_upload()` require extra native/Python dependencies (`moviepy`, `Pillow`, `pydantic` version constraints that periodically lag behind `pydantic` 2.14+ / `FastAPI` updates).
- Installing `instagrapi` inside the worker container increases image size and RAM usage and risks dependency conflicts with FastAPI/Pydantic v2.

## 3. Authentication & Device Requirements

Using `instagrapi` requires:
1. Full Instagram **username and password** (plus 2FA TOTP seed or interactive SMS/email code handling).
2. Persistent **emulated mobile device profile & session JSON** (`dump_settings` / `load_settings`) stored securely on disk—losing device consistency frequently triggers immediate security checkpoints.
3. **IP reputation sensitivity:** Datacenter / VPS IP ranges (including standard Netcup, Hetzner, DigitalOcean, and AWS subnets) are heavily flagged by Instagram's anti-automation heuristics. Running private API uploads from a VPS IP without residential trust often leads to `ChallengeRequired`, `FeedbackRequired`, `LoginRequired`, or temporary/permanent account suspension.

## 4. Documented Restrictions & Operational Risks

| Risk Area | Impact |
| --- | --- |
| **Meta Terms of Use** | Accessing private mobile endpoints via automated third-party clients violates Instagram's Terms of Use and Automated Data Collection policy. |
| **Checkpoints & Challenges** | Frequent `ChallengeRequired`, `SelectContactPointRecoveryForm`, CAPTCHA, and selfie/ID verification prompts—especially on newly created destination accounts ("cold" accounts have the lowest trust score). |
| **Rate Limits & Action Blocks** | `FeedbackRequired` / `PleaseWaitFewMinutes` blocks can freeze posting for 24–72 hours or permanently disable a new destination account. |
| **Silent API Breakage** | Instagram regularly changes private mobile GraphQL/Bloks endpoints, request signatures, and header formats without notice. |
| **Credential Exposure Risk** | Storing raw account passwords and full session cookies on a VPS carries higher blast radius than scoped OAuth tokens. |

## 5. Recommended Migration Strategy

1. **Preferred (Automated & Compliant):** Convert the destination Instagram account to a **Professional (Business) account** and use `PUBLISHING_PROVIDER=official_api` with Meta's official **Instagram Content Publishing API** (supports direct binary resumable uploads from your VPS via `rupload.facebook.com`, up to 100 API-published posts per rolling 24 hours).
2. **Preferred (Personal Account / Zero Risk):** Use `PUBLISHING_PROVIDER=manual`. The worker validates each video via FFprobe/FFmpeg, tracks queue order and captions, stages one video per schedule slot into `AWAITING_APPROVAL`, lets you preview/copy the caption on mobile, and records confirmation once you publish it natively in the Instagram app.
3. **If you ever build a custom adapter:** Because `PublishingAdapter` is decoupled (`app/adapters/publishing/base.py`), any future adapter must honor the same safety contract: **never bypass CAPTCHAs or challenges**, map any checkpoint/block to `SecurityChallengeError` / `AccountRestrictionError` so the engine immediately pauses all jobs and alerts Telegram, and keep session files isolated inside `/data/credentials/` with `0600` permissions.
