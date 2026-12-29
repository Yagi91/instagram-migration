"""Tests for Telegram notifications, secret redaction, and authorized admin commands."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.notifications.telegram import TelegramNotifier
from app.services.migration_engine import MigrationEngine
from tests.conftest import RecordingTelegramNotifier


def test_telegram_notifier_redacts_secrets_and_formats_messages(test_settings: Settings):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier(test_settings, client=client)

    ok = notifier.notify_intervention_required(
        category="AUTHENTICATION_FAILED",
        reason=f"Token failed: {test_settings.instagram_access_token} and password {test_settings.dashboard_admin_password}",
        source_shortcode="ABC123",
    )
    assert ok is True
    assert len(sent_payloads) == 1
    body = sent_payloads[0]["text"]
    assert test_settings.instagram_access_token not in body
    assert test_settings.dashboard_admin_password not in body
    assert "[REDACTED]" in body
    assert "Action Required" in body


def test_telegram_commands_enforce_authorized_admin_ids(
    engine: MigrationEngine,
    recording_notifier: RecordingTelegramNotifier,
):
    # Unauthorized user MUST be rejected and NOT pause migration
    unauth_update = {
        "message": {
            "from": {"id": 999999999},
            "chat": {"id": 999999999},
            "text": "/pause",
        }
    }
    res_unauth = engine.handle_telegram_update(unauth_update)
    assert res_unauth["authorized"] is False
    assert engine.get_statistics()["is_paused"] is False

    # Authorized admin user ID (111222333) can pause, check status, and resume
    auth_pause = {
        "message": {
            "from": {"id": 111222333},
            "chat": {"id": 111222333},
            "text": "/pause",
        }
    }
    res_pause = engine.handle_telegram_update(auth_pause)
    assert res_pause["authorized"] is True
    assert engine.get_statistics()["is_paused"] is True

    auth_status = {
        "message": {
            "from": {"id": 111222333},
            "chat": {"id": 111222333},
            "text": "/status",
        }
    }
    res_status = engine.handle_telegram_update(auth_status)
    assert "PAUSED" in res_status["reply"]

    auth_resume = {
        "message": {
            "from": {"id": 444555666},
            "chat": {"id": 444555666},
            "text": "/resume",
        }
    }
    res_resume = engine.handle_telegram_update(auth_resume)
    assert res_resume["authorized"] is True
    assert engine.get_statistics()["is_paused"] is False
