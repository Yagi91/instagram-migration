"""Complete end-to-end workflow tests: export import -> live dashboard schedule -> FFmpeg -> mocked Meta API -> verification -> completion."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import zipfile

from fastapi.testclient import TestClient
import httpx

from app.adapters.publishing.official_api import OfficialInstagramAPIAdapter
from app.core.config import Settings
from app.core.exceptions import RateLimitError
from app.main import create_app
from tests.conftest import RecordingTelegramNotifier


def test_complete_workflow_import_to_verified_publication_with_live_dashboard_schedule(
    test_settings: Settings,
    tmp_path: Path,
    sample_video_factory,
):
    # Mutable deterministic clock so we can verify dashboard schedule changes control /api/schedule/due!
    # Africa/Douala is UTC+1 year-round.
    clock = {"now": datetime(2026, 12, 29, 8, 30, tzinfo=timezone.utc)}  # 09:30 Africa/Douala

    # 1. Prepare two videos in an official Instagram export ZIP:
    #    - Video 1: compatible H.264/AAC MP4 (should NOT re-encode)
    #    - Video 2: incompatible MKV (MPEG-4 + MP3, MUST convert via FFmpeg preserving dimensions)
    vid1 = sample_video_factory("e2e_compat.mp4", duration=4.0, color="blue", freq=440)
    vid2 = tmp_path / "e2e_incompat.mkv"
    proc = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=teal:s=360x640:d=4:r=24",
            "-f", "lavfi", "-i", "sine=frequency=520:duration=4:sample_rate=44100",
            "-c:v", "mpeg4", "-c:a", "libmp3lame", "-shortest",
            str(vid2),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    caption1 = "Premier Reel Douala 🎬🔥"
    caption2 = "Second Reel converted automatically ✨"
    export_zip = tmp_path / "full_e2e_export.zip"
    with zipfile.ZipFile(export_zip, "w") as zf:
        zf.writestr(
            "your_instagram_activity/media/posts_1.json",
            json.dumps(
                [
                    {
                        "media": [
                            {
                                "uri": "media/reels/e2e_compat.mp4",
                                "creation_timestamp": 1700000000,
                                "title": caption1.encode("utf-8").decode("latin-1"),
                                "shortcode": "E2E_CLIP_01",
                            }
                        ]
                    },
                    {
                        "media": [
                            {
                                "uri": "media/reels/e2e_incompat.mkv",
                                "creation_timestamp": 1705000000,
                                "title": caption2.encode("utf-8").decode("latin-1"),
                                "shortcode": "E2E_CLIP_02",
                            }
                        ]
                    },
                ]
            ),
        )
        zf.write(vid1, "media/reels/e2e_compat.mp4")
        zf.write(vid2, "media/reels/e2e_incompat.mkv")

    # 2. Mock Meta Graph API & rupload endpoints (streaming upload + IN_PROGRESS -> FINISHED poll + publish + verify)
    meta_state = {"poll_count": 0, "published_captions": [], "upload_sizes": []}

    def meta_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/media"):
            body = request.content.decode("utf-8")
            meta_state["published_captions"].append(body)
            cid = f"container_{len(meta_state['published_captions'])}"
            return httpx.Response(
                200,
                json={"id": cid, "uri": f"https://rupload.facebook.com/ig-api-upload/v27.0/{cid}"},
            )
        if request.method == "POST" and "rupload.facebook.com" in url:
            data = b"".join(request.stream)
            meta_state["upload_sizes"].append(len(data))
            assert int(request.headers["content-length"]) == len(data)
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and "/container_" in url:
            meta_state["poll_count"] += 1
            # First poll returns IN_PROGRESS, second returns FINISHED
            status_code = "IN_PROGRESS" if meta_state["poll_count"] % 2 == 1 else "FINISHED"
            return httpx.Response(200, json={"id": "container", "status_code": status_code})
        if request.method == "POST" and url.endswith("/media_publish"):
            idx = len(meta_state["published_captions"])
            return httpx.Response(200, json={"id": f"ig_live_post_{idx}"})
        if request.method == "GET" and "/ig_live_post_" in url:
            pid = url.split("/")[-1].split("?")[0]
            return httpx.Response(
                200,
                json={
                    "id": pid,
                    "permalink": f"https://www.instagram.com/reel/{pid}/",
                    "media_type": "VIDEO",
                },
            )
        return httpx.Response(404, json={"error": {"message": f"unhandled {url}"}})

    e2e_settings = test_settings.model_copy(
        update={
            "publishing_provider": "official_api",
            "auto_publish_enabled": True,
            "publishing_interval_hours": 24,
            "preferred_publish_time": "10:00",
            "tz": "Africa/Douala",
        }
    )
    adapter = OfficialInstagramAPIAdapter(
        e2e_settings,
        client=httpx.Client(transport=httpx.MockTransport(meta_handler)),
        sleep_fn=lambda _: None,
        chunk_size=8192,
    )
    notifier = RecordingTelegramNotifier(e2e_settings)
    app = create_app(
        settings=e2e_settings,
        publisher=adapter,
        notifier=notifier,
        clock_fn=lambda: clock["now"],
    )
    headers = {"X-API-Token": e2e_settings.internal_api_token}

    with TestClient(app) as client:
        # Step A: Import export archive
        imp = client.post(
            "/api/import",
            headers=headers,
            json={"method": "export", "source_path": str(export_zip)},
        )
        assert imp.status_code == 200
        assert imp.json()["added"] == 2

        # Step B: At 09:30 Africa/Douala (before 10:00 preferred time), n8n /api/schedule/due MUST return False
        due_early = client.get("/api/schedule/due", headers=headers)
        assert due_early.status_code == 200
        assert due_early.json()["is_due"] is False
        assert due_early.json()["reason"] == "not_yet_due"

        # Step C: Dry-run validates video 1 without publishing
        dry = client.post("/api/migration/dry-run", headers=headers)
        assert dry.status_code == 200
        assert dry.json()["outcome"] == "dry_run_ok"
        assert len(meta_state["published_captions"]) == 0

        # Step D: Clock reaches 10:00 Africa/Douala (09:00 UTC) -> /api/schedule/due flips True!
        clock["now"] = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
        due_now = client.get("/api/schedule/due", headers=headers)
        assert due_now.json()["is_due"] is True
        assert due_now.json()["reason"] == "due"

        # Step E: n8n triggers async run_next -> polls /api/jobs/{id} -> Video 1 published & verified!
        job1 = client.post(
            "/api/migrations/next?async_mode=true",
            headers=headers,
            json={"force_publish": False},
        ).json()
        poll1 = client.get(f"/api/jobs/{job1['id']}", headers=headers).json()
        assert poll1["status"] == "COMPLETED"
        assert poll1["result"]["outcome"] == "published"
        assert poll1["result"]["source_shortcode"] == "E2E_CLIP_01"

        # Step F: At 22:00 Africa/Douala (21:00 UTC), under 24h interval it is NOT due yet
        clock["now"] = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)
        due_24h = client.get("/api/schedule/due", headers=headers).json()
        assert due_24h["is_due"] is False

        # Step G: Admin changes schedule in Dashboard from 24h -> 12h!
        # Immediately, 22:00 Africa/Douala (12h after 10:00) becomes DUE for n8n without touching n8n!
        upd = client.patch(
            "/api/settings/schedule",
            headers=headers,
            json={"publishing_interval_hours": 12},
        )
        assert upd.status_code == 200
        due_12h = client.get("/api/schedule/due", headers=headers).json()
        assert due_12h["is_due"] is True
        assert due_12h["publishing_interval_hours"] == 12

        # Step H: Run Video 2 (incompatible MKV -> auto-converted by FFmpeg -> streamed -> published -> verified!)
        job2 = client.post(
            "/api/migrations/next?async_mode=true",
            headers=headers,
            json={"force_publish": False},
        ).json()
        poll2 = client.get(f"/api/jobs/{job2['id']}", headers=headers).json()
        assert poll2["status"] == "COMPLETED"
        assert poll2["result"]["outcome"] == "published"
        assert poll2["result"]["source_shortcode"] == "E2E_CLIP_02"

        # Verify record 1 was NOT converted and record 2 WAS converted
        migs = {m["source_shortcode"]: m for m in client.get("/api/migrations", headers=headers).json()["items"]}
        assert migs["E2E_CLIP_01"]["status"] == "PUBLISHED"
        assert migs["E2E_CLIP_01"]["processed_media_path"] is None
        assert migs["E2E_CLIP_01"]["destination_post_url"] == "https://www.instagram.com/reel/ig_live_post_1/"
        assert migs["E2E_CLIP_02"]["status"] == "PUBLISHED"
        assert migs["E2E_CLIP_02"]["processed_media_path"] is not None
        assert migs["E2E_CLIP_02"]["destination_post_url"] == "https://www.instagram.com/reel/ig_live_post_2/"

        # Queue is now empty -> /api/schedule/due returns False (empty_queue) and completion alert was sent
        due_done = client.get("/api/schedule/due", headers=headers).json()
        assert due_done["is_due"] is False
        assert due_done["reason"] == "empty_queue"
        assert any("Completed" in m["text"] for m in notifier.messages)
        assert sum(1 for m in notifier.messages if "Status: Published" in m["text"]) == 2


def test_instaloader_platform_restriction_auto_pauses_workflow(
    test_settings: Settings,
    monkeypatch,
):
    from app.adapters.acquisition.instaloader_adapter import InstaloaderAcquisitionAdapter

    def _boom(self, **kwargs):
        raise RateLimitError("Instagram 429 Too Many Requests during acquisition")

    monkeypatch.setattr(InstaloaderAcquisitionAdapter, "acquire", _boom)

    cfg = test_settings.model_copy(update={"instaloader_enabled": True})
    notifier = RecordingTelegramNotifier(cfg)
    app = create_app(settings=cfg, notifier=notifier)
    headers = {"X-API-Token": cfg.internal_api_token}

    with TestClient(app) as client:
        resp = client.post(
            "/api/import",
            headers=headers,
            json={"method": "instaloader", "source_account": "old_creator"},
        )
        assert resp.status_code == 429

        # System MUST now be paused, /api/schedule/due MUST return False (paused), and Telegram alerted
        due = client.get("/api/schedule/due", headers=headers).json()
        assert due["is_due"] is False
        assert due["is_paused"] is True
        assert due["reason"] == "paused"
        assert any("Action Required" in m["text"] for m in notifier.messages)

        # Even force_publish=True MUST NOT bypass global pause until admin manually resumes!
        blocked = client.post(
            "/api/migrations/next",
            headers=headers,
            json={"force_publish": True},
        ).json()
        assert blocked["outcome"] == "paused"
