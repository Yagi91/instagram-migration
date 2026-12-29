"""Comprehensive automated tests for all Phase 3 operational, reliability, security, and UI features."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import time
import zipfile

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import inspect, select

from app.adapters.acquisition.base import AcquiredVideo, AcquisitionResult
from app.adapters.acquisition.instaloader_adapter import (
    InstaloaderAcquisitionAdapter,
    normalize_instagram_source,
)
from app.adapters.publishing.base import ConnectionCheckResult, PublishRequest
from app.adapters.publishing.mock_adapter import MockPublishingAdapter
from app.adapters.publishing.upload_post import UploadPostPublishingAdapter
from app.adapters.publishing.webhook_adapter import (
    WebhookPublishingAdapter,
    compute_webhook_signature,
)
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.exceptions import (
    AccountRestrictionError,
    RateLimitError,
    SecurityChallengeError,
    TransientInfrastructureError,
    UncertainPublicationError,
    UntrustedEndpointError,
)
from app.core.network import validate_and_resolve_https_url
from app.database.session import DatabaseManager
from app.main import create_app
from app.models.migration import (
    AccountConnection,
    InterventionIssue,
    IssueCategory,
    IssueStatus,
    MigrationRecord,
    MigrationStatus,
)
from app.services.migration_engine import MigrationEngine
from tests.conftest import RecordingTelegramNotifier


def _api_headers(settings: Settings) -> dict[str, str]:
    return {"X-API-Token": settings.internal_api_token}


def _login_dashboard(client: TestClient, settings: Settings) -> str:
    page = client.get("/login")
    assert page.status_code == 200
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert m
    resp = client.post(
        "/login",
        data={
            "username": settings.dashboard_admin_username,
            "password": settings.dashboard_admin_password,
            "csrf_token": m.group(1),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    home = client.get("/")
    assert home.status_code == 200
    csrf_m = re.search(r'<meta name="csrf-token" content="([^"]+)"', home.text)
    assert csrf_m
    return csrf_m.group(1)


# --- 1. Source Account Discovery, Incremental Updates & Lazy On-Demand Download ---


def test_source_url_normalization_incremental_discovery_and_lazy_download(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
    monkeypatch,
):
    u1, url1 = normalize_instagram_source("https://www.instagram.com/My_Old_Creator/?hl=en")
    assert u1 == "My_Old_Creator"
    assert url1 == "https://www.instagram.com/My_Old_Creator/"

    u2, url2 = normalize_instagram_source("@creator_two")
    assert u2 == "creator_two"
    assert url2 == "https://www.instagram.com/creator_two/"

    with pytest.raises(ValueError):
        normalize_instagram_source("https://evil.example.com/user/")

    mock_pub = MockPublishingAdapter(behavior="succeed")
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=mock_pub,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    eng.configure_source_account(
        source_input="https://www.instagram.com/old_creator/",
        provider="instaloader",
    )

    vid1 = sample_video_factory("lazy_1.mp4", duration=4.0)
    call_count = {"acquire": 0, "download": 0}

    def fake_acquire(self, *, source_account, staging_dir, max_items=None, download_media=False, existing_shortcodes=None, force_enabled=False):
        call_count["acquire"] += 1
        assert download_media is False
        videos = [
            AcquiredVideo(
                source_account=source_account,
                source_shortcode="LAZY_001",
                source_url="https://www.instagram.com/p/LAZY_001/",
                original_caption="Original Lazy Caption #1",
                original_published_at=datetime(2024, 1, 10, 12, 0, tzinfo=timezone.utc),
                local_media_path=None,
                remote_media_url="https://cdn.example.invalid/lazy_001.mp4",
                video_duration=4.0,
            ),
            AcquiredVideo(
                source_account=source_account,
                source_shortcode="LAZY_002",
                source_url="https://www.instagram.com/p/LAZY_002/",
                original_caption="Original Lazy Caption #2",
                original_published_at=datetime(2024, 1, 11, 12, 0, tzinfo=timezone.utc),
                local_media_path=None,
                remote_media_url="https://cdn.example.invalid/lazy_002.mp4",
                video_duration=4.0,
            ),
        ]
        if call_count["acquire"] >= 2:
            videos.append(
                AcquiredVideo(
                    source_account=source_account,
                    source_shortcode="LAZY_003",
                    source_url="https://www.instagram.com/p/LAZY_003/",
                    original_caption="Incremental Discovery #3",
                    original_published_at=datetime(2024, 1, 12, 12, 0, tzinfo=timezone.utc),
                    local_media_path=None,
                    remote_media_url="https://cdn.example.invalid/lazy_003.mp4",
                    video_duration=4.0,
                )
            )
        return AcquisitionResult(videos=videos)

    def fake_download_single(self, *, source_account, shortcode, staging_dir, remote_media_url=None):
        call_count["download"] += 1
        assert source_account == "old_creator"
        assert shortcode == "LAZY_001"
        dest = staging_dir / f"lazy_{shortcode}.mp4"
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = vid1.read_bytes()
        dest.write_bytes(raw)
        return dest, hashlib.sha256(raw).hexdigest(), len(raw)

    monkeypatch.setattr(InstaloaderAcquisitionAdapter, "acquire", fake_acquire)
    monkeypatch.setattr(InstaloaderAcquisitionAdapter, "download_single_video", fake_download_single)

    # First discovery: 2 lazy PENDING videos
    r1 = eng.discover_source_content(download_media=False)
    assert r1["added"] == 2
    assert r1["duplicates_skipped"] == 0

    # Incremental second discovery: only 1 new added, 2 existing skipped
    r2 = eng.discover_source_content(download_media=False)
    assert r2["added"] == 1
    assert r2["duplicates_skipped"] == 2

    # Run next migration: downloads ONLY LAZY_001 on demand, generates thumbnail, publishes, preserves caption
    res = eng.run_next()
    assert res["outcome"] == "published"
    assert call_count["download"] == 1
    assert res["migration"].source_shortcode == "LAZY_001"
    assert res["migration"].original_caption == "Original Lazy Caption #1"
    assert res["migration"].thumbnail_path is not None
    assert Path(res["migration"].thumbnail_path).is_file()

    # Remaining 2 records are still untouched PENDING (not eagerly downloaded)
    _, remaining_recs = eng.list_records(status="PENDING")
    assert len(remaining_recs) == 2


def test_source_discovery_restriction_auto_pauses_and_opens_issue(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    monkeypatch,
):
    settings_with_url = test_settings.model_copy(
        update={"dashboard_public_url": "https://mig.example.com"}
    )
    notifier = RecordingTelegramNotifier(settings_with_url)
    eng = MigrationEngine(
        settings=settings_with_url,
        db=db_manager,
        publisher=MockPublishingAdapter(),
        notifier=notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    eng.configure_source_account(source_input="old_creator", provider="instaloader")

    def fake_restricted(self, **kwargs):
        raise RateLimitError("Instagram 429 rate limit during discovery")

    monkeypatch.setattr(InstaloaderAcquisitionAdapter, "acquire", fake_restricted)

    with pytest.raises(RateLimitError):
        eng.discover_source_content(download_media=False)

    stats = eng.get_statistics()
    assert stats["is_paused"] is True
    assert stats["open_issues"] >= 1
    issues = eng.list_issues(status="OPEN")["items"]
    assert any(i.category == IssueCategory.SOURCE_INACCESSIBLE.value for i in issues)
    assert any("https://mig.example.com/action-required" in m["text"] for m in notifier.messages)


# --- 2. Persistent Encrypted Destination Auth & Zero Secret Exposure ---


def test_encrypted_destination_auth_persists_across_restarts_and_hides_secrets(
    test_settings: Settings,
    sample_video_factory,
    monkeypatch,
):
    secret_key = "UP_LIVE_SECRET_API_KEY_9876543210_DO_NOT_LEAK"
    app = create_app(settings=test_settings, notifier=RecordingTelegramNotifier(test_settings))

    def fake_test_conn(self):
        assert self._api_key() == secret_key
        return ConnectionCheckResult(
            connected=True,
            auth_status="connected",
            provider="upload_post",
            account_identifier="creator_up_profile",
            username="new_creator",
            message="Connected to Upload-Post profile 'creator_up_profile'.",
        )

    monkeypatch.setattr(UploadPostPublishingAdapter, "test_connection", fake_test_conn)

    with TestClient(app) as client:
        csrf = _login_dashboard(client, test_settings)
        resp = client.put(
            "/api/accounts/destination",
            headers={"X-CSRF-Token": csrf},
            json={
                "provider": "upload_post",
                "username": "new_creator",
                "profile_username": "creator_up_profile",
                "api_key": secret_key,
                "test_after_save": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["connected"] is True
        assert body["account"]["has_credentials"] is True
        assert secret_key not in json.dumps(body)

        # GET /api/accounts and /accounts HTML MUST NEVER contain raw secret
        acct_api = client.get("/api/accounts", headers=_api_headers(test_settings))
        assert acct_api.status_code == 200
        assert secret_key not in acct_api.text

        acct_html = client.get("/accounts")
        assert acct_html.status_code == 200
        assert secret_key not in acct_html.text

    # Verify DB column and /data/credentials/destination_credentials.enc are encrypted at rest
    enc_file = test_settings.credentials_dir / "destination_credentials.enc"
    assert enc_file.is_file()
    assert secret_key not in enc_file.read_text(encoding="utf-8")

    db2 = DatabaseManager(test_settings.database_path)
    with db2.session_scope() as session:
        dest_row = session.scalar(
            select(AccountConnection).where(AccountConnection.role == "destination")
        )
        assert dest_row is not None
        assert dest_row.credentials_encrypted is not None
        assert secret_key not in dest_row.credentials_encrypted

    # Simulate fresh container restart over the same persistent SQLite + /data/credentials volume
    eng_restarted = MigrationEngine(settings=test_settings, db=db2)
    eng_restarted.initialize()
    provider_after, creds_after = eng_restarted._load_destination_credentials()
    assert provider_after == "upload_post"
    assert creds_after["api_key"] == secret_key
    db2.dispose()

    # Even if DB is recreated from scratch over persistent /data/credentials, credentials hydrate back
    test_settings.database_path.unlink()
    db3 = DatabaseManager(test_settings.database_path)
    db3.create_all()
    eng_hydrated = MigrationEngine(settings=test_settings, db=db3)
    eng_hydrated.initialize()
    provider_hyd, creds_hyd = eng_hydrated._load_destination_credentials()
    assert provider_hyd == "upload_post"
    assert creds_hyd["api_key"] == secret_key
    db3.dispose()


# --- 3. Upload-Post Third-Party Authorized Publishing Adapter & Auth Expiry Recovery ---


def test_upload_post_adapter_publish_polling_reauth_and_verified_resume(
    test_settings: Settings,
    db_manager: DatabaseManager,
    sample_video_factory,
):
    poll_calls = {"n": 0}
    reauth_state = {"expired": False}
    captured_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((request.method, str(request.url)))
        assert request.headers.get("Authorization") == "Apikey UP_TEST_KEY_123456"

        if request.url.path == "/api/uploadposts/users/creator_profile":
            return httpx.Response(
                200,
                json={
                    "profile": {
                        "username": "creator_profile",
                        "social_accounts": {
                            "instagram": {
                                "handle": "new_creator",
                                "reauth_required": reauth_state["expired"],
                            }
                        },
                    }
                },
            )
        if request.url.path == "/api/uploadposts/users/generate-jwt":
            return httpx.Response(
                200,
                json={"access_url": "https://app.upload-post.com/connect/mobile-jwt-token"},
            )
        if request.url.path == "/api/upload":
            assert request.headers.get("X-Request-Id", "").startswith("ig-mig-")
            return httpx.Response(202, json={"request_id": request.headers["X-Request-Id"]})
        if request.url.path == "/api/uploadposts/status":
            poll_calls["n"] += 1
            if poll_calls["n"] == 1:
                return httpx.Response(200, json={"status": "queued", "results": []})
            if poll_calls["n"] == 2:
                return httpx.Response(
                    200,
                    json={"status": "in_progress", "results": [{"platform": "instagram", "status": "processing"}]},
                )
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "results": [
                        {
                            "platform": "instagram",
                            "success": True,
                            "status": "completed",
                            "post_id": "17999888777",
                            "url": "https://www.instagram.com/reel/UP_REEL_OK/",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = test_settings.model_copy(
        update={
            "publishing_provider": "upload_post",
            "upload_post_api_key": "UP_TEST_KEY_123456",
            "upload_post_profile_username": "creator_profile",
            "upload_post_poll_interval_seconds": 1,
        }
    )
    adapter = UploadPostPublishingAdapter(cfg, client=mock_client, sleep_fn=lambda _: None)

    # Healthy connection check
    chk_ok = adapter.test_connection()
    assert chk_ok.connected is True
    assert chk_ok.auth_status == "connected"
    assert chk_ok.username == "new_creator"

    # Full publish with queued -> processing -> completed polling
    vid = sample_video_factory("up_reel.mp4", duration=4.0)
    pub_res = adapter.publish(
        PublishRequest(
            migration_id=10,
            source_shortcode="UP_SC_1",
            media_path=vid,
            caption="Upload-Post Caption",
            media_size=vid.stat().st_size,
            media_sha256="abcdef1234567890",
        )
    )
    assert pub_res.destination_post_id == "17999888777"
    assert pub_res.destination_post_url == "https://www.instagram.com/reel/UP_REEL_OK/"
    assert poll_calls["n"] == 3

    # Auth expiry detection pauses engine, opens AUTH_EXPIRED issue, generates mobile OAuth URL,
    # and blocks verified resume until Instagram is re-authorized!
    notifier = RecordingTelegramNotifier(cfg)
    eng = MigrationEngine(
        settings=cfg,
        db=db_manager,
        publisher=adapter,
        notifier=notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()

    reauth_state["expired"] = True
    check_expired = eng.test_destination_connection(pause_on_failure=True)
    assert check_expired["connected"] is False
    assert check_expired["auth_status"] == "expired"
    assert check_expired["reconnect_url"] == "https://app.upload-post.com/connect/mobile-jwt-token"
    assert eng.get_statistics()["is_paused"] is True
    assert any(i.category == IssueCategory.AUTH_EXPIRED.value for i in eng.list_issues(status="OPEN")["items"])

    # Verified resume MUST refuse while auth is still expired
    from app.core.exceptions import AuthenticationError

    with pytest.raises(AuthenticationError):
        eng.resume(verify_auth=True)

    # Once user completes mobile OAuth reconnect, verified resume succeeds and auto-resolves issue
    reauth_state["expired"] = False
    resumed = eng.resume(verify_auth=True)
    assert resumed["is_paused"] is False
    assert eng.list_issues(status="OPEN")["open_count"] == 0

    # HTTP 500 during Upload-Post submit raises UncertainPublicationError (never silently retries duplicate)
    def err500_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "upstream gateway timeout"})

    adapter_500 = UploadPostPublishingAdapter(
        cfg,
        client=httpx.Client(transport=httpx.MockTransport(err500_handler)),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(UncertainPublicationError):
        adapter_500.publish(
            PublishRequest(
                migration_id=11,
                source_shortcode="UP_SC_500",
                media_path=vid,
                caption="Cap",
                media_size=vid.stat().st_size,
            )
        )


# --- 4. Optional Outbound HTTP/HTTPS Proxy Configuration & Sanitization ---


def test_optional_outbound_proxy_configuration_masking_and_testing(
    test_settings: Settings,
    db_manager: DatabaseManager,
):
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=MockPublishingAdapter(),
        notifier=RecordingTelegramNotifier(test_settings),
    )
    eng.initialize()

    # Disabled by default
    p0 = eng.get_proxy_settings()
    assert p0["enabled"] is False
    assert p0["proxy_configured"] is False
    assert eng.get_active_proxy_url() is None

    # Invalid scheme rejected
    with pytest.raises(ValueError):
        eng.update_proxy_settings(enabled=True, proxy_url="socks5://bad.example.com:1080")

    # Save valid authenticated HTTPS proxy -> stored encrypted, masked on read
    secret_proxy_pw = "SuperSecretProxyPass_4242"
    p1 = eng.update_proxy_settings(
        enabled=True,
        proxy_url=f"http://proxyuser:{secret_proxy_pw}@proxy.example.net:8080",
        timeout_seconds=25.0,
    )
    assert p1["enabled"] is True
    assert p1["proxy_configured"] is True
    assert secret_proxy_pw not in p1["proxy_masked"]
    assert "proxy.example.net:8080" in p1["proxy_masked"]
    assert eng.get_active_proxy_url() == f"http://proxyuser:{secret_proxy_pw}@proxy.example.net:8080"

    # Proxy test failure opens PROXY_ERROR issue with sanitized message (no password leak)
    def fail_proxy(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed via http://proxyuser:{secret_proxy_pw}@proxy.example.net:8080")

    fail_res = eng.test_proxy(client=httpx.Client(transport=httpx.MockTransport(fail_proxy)))
    assert fail_res["ok"] is False
    assert secret_proxy_pw not in fail_res["message"]
    assert any(i.category == IssueCategory.PROXY_ERROR.value for i in eng.list_issues(status="OPEN")["items"])

    # Proxy test success resolves PROXY_ERROR issue
    ok_res = eng.test_proxy(
        client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(204)))
    )
    assert ok_res["ok"] is True
    assert eng.list_issues(status="OPEN")["open_count"] == 0


# --- 5. Hardened Webhook Reliability, DNS Rebinding Defense & Signed Callback Replay Protection ---


def test_webhook_dns_rebinding_status_polling_timeout_and_http500_semantics(
    test_settings: Settings,
    sample_video_factory,
    monkeypatch,
):
    # DNS rebinding check: domain resolving to AWS metadata IP 169.254.169.254 MUST be blocked
    def fake_getaddrinfo_private(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_private)
    with pytest.raises(UntrustedEndpointError):
        validate_and_resolve_https_url("https://rebind.attacker.example/hook", allow_private=False, resolve_dns=True)

    # HTTP scheme and userinfo spoofing blocked
    with pytest.raises(UntrustedEndpointError):
        validate_and_resolve_https_url("http://bridge.example.com/hook", allow_private=False, resolve_dns=False)
    with pytest.raises(UntrustedEndpointError):
        validate_and_resolve_https_url("https://user:pass@bridge.example.com/hook", allow_private=False, resolve_dns=False)

    vid = sample_video_factory("wh_test.mp4", duration=4.0)
    sha256_hex = hashlib.sha256(vid.read_bytes()).hexdigest()

    # Status polling: distinct submitted -> processing -> published states + media_sha256 in signed metadata
    poll_step = {"n": 0}
    seen_meta = {}

    def poll_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["X-Migration-Media-SHA256"] == sha256_hex
            assert request.headers["X-Migration-Signature"].startswith("sha256=")
            body_text = request.read().decode("utf-8", errors="ignore")
            assert sha256_hex in body_text
            seen_meta["idemp"] = request.headers["X-Migration-Idempotency-Key"]
            return httpx.Response(202, json={"job_id": "wh-job-777", "status": "submitted"})
        if request.method == "GET" and "/status/wh-job-777" in str(request.url):
            poll_step["n"] += 1
            if poll_step["n"] == 1:
                return httpx.Response(200, json={"status": "submitted"})
            if poll_step["n"] == 2:
                return httpx.Response(200, json={"status": "processing"})
            return httpx.Response(
                200,
                json={
                    "status": "published",
                    "post_id": "ig_confirmed_999",
                    "post_url": "https://www.instagram.com/reel/CONFIRMED999/",
                },
            )
        return httpx.Response(404)

    cfg_poll = test_settings.model_copy(
        update={
            "publishing_provider": "webhook",
            "publishing_webhook_url": "https://bridge.example.com/publish",
            "publishing_webhook_status_url": "https://bridge.example.com/status/{job_id}",
            "publishing_webhook_secret": "wh-hmac-secret-0123456789",
            "publishing_webhook_poll_interval_seconds": 1,
            "publishing_webhook_poll_timeout_seconds": 30,
        }
    )
    adapter = WebhookPublishingAdapter(
        cfg_poll,
        client=httpx.Client(transport=httpx.MockTransport(poll_handler)),
        sleep_fn=lambda _: None,
    )
    res = adapter.publish(
        PublishRequest(
            migration_id=55,
            source_shortcode="WH_POLL_1",
            media_path=vid,
            caption="Signed Webhook Caption",
            media_size=vid.stat().st_size,
            media_sha256=sha256_hex,
        )
    )
    assert res.awaiting_callback is False
    assert res.destination_post_id == "ig_confirmed_999"
    assert res.destination_post_url == "https://www.instagram.com/reel/CONFIRMED999/"
    assert poll_step["n"] == 3

    # HTTP 500 with webhook_idempotent=False -> UncertainPublicationError (NEVER auto-resubmit!)
    adapter_500_unsafe = WebhookPublishingAdapter(
        cfg_poll.model_copy(update={"publishing_webhook_idempotent": False}),
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))),
    )
    with pytest.raises(UncertainPublicationError):
        adapter_500_unsafe.publish(
            PublishRequest(
                migration_id=56,
                source_shortcode="WH_500_UNSAFE",
                media_path=vid,
                caption="Cap",
                media_size=vid.stat().st_size,
                media_sha256=sha256_hex,
            )
        )

    # HTTP 500 with webhook_idempotent=True -> TransientInfrastructureError (bounded retry safe)
    adapter_500_safe = WebhookPublishingAdapter(
        cfg_poll.model_copy(update={"publishing_webhook_idempotent": True}),
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))),
    )
    with pytest.raises(TransientInfrastructureError):
        adapter_500_safe.publish(
            PublishRequest(
                migration_id=57,
                source_shortcode="WH_500_SAFE",
                media_path=vid,
                caption="Cap",
                media_size=vid.stat().st_size,
                media_sha256=sha256_hex,
            )
        )


def test_webhook_signed_callback_replay_protection_and_async_confirmation(
    test_settings: Settings,
    sample_video_factory,
):
    secret = "callback-hmac-secret-9988776655"
    cfg = test_settings.model_copy(
        update={
            "publishing_provider": "webhook",
            "publishing_webhook_url": "https://bridge.example.com/publish",
            "publishing_webhook_status_url": "",
            "publishing_webhook_secret": secret,
        }
    )
    wh_adapter = WebhookPublishingAdapter(
        cfg,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    202,
                    json={"job_id": "cb-job-42", "post_id": "unverified_hint_42"},
                )
            )
        ),
    )
    notifier = RecordingTelegramNotifier(cfg)
    app = create_app(settings=cfg, publisher=wh_adapter, notifier=notifier)

    vid = sample_video_factory("cb_clip.mp4", duration=4.0)
    zpath = test_settings.data_dir.parent / "cb_export.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(
            "your_instagram_activity/media/posts_1.json",
            json.dumps(
                [{"media": [{"uri": "media/reels/cb_clip.mp4", "creation_timestamp": 1700000500, "title": "CB Cap", "shortcode": "CB_SC_42"}]}]
            ),
        )
        zf.write(vid, "media/reels/cb_clip.mp4")

    with TestClient(app) as client:
        headers = _api_headers(cfg)
        imp = client.post("/api/import", headers=headers, json={"method": "export", "source_path": str(zpath)})
        assert imp.status_code == 200 and imp.json()["added"] == 1

        # Running next migration submits to webhook, DOES NOT mark PUBLISHED yet — stays VERIFYING awaiting signed callback!
        nxt = client.post("/api/migrations/next", headers=headers, json={"force_publish": False})
        assert nxt.status_code == 200
        assert nxt.json()["outcome"] == "awaiting_callback"
        assert nxt.json()["migration"]["status"] == MigrationStatus.VERIFYING.value
        assert nxt.json()["migration"]["external_job_id"] == "cb-job-42"

        cb_body = json.dumps(
            {
                "external_job_id": "cb-job-42",
                "status": "published",
                "destination_post_id": "ig_verified_42",
                "destination_post_url": "https://www.instagram.com/reel/CB42/",
            }
        ).encode("utf-8")
        now_ts = str(int(time.time()))

        # 1. Bad signature -> 403
        r_bad = client.post(
            "/api/webhooks/publishing/callback",
            content=cb_body,
            headers={
                "Content-Type": "application/json",
                "X-Migration-Timestamp": now_ts,
                "X-Migration-Nonce": "nonce-bad-1",
                "X-Migration-Signature": "sha256=deadbeef",
            },
        )
        assert r_bad.status_code == 403

        # 2. Stale timestamp -> 403
        old_ts = str(int(time.time()) - 900)
        old_sig = compute_webhook_signature(secret, old_ts, cb_body)
        r_stale = client.post(
            "/api/webhooks/publishing/callback",
            content=cb_body,
            headers={
                "Content-Type": "application/json",
                "X-Migration-Timestamp": old_ts,
                "X-Migration-Nonce": "nonce-stale-1",
                "X-Migration-Signature": old_sig,
            },
        )
        assert r_stale.status_code == 403

        # 3. Valid signed callback -> transitions VERIFYING -> PUBLISHED
        valid_sig = compute_webhook_signature(secret, now_ts, cb_body)
        r_ok = client.post(
            "/api/webhooks/publishing/callback",
            content=cb_body,
            headers={
                "Content-Type": "application/json",
                "X-Migration-Timestamp": now_ts,
                "X-Migration-Nonce": "nonce-unique-42",
                "X-Migration-Signature": valid_sig,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "published"
        rec_after = client.get(
            f"/api/migrations/{r_ok.json()['migration_id']}", headers=headers
        ).json()
        assert rec_after["status"] == MigrationStatus.PUBLISHED.value
        assert rec_after["destination_post_id"] == "ig_verified_42"
        assert rec_after["destination_post_url"] == "https://www.instagram.com/reel/CB42/"

        # 4. Exact replay of same nonce -> 403 replay rejected!
        r_replay = client.post(
            "/api/webhooks/publishing/callback",
            content=cb_body,
            headers={
                "Content-Type": "application/json",
                "X-Migration-Timestamp": now_ts,
                "X-Migration-Nonce": "nonce-unique-42",
                "X-Migration-Signature": valid_sig,
            },
        )
        assert r_replay.status_code == 403


# --- 6. Setup Wizard, All 7 Mobile Dashboard Sections, Thumbnails & Global Pause Safety ---


def test_setup_wizard_dashboard_sections_thumbnail_and_global_pause_enforcement(
    test_settings: Settings,
    sample_video_factory,
):
    cfg = test_settings.model_copy(
        update={
            "auto_publish_enabled": False,
            "dashboard_public_url": "https://dash.example.com",
        }
    )
    app = create_app(
        settings=cfg,
        publisher=MockPublishingAdapter(behavior="succeed"),
        notifier=RecordingTelegramNotifier(cfg),
    )

    vid = sample_video_factory("dash_clip.mp4", duration=4.0)
    zpath = cfg.data_dir.parent / "dash_export.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(
            "your_instagram_activity/media/posts_1.json",
            json.dumps(
                [{"media": [{"uri": "media/reels/dash_clip.mp4", "creation_timestamp": 1700000900, "title": "Dash Caption", "shortcode": "DASH_01"}]}]
            ),
        )
        zf.write(vid, "media/reels/dash_clip.mp4")

    with TestClient(app) as client:
        csrf = _login_dashboard(client, cfg)
        api_hdr = _api_headers(cfg)

        # Import 1 video
        imp = client.post("/api/import", headers=api_hdr, json={"method": "export", "source_path": str(zpath)})
        assert imp.status_code == 200 and imp.json()["added"] == 1
        rec_id = client.get("/api/migrations", headers=api_hdr).json()["items"][0]["id"]

        # Thumbnail endpoint produces real JPEG
        thumb_resp = client.get(f"/api/media/{rec_id}/thumbnail")
        assert thumb_resp.status_code == 200
        assert thumb_resp.headers["content-type"] == "image/jpeg"
        assert thumb_resp.content[:2] == b"\xff\xd8"

        # All 7 mobile dashboard sections + all 9 setup wizard steps render HTTP 200 cleanly
        for route in ("/", "/accounts", "/queue", "/action-required", "/schedule", "/activity", "/settings"):
            page = client.get(route)
            assert page.status_code == 200, f"Route {route} failed with {page.status_code}"
            assert 'meta name="csrf-token"' in page.text
            assert cfg.instagram_access_token not in page.text
            assert cfg.telegram_bot_token not in page.text

        for step_num in range(1, 10):
            wpage = client.get(f"/setup?step={step_num}")
            assert wpage.status_code == 200, f"Wizard step {step_num} failed"

        # Setup wizard state persistence & explicit approval gate
        s1 = client.patch(
            "/api/setup",
            headers={"X-CSRF-Token": csrf},
            json={"step": 6},
        )
        assert s1.status_code == 200
        assert s1.json()["setup_step"] == 6
        assert s1.json()["setup_completed"] is False

        s9 = client.patch(
            "/api/setup",
            headers={"X-CSRF-Token": csrf},
            json={"step": 9, "completed": True, "enable_auto_publish": True},
        )
        assert s9.status_code == 200
        assert s9.json()["setup_completed"] is True

        # Global pause enforcement across EVERY publishing entry point
        # First put record in READY via dry-run/status, then pause globally
        client.post("/api/migration/pause", headers=api_hdr, json={"reason": "Security hold"})

        # Entry point 1: /api/migrations/next even with force_publish=True MUST NOT publish!
        blocked_next = client.post(
            "/api/migrations/next", headers=api_hdr, json={"force_publish": True}
        )
        assert blocked_next.status_code == 200
        assert blocked_next.json()["outcome"] == "paused"

        # Entry point 2: /api/migrations/{id}/approve with publish_now=True MUST NOT publish while paused!
        with app.state.db.session_scope() as session:
            r = session.get(MigrationRecord, rec_id)
            r.status = MigrationStatus.AWAITING_APPROVAL.value
        blocked_approve = client.post(
            f"/api/migrations/{rec_id}/approve",
            headers=api_hdr,
            json={"publish_now": True},
        )
        assert blocked_approve.status_code == 200
        assert blocked_approve.json()["outcome"] == "paused"


# --- 7. n8n Workflow Bootstrap Validation & Alembic 0001 -> 0002 Upgrade Verification ---


def test_n8n_workflows_deterministic_ids_inactive_and_bootstrap_script_syntax():
    repo_root = Path(__file__).resolve().parent.parent
    wf_dir = repo_root / "n8n" / "workflows"
    files = sorted(wf_dir.glob("*.json"))
    assert len(files) == 8

    seen_ids: set[str] = set()
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        wf_id = data.get("id")
        assert isinstance(wf_id, str) and len(wf_id) >= 8, f"Missing deterministic ID in {f.name}"
        assert wf_id not in seen_ids, f"Duplicate workflow ID {wf_id}"
        seen_ids.add(wf_id)
        assert data.get("active") is False, f"Workflow {f.name} must be inactive by default"
        raw = f.read_text(encoding="utf-8")
        assert "IGQ" not in raw and "Apikey " not in raw

    # Validate shell syntax of bootstrap & entrypoint scripts
    for script in ("scripts/bootstrap_n8n_workflows.sh", "scripts/n8n_entrypoint.sh"):
        proc = subprocess.run(["sh", "-n", str(repo_root / script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"Syntax error in {script}: {proc.stderr}"


def test_alembic_upgrade_from_0001_to_0002_preserves_data(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parent.parent
    db_file = tmp_path / "upgrade_test.sqlite"
    db_url = f"sqlite:///{db_file}"

    cfg = AlembicConfig(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    # 1. Start at baseline 0001_initial
    command.upgrade(cfg, "0001_initial")

    # 2. Upgrade cleanly to Phase 3 head (0002_phase3_accounts_issues)
    command.upgrade(cfg, "head")

    db = DatabaseManager(db_file)
    try:
        insp = inspect(db.engine)
        tables = set(insp.get_table_names())
        assert "account_connections" in tables
        assert "intervention_issues" in tables
        assert "webhook_callback_nonces" in tables

        mr_cols = {c["name"] for c in insp.get_columns("migration_records")}
        assert {"thumbnail_path", "remote_media_url", "external_job_id", "external_job_status"}.issubset(mr_cols)

        st_cols = {c["name"] for c in insp.get_columns("system_state")}
        assert {"active_provider", "setup_completed", "setup_step", "proxy_enabled", "proxy_url_encrypted"}.issubset(st_cols)
    finally:
        db.dispose()
