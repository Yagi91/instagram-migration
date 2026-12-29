"""Tests for FastAPI endpoints, internal API auth, async job polling, CSV export, and dashboard."""

from __future__ import annotations

import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient

from app.core.config import Settings


def _auth_headers(settings: Settings) -> dict[str, str]:
    return {"X-API-Token": settings.internal_api_token}


def test_health_and_api_authentication(api_client: TestClient, test_settings: Settings):
    # /health is unauthenticated for Docker/n8n probes
    health = api_client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["database_ok"] is True
    assert body["database_journal_mode"] == "wal"
    assert body["ffmpeg_ok"] is True
    assert body["ffprobe_ok"] is True

    # Protected endpoints reject missing or wrong tokens
    assert api_client.get("/api/status").status_code == 401
    assert api_client.get("/api/status", headers={"X-API-Token": "wrong"}).status_code == 401

    # Valid X-API-Token and Bearer token both succeed
    ok1 = api_client.get("/api/status", headers=_auth_headers(test_settings))
    assert ok1.status_code == 200
    assert ok1.json()["worker_status"] == "idle"

    ok2 = api_client.get(
        "/api/statistics",
        headers={"Authorization": f"Bearer {test_settings.internal_api_token}"},
    )
    assert ok2.status_code == 200


def test_end_to_end_api_import_dry_run_async_publish_and_csv_export(
    api_client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
    sample_video_factory,
):
    headers = _auth_headers(test_settings)
    vid = sample_video_factory("api_clip.mp4", duration=4.0)
    zpath = tmp_path / "export_api.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(
            "your_instagram_activity/media/posts_1.json",
            json.dumps(
                [
                    {
                        "media": [
                            {
                                "uri": "media/reels/api_clip.mp4",
                                "creation_timestamp": 1700000100,
                                "title": "API Flow Caption",
                                "shortcode": "API_SHORT_01",
                            }
                        ]
                    }
                ]
            ),
        )
        zf.write(vid, "media/reels/api_clip.mp4")

    # 1. Import via API
    imp = api_client.post(
        "/api/import",
        headers=headers,
        json={"method": "export", "source_path": str(zpath)},
    )
    assert imp.status_code == 200
    assert imp.json()["added"] == 1

    # 2. Dry-run validates without publishing
    dry = api_client.post("/api/migration/dry-run", headers=headers)
    assert dry.status_code == 200
    assert dry.json()["outcome"] == "dry_run_ok"
    assert dry.json()["migration"]["status"] == "DOWNLOADED"

    # 3. Async next migration + poll /api/jobs/{id}
    queued = api_client.post(
        "/api/migrations/next?async_mode=true",
        headers=headers,
        json={"force_publish": False},
    )
    assert queued.status_code == 200
    task_id = queued.json()["id"]

    job = api_client.get(f"/api/jobs/{task_id}", headers=headers)
    assert job.status_code == 200
    assert job.json()["status"] == "COMPLETED"
    assert job.json()["result"]["outcome"] == "published"

    # 4. CSV export contains the published record
    csv_resp = api_client.get("/api/export", headers=headers)
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "API_SHORT_01" in csv_resp.text
    assert "PUBLISHED" in csv_resp.text

    # 5. Logs endpoint records activity
    logs_resp = api_client.get("/api/logs", headers=headers)
    assert logs_resp.status_code == 200
    assert logs_resp.json()["total"] >= 2


def test_dashboard_authentication_and_ui_access(
    api_client: TestClient,
    test_settings: Settings,
):
    import re

    # Unauthenticated visit to / redirects to /login
    r_anon = api_client.get("/", follow_redirects=False)
    assert r_anon.status_code == 303
    assert r_anon.headers["location"] == "/login"

    def _get_login_csrf() -> str:
        page = api_client.get("/login")
        assert page.status_code == 200
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
        assert m, "Login CSRF token input not found"
        return m.group(1)

    # Wrong password with valid login CSRF returns 401
    bad_login = api_client.post(
        "/login",
        data={
            "username": "admin",
            "password": "wrong-password",
            "csrf_token": _get_login_csrf(),
        },
        follow_redirects=False,
    )
    assert bad_login.status_code == 401

    # Valid login sets HttpOnly cookie and renders dashboard HTML with session CSRF meta tag
    good_login = api_client.post(
        "/login",
        data={
            "username": test_settings.dashboard_admin_username,
            "password": test_settings.dashboard_admin_password,
            "csrf_token": _get_login_csrf(),
        },
        follow_redirects=False,
    )
    assert good_login.status_code == 303
    assert good_login.headers["location"] == "/"

    home = api_client.get("/")
    assert home.status_code == 200
    assert "Instagram Content Migration" in home.text
    assert "Migration Progress" in home.text
    csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', home.text)
    assert csrf_match, "Session CSRF meta tag missing"
    csrf_token = csrf_match.group(1)

    # Cookie-authenticated mutating request requires X-CSRF-Token
    no_csrf = api_client.patch(
        "/api/settings/schedule",
        json={"publishing_interval_hours": 12, "timezone": "Africa/Douala"},
    )
    assert no_csrf.status_code == 403

    sched = api_client.patch(
        "/api/settings/schedule",
        headers={"X-CSRF-Token": csrf_token},
        json={"publishing_interval_hours": 12, "timezone": "Africa/Douala"},
    )
    assert sched.status_code == 200
    assert sched.json()["publishing_interval_hours"] == 12
