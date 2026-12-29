# Instagrapi Investigation & Risk Analysis (Unofficial Private API Publishing)

> **Architectural Decision:** The core migration architecture does **not** depend on `instagrapi` or any unofficial private API library. Publishing is isolated behind `app/adapters/publishing/base.py` (`PublishingAdapter`), with **Upload-Post** (`upload_post` — automated without own Meta Dev App), **Official Instagram Content Publishing API** (`official_api`), **Verified HTTPS Webhook Bridge** (`webhook`), **Manual Publishing & Approval** (`manual`), and **Mock** (`mock`) implemented and tested. `unofficial_private_api` is explicitly shown as **UNSUPPORTED** in the dashboard provider matrix.

## 1. Verified Maintenance & Ecosystem Status (2026)

- **Latest PyPI Release Audited:** `instagrapi==3.2.26` (MIT-licensed Python wrapper around Instagram's reverse-engineered mobile Private API).
- **Runtime Dependencies:** Requires Python 3.11+, Pillow 13+, `curl_cffi`, `pycryptodomex`, and `pydantic`. Video/Reels uploads additionally pull in media dependencies that bloat container images and memory usage on low-RAM VPS instances.
- **Maintenance & Enforcement Signals:** The maintainers increasingly focus on commercial API infrastructure (`HikerAPI`) and async fork `aiograpi`. Meta restricted the original `@instagrapi` Telegram support group, underscoring active platform enforcement against unofficial mobile API clients.
- **Explicit Author Warning on PyPI:** `instagrapi`'s own PyPI documentation warns that *"Private API automation is fragile in production because account trust, proxies, device state, challenges, and rate limits can change independently"* and advises using official APIs for account-owned workflows.

## 2. Why It Is Intentionally Not Enabled Here

1. **Datacenter / VPS IP Blocking:** Standard VPS subnets (including Netcup, Hetzner, DigitalOcean, and AWS) are aggressively flagged by Instagram's private mobile endpoints. Uploading Reels to a newly created ("cold") destination account from a VPS IP triggers immediate `ChallengeRequired`, CAPTCHAs, `FeedbackRequired` blocks, or account suspension.
2. **No Anti-Detection / Evasion Allowed:** Reliable private-API operation typically relies on rotating residential proxies, forged Android device fingerprints, and challenge-solving workarounds—mechanisms that violate Meta Terms of Use and are explicitly excluded from this system's security and compliance design.
3. **Credential Blast Radius:** Unofficial private APIs require raw Instagram passwords and full session cookies rather than revocable scoped OAuth grants.
4. **Better Compliant Alternatives Exist:**
   - Need automation **without your own Meta Developer App**? Use **`upload_post`** (third-party Meta-approved OAuth API) with a free Business/Creator account.
   - Need **\$0/month** automation with zero third-party SaaS? Use **`official_api`** with your own free Meta Developer App.
   - Need **Personal account** support with zero suspension risk? Use **`manual`** (semi-automated approval workflow).
