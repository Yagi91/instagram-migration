"""Tests for publishing adapters, retries, uncertain outcomes, auto-pause, resume, and reconcile."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
import pytest

from app.adapters.publishing.base import PublishRequest
from app.adapters.publishing.manual_approval import ManualApprovalPublishingAdapter
from app.adapters.publishing.mock_adapter import MockPublishingAdapter
from app.adapters.publishing.official_api import OfficialInstagramAPIAdapter
from app.core.config import Settings
from app.core.exceptions import (
    ExpiredAccessTokenError,
    RateLimitError,
    SecurityChallengeError,
    UncertainPublicationError,
)
from app.database.session import DatabaseManager
from app.models.migration import MigrationStatus
from app.services.migration_engine import MigrationEngine
from tests.conftest import RecordingTelegramNotifier


def _enqueue_one(engine: MigrationEngine, sample_video_factory, code: str = "VID_PUB_1") -> int:
    vp = sample_video_factory(f"{code}.mp4", duration=4.0)
    with engine.db.session_scope() as session:
        rec, created = engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode=code,
            source_url=f"https://www.instagram.com/reel/{code}/",
            original_caption="Keep this caption verbatim!",
            original_published_at=datetime(2024, 5, 1, tzinfo=timezone.utc),
            local_media_path=str(vp),
            media_sha256=f"sha_{code}".ljust(64, "a"),
            media_size=vp.stat().st_size,
        )
        assert created and rec is not None
        return rec.id


def test_successful_mock_publish_and_telegram_notification(
    engine: MigrationEngine,
    mock_publisher: MockPublishingAdapter,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    rec_id = _enqueue_one(engine, sample_video_factory)
    res = engine.run_next()

    assert res["outcome"] == "published"
    rec = engine.get_record(rec_id)
    assert rec is not None
    assert rec.status == MigrationStatus.PUBLISHED.value
    assert rec.destination_post_id is not None
    assert rec.destination_post_url is not None
    assert rec.published_at is not None
    assert len(mock_publisher.publish_calls) == 1
    assert len(mock_publisher.verify_calls) == 1
    assert any("Status: Published" in m["text"] for m in recording_notifier.messages)


def test_transient_network_failure_retries_and_recovers(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    pub = MockPublishingAdapter(behavior="transient_fail_once")
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=pub,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    rec_id = _enqueue_one(eng, sample_video_factory, code="TRANSIENT_OK")

    res = eng.run_next()
    assert res["outcome"] == "published"
    rec = eng.get_record(rec_id)
    assert rec is not None
    assert rec.attempts == 2
    assert len(pub.publish_calls) == 2


def test_transient_failure_exhausted_marks_failed_and_notifies(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    pub = MockPublishingAdapter(behavior="transient_fail_always")
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=pub,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    rec_id = _enqueue_one(eng, sample_video_factory, code="TRANSIENT_FAIL")

    res = eng.run_next()
    assert res["outcome"] == "failed"
    rec = eng.get_record(rec_id)
    assert rec is not None
    assert rec.status == MigrationStatus.FAILED.value
    # 1 initial + max_infra_retries (2) = 3 bounded attempts
    assert rec.attempts == 3
    assert any("Publication Failed" in m["text"] for m in recording_notifier.messages)

    # Admin can retry FAILED record
    retried = eng.retry_migration(rec_id)
    assert retried.status == MigrationStatus.DOWNLOADED.value


@pytest.mark.parametrize(
    "behavior",
    ["auth_fail", "expired_token", "security_challenge", "captcha", "account_restriction", "rate_limit"],
)
def test_account_restrictions_immediately_pause_without_retrying(
    behavior: str,
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    pub = MockPublishingAdapter(behavior=behavior)  # type: ignore[arg-type]
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=pub,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    rec_id = _enqueue_one(eng, sample_video_factory, code=f"PAUSE_{behavior}")

    res = eng.run_next()
    assert res["outcome"] == "paused"
    # NEVER repeatedly retry security/auth/restriction errors: strictly 1 attempt
    assert len(pub.publish_calls) == 1

    rec = eng.get_record(rec_id)
    assert rec is not None and rec.status == MigrationStatus.PAUSED.value
    stats = eng.get_statistics()
    assert stats["is_paused"] is True
    assert any("Action Required" in m["text"] for m in recording_notifier.messages)

    # Subsequent runs stay paused until administrator explicitly resumes
    res2 = eng.run_next()
    assert res2["outcome"] == "paused"
    assert len(pub.publish_calls) == 1

    # Administrator resumes manually -> paused record re-enabled & Telegram notified
    eng.resume(actor="admin")
    assert eng.get_statistics()["is_paused"] is False
    rec_after = eng.get_record(rec_id)
    assert rec_after is not None and rec_after.status == MigrationStatus.READY.value
    assert any("Resumed" in m["text"] for m in recording_notifier.messages)


def test_uncertain_publication_marks_needs_review_and_reconciles(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    pub = MockPublishingAdapter(behavior="uncertain")
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=pub,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    rec_id = _enqueue_one(eng, sample_video_factory, code="UNCERTAIN_1")

    res = eng.run_next()
    assert res["outcome"] == "needs_review"
    assert len(pub.publish_calls) == 1  # Never retried blindly!
    rec = eng.get_record(rec_id)
    assert rec is not None and rec.status == MigrationStatus.NEEDS_REVIEW.value

    # Direct retry is blocked until manually reconciled
    with pytest.raises(ValueError):
        eng.retry_migration(rec_id)

    # Admin verifies on destination account and marks published
    reconciled = eng.reconcile_migration(
        rec_id,
        resolution="mark_published",
        destination_post_url="https://www.instagram.com/reel/EXISTING_POST/",
        note="Verified present on destination profile",
    )
    assert reconciled.status == MigrationStatus.PUBLISHED.value
    assert reconciled.destination_post_url == "https://www.instagram.com/reel/EXISTING_POST/"


def test_manual_approval_adapter_stages_and_approves(
    test_settings: Settings,
    db_manager: DatabaseManager,
    recording_notifier: RecordingTelegramNotifier,
    sample_video_factory,
):
    manual_settings = test_settings.model_copy(
        update={"publishing_provider": "manual", "auto_publish_enabled": False}
    )
    pub = ManualApprovalPublishingAdapter(manual_settings)
    eng = MigrationEngine(
        settings=manual_settings,
        db=db_manager,
        publisher=pub,
        notifier=recording_notifier,
    )
    eng.initialize()
    rec_id = _enqueue_one(eng, sample_video_factory, code="MANUAL_1")

    res = eng.run_next()
    assert res["outcome"] == "awaiting_approval"
    rec = eng.get_record(rec_id)
    assert rec is not None and rec.status == MigrationStatus.AWAITING_APPROVAL.value

    approved = eng.approve_migration(
        rec_id,
        destination_post_url="https://www.instagram.com/reel/MANUAL_DONE/",
    )
    assert approved["outcome"] == "published"
    assert eng.get_record(rec_id).status == MigrationStatus.PUBLISHED.value


def test_official_instagram_api_adapter_resumable_flow_and_error_mapping(
    test_settings: Settings,
    sample_video_factory,
):
    video = sample_video_factory("official.mp4", duration=4.0)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url}")
        url_str = str(request.url)
        if request.method == "POST" and url_str.endswith("/media"):
            return httpx.Response(
                200,
                json={
                    "id": "container_999",
                    "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/container_999",
                },
            )
        if request.method == "POST" and "rupload.facebook.com" in url_str:
            assert request.headers.get("offset") == "0"
            assert int(request.headers.get("file_size", "0")) == video.stat().st_size
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and "/container_999" in url_str:
            return httpx.Response(200, json={"id": "container_999", "status_code": "FINISHED"})
        if request.method == "POST" and url_str.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "ig_post_888"})
        if request.method == "GET" and "/ig_post_888" in url_str:
            return httpx.Response(
                200,
                json={
                    "id": "ig_post_888",
                    "permalink": "https://www.instagram.com/reel/IG888/",
                    "media_type": "VIDEO",
                },
            )
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api_settings = test_settings.model_copy(update={"publishing_provider": "official_api"})
    adapter = OfficialInstagramAPIAdapter(api_settings, client=client, sleep_fn=lambda _: None)

    containers_seen: list[str] = []
    pub_res = adapter.publish(
        PublishRequest(
            migration_id=1,
            source_shortcode="OFF_1",
            media_path=video,
            caption="Official API Reel",
            media_size=video.stat().st_size,
            on_container_created=containers_seen.append,
        )
    )
    assert containers_seen == ["container_999"]
    assert pub_res.destination_post_id == "ig_post_888"

    ver = adapter.verify("ig_post_888")
    assert ver.verified is True
    assert ver.destination_post_url == "https://www.instagram.com/reel/IG888/"
    assert len(calls) == 5

    # Verify typed Meta error classification
    def err_handler(code: int, status_code: int, message: str):
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    status_code, json={"error": {"code": code, "message": message}}
                )
            )
        )

    req = PublishRequest(
        migration_id=2,
        source_shortcode="OFF_ERR",
        media_path=video,
        caption="x",
        media_size=video.stat().st_size,
    )
    with pytest.raises(ExpiredAccessTokenError):
        OfficialInstagramAPIAdapter(api_settings, client=err_handler(190, 400, "Session has expired")).publish(req)
    with pytest.raises(RateLimitError):
        OfficialInstagramAPIAdapter(api_settings, client=err_handler(4, 429, "Application request limit reached")).publish(req)
    with pytest.raises(SecurityChallengeError):
        OfficialInstagramAPIAdapter(api_settings, client=err_handler(368, 400, "checkpoint_required")).publish(req)

    # Timeout during media_publish must raise UncertainPublicationError
    def publish_timeout_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if request.method == "POST" and url_str.endswith("/media"):
            return httpx.Response(200, json={"id": "c_t", "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/c_t"})
        if "rupload.facebook.com" in url_str:
            return httpx.Response(200, json={"success": True})
        if request.method == "GET":
            return httpx.Response(200, json={"id": "c_t", "status_code": "FINISHED"})
        raise httpx.ReadTimeout("Timed out during publish")

    timeout_adapter = OfficialInstagramAPIAdapter(
        api_settings,
        client=httpx.Client(transport=httpx.MockTransport(publish_timeout_handler)),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(UncertainPublicationError):
        timeout_adapter.publish(req)
