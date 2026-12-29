"""Security & reliability tests: streaming uploads, Meta URL validation, CSRF, rate limit, session revocation, webhook bridge."""

from __future__ import annotations

import hashlib
import hmac
import re

from fastapi.testclient import TestClient
import httpx
import pytest

from app.adapters.publishing.base import PublishRequest
from app.adapters.publishing.official_api import (
    TRUSTED_META_UPLOAD_HOSTS,
    OfficialInstagramAPIAdapter,
    validate_trusted_meta_url,
)
from app.adapters.publishing.webhook_adapter import WebhookPublishingAdapter, validate_webhook_url
from app.core.config import Settings
from app.core.exceptions import UntrustedEndpointError
from app.core.security import hash_password_scrypt, verify_dashboard_credentials
from app.database.session import DatabaseManager
from app.main import create_app
from app.models.migration import MigrationStatus
from app.services.migration_engine import MigrationEngine
from tests.conftest import RecordingTelegramNotifier


def test_resumable_upload_streams_chunks_without_full_ram_load(
    test_settings: Settings,
    sample_video_factory,
):
    video = sample_video_factory("stream_test.mp4", duration=4.0)
    expected_bytes = video.read_bytes()
    assert len(expected_bytes) > 8192

    observed: dict = {
        "upload_chunks": 0,
        "max_chunk_len": 0,
        "received_bytes": bytearray(),
        "content_length": None,
        "stream_type": None,
    }

    class RawStreamingTransport(httpx.BaseTransport):
        """Real BaseTransport that reads request.stream directly without MockTransport pre-buffering."""

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.method == "POST" and url.endswith("/media"):
                return httpx.Response(
                    200,
                    json={
                        "id": "c_stream",
                        "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/c_stream",
                    },
                )
            if request.method == "POST" and "rupload.facebook.com" in url:
                observed["content_length"] = request.headers.get("content-length")
                observed["stream_type"] = type(request.stream).__name__
                for chunk in request.stream:
                    observed["upload_chunks"] += 1
                    observed["max_chunk_len"] = max(observed["max_chunk_len"], len(chunk))
                    observed["received_bytes"].extend(chunk)
                return httpx.Response(200, json={"success": True})
            if request.method == "GET" and "/c_stream" in url:
                return httpx.Response(200, json={"id": "c_stream", "status_code": "FINISHED"})
            if request.method == "POST" and url.endswith("/media_publish"):
                return httpx.Response(200, json={"id": "post_stream_1"})
            return httpx.Response(404)

    api_settings = test_settings.model_copy(update={"publishing_provider": "official_api"})
    adapter = OfficialInstagramAPIAdapter(
        api_settings,
        client=httpx.Client(transport=RawStreamingTransport()),
        sleep_fn=lambda _: None,
        chunk_size=4096,
    )

    res = adapter.publish(
        PublishRequest(
            migration_id=10,
            source_shortcode="STREAM1",
            media_path=video,
            caption="Streamed upload",
            media_size=len(expected_bytes),
        )
    )
    assert res.destination_post_id == "post_stream_1"
    assert observed["content_length"] == str(len(expected_bytes))
    assert observed["stream_type"] == "IteratorByteStream"
    assert observed["upload_chunks"] >= 2
    assert observed["max_chunk_len"] <= 4096
    assert bytes(observed["received_bytes"]) == expected_bytes


@pytest.mark.parametrize(
    "malicious_uri",
    [
        "http://rupload.facebook.com/ig-api-upload/v27.0/123",
        "https://attacker.example/steal-token",
        "https://rupload.facebook.com.attacker.example/ig-api-upload/v27.0/123",
        "https://rupload.facebook.com@attacker.example/ig-api-upload/v27.0/123",
        "https://rupload.facebook.com:8443/ig-api-upload/v27.0/123",
        "https://127.0.0.1/ig-api-upload/v27.0/123",
        "file:///etc/passwd",
    ],
)
def test_untrusted_upload_uri_is_blocked_before_transmitting_credentials(
    malicious_uri: str,
    test_settings: Settings,
    sample_video_factory,
):
    with pytest.raises(UntrustedEndpointError):
        validate_trusted_meta_url(malicious_uri, allowed_hosts=TRUSTED_META_UPLOAD_HOSTS)

    video = sample_video_factory("ssrf_guard.mp4", duration=4.0)
    upload_attempted = {"called": False}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/media"):
            return httpx.Response(200, json={"id": "c_evil", "uri": malicious_uri})
        upload_attempted["called"] = True
        return httpx.Response(200, json={"success": True})

    api_settings = test_settings.model_copy(update={"publishing_provider": "official_api"})
    adapter = OfficialInstagramAPIAdapter(
        api_settings,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )

    with pytest.raises(UntrustedEndpointError):
        adapter.publish(
            PublishRequest(
                migration_id=11,
                source_shortcode="SSRF_TEST",
                media_path=video,
                caption="test",
                media_size=video.stat().st_size,
            )
        )
    assert upload_attempted["called"] is False


def test_dashboard_login_csrf_rate_limiting_session_revocation_and_headers(
    test_settings: Settings,
):
    strict_settings = test_settings.model_copy(
        update={
            "dashboard_login_max_attempts": 3,
            "dashboard_login_window_seconds": 300,
        }
    )
    app = create_app(settings=strict_settings)
    with TestClient(app) as client:
        # 1. Security headers present on login page
        login_page = client.get("/login")
        assert login_page.status_code == 200
        assert login_page.headers.get("x-content-type-options") == "nosniff"
        assert login_page.headers.get("x-frame-options") == "DENY"
        assert login_page.headers.get("referrer-policy") == "same-origin"
        assert "content-security-policy" in login_page.headers
        assert login_page.headers.get("cache-control") == "no-store"

        # 2. POST /login without CSRF token is rejected with 403
        no_csrf_login = client.post(
            "/login",
            data={"username": "admin", "password": strict_settings.dashboard_admin_password},
            follow_redirects=False,
        )
        assert no_csrf_login.status_code == 403

        def _csrf() -> str:
            r = client.get("/login")
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.text)
            assert m
            return m.group(1)

        # 3. Brute-force rate limiting triggers 429 after max_attempts (3)
        for _ in range(3):
            r = client.post(
                "/login",
                data={"username": "admin", "password": "wrong", "csrf_token": _csrf()},
                follow_redirects=False,
            )
            assert r.status_code == 401

        blocked = client.post(
            "/login",
            data={
                "username": "admin",
                "password": strict_settings.dashboard_admin_password,
                "csrf_token": _csrf(),
            },
            follow_redirects=False,
        )
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers

    # 4. Fresh app: verify logout revokes session cookie server-side even if replayed
    app2 = create_app(settings=strict_settings)
    with TestClient(app2) as client2:
        r_login_get = client2.get("/login")
        login_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_login_get.text).group(1)
        r_ok = client2.post(
            "/login",
            data={
                "username": strict_settings.dashboard_admin_username,
                "password": strict_settings.dashboard_admin_password,
                "csrf_token": login_csrf,
            },
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        captured_cookie = client2.cookies.get("ig_migration_session")
        assert captured_cookie

        home = client2.get("/")
        assert home.status_code == 200
        session_csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', home.text).group(1)

        # Logout without CSRF fails with 403
        bad_logout = client2.post("/logout", follow_redirects=False)
        assert bad_logout.status_code == 403

        # Logout with CSRF revokes session server-side
        good_logout = client2.post(
            "/logout", data={"csrf_token": session_csrf}, follow_redirects=False
        )
        assert good_logout.status_code == 303

        # Replaying the captured session cookie MUST fail!
        client2.cookies.set("ig_migration_session", captured_cookie)
        assert client2.get("/", follow_redirects=False).status_code == 303
        assert client2.get("/api/status").status_code == 401


def test_scrypt_password_hash_verification(test_settings: Settings):
    hashed = hash_password_scrypt("MySuperStrongPass!2026")
    assert hashed.startswith("scrypt$")
    cfg = test_settings.model_copy(update={"dashboard_admin_password": hashed})
    assert verify_dashboard_credentials("admin", "MySuperStrongPass!2026", cfg) is True
    assert verify_dashboard_credentials("admin", "WrongPassword", cfg) is False


def test_verification_phase_auth_challenge_pauses_workflow_and_marks_needs_review(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    video = sample_video_factory("verify_challenge.mp4", duration=4.0)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/media"):
            return httpx.Response(
                200,
                json={"id": "c_vc", "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/c_vc"},
            )
        if "rupload.facebook.com" in url:
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and "/c_vc" in url:
            return httpx.Response(200, json={"id": "c_vc", "status_code": "FINISHED"})
        if request.method == "POST" and url.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "post_vc_777"})
        # Verification call hits expired token (code 190)!
        if request.method == "GET" and "/post_vc_777" in url:
            return httpx.Response(
                401, json={"error": {"code": 190, "message": "Session has expired"}}
            )
        return httpx.Response(404)

    api_settings = test_settings.model_copy(
        update={"publishing_provider": "official_api", "auto_publish_enabled": True}
    )
    adapter = OfficialInstagramAPIAdapter(
        api_settings,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    eng = MigrationEngine(
        settings=api_settings,
        db=db_manager,
        publisher=adapter,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    with db_manager.session_scope() as session:
        rec, _ = eng.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="VC_777",
            source_url=None,
            original_caption="Caption",
            original_published_at=None,
            local_media_path=str(video),
            media_sha256="c" * 64,
            media_size=video.stat().st_size,
        )
        rec_id = rec.id

    res = eng.run_next()
    assert res["outcome"] == "paused"
    # Record must be NEEDS_REVIEW (not FAILED/PENDING) because post_vc_777 may already exist!
    assert eng.get_record(rec_id).status == MigrationStatus.NEEDS_REVIEW.value
    # Global workflow must be PAUSED and Telegram notified
    assert eng.get_statistics()["is_paused"] is True
    assert any("Action Required" in m["text"] for m in recording_notifier.messages)


def test_webhook_publishing_adapter_hmac_signing_and_ssrf_guard(
    test_settings: Settings,
    sample_video_factory,
):
    with pytest.raises(UntrustedEndpointError):
        validate_webhook_url("http://bridge.example.com/publish", allow_private=False)
    with pytest.raises(UntrustedEndpointError):
        validate_webhook_url("https://127.0.0.1/publish", allow_private=False)

    video = sample_video_factory("webhook_clip.mp4", duration=4.0)
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["sig"] = request.headers.get("x-migration-signature")
        captured["idem"] = request.headers.get("x-migration-idempotency-key")
        captured["body_len"] = len(request.content)
        return httpx.Response(
            200,
            json={"post_id": "wh_post_42", "post_url": "https://www.instagram.com/reel/WH42/"},
        )

    wh_settings = test_settings.model_copy(
        update={
            "publishing_provider": "webhook",
            "publishing_webhook_url": "https://bridge.example.com/ig/publish",
            "publishing_webhook_secret": "webhook-hmac-secret-123456",
        }
    )
    adapter = WebhookPublishingAdapter(
        wh_settings, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    res = adapter.publish(
        PublishRequest(
            migration_id=42,
            source_shortcode="WH42",
            media_path=video,
            caption="Via bridge",
            media_size=video.stat().st_size,
        )
    )
    assert res.destination_post_id == "wh_post_42"
    assert res.destination_post_url == "https://www.instagram.com/reel/WH42/"
    assert captured["sig"] and captured["sig"].startswith("sha256=")
    assert captured["idem"] == "ig-mig-42-WH42"
    assert captured["body_len"] > video.stat().st_size
