"""Shared pytest fixtures: isolated /data dir, real FFmpeg sample videos, and test engine."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Callable

from fastapi.testclient import TestClient
import pytest

from app.adapters.publishing.mock_adapter import MockPublishingAdapter
from app.core.config import Settings
from app.database.session import DatabaseManager
from app.main import create_app
from app.notifications.telegram import TelegramNotifier
from app.services.migration_engine import MigrationEngine


def generate_test_video(
    output_path: Path,
    *,
    duration: float = 4.0,
    width: int = 360,
    height: int = 640,
    vcodec: str = "libx264",
    acodec: str = "aac",
    color: str = "blue",
    freq: int = 440,
) -> Path:
    """Create a tiny real video file using FFmpeg for deterministic testing."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:d={duration}:r=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:duration={duration}:sample_rate=44100",
        "-c:v",
        vcodec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        acodec,
        "-shortest",
        str(output_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"FFmpeg fixture generation failed: {proc.stderr}"
    return output_path


class RecordingTelegramNotifier(TelegramNotifier):
    """Captures outgoing Telegram messages locally without network calls."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.messages: list[dict[str, str]] = []

    def send_message(self, text: str, *, chat_id: str | None = None) -> bool:
        safe = self._sanitize(text)
        self.messages.append({"chat_id": chat_id or self.settings.telegram_chat_id, "text": safe})
        return True


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        app_env="testing",
        log_level="DEBUG",
        tz="Africa/Douala",
        data_dir=data_dir,
        internal_api_token="test-internal-api-token-1234567890",
        dashboard_admin_username="admin",
        dashboard_admin_password="test-admin-password-secret",
        dashboard_session_secret="test-session-secret-1234567890abcdef",
        dashboard_cookie_secure=False,
        source_instagram_username="old_creator",
        destination_instagram_account_id="17841400000000001",
        destination_instagram_username="new_creator",
        publishing_provider="mock",
        auto_publish_enabled=True,
        instagram_access_token="IG_SUPER_SECRET_ACCESS_TOKEN_XYZ",
        telegram_bot_token="123456:TEST_SUPER_SECRET_BOT_TOKEN",
        telegram_chat_id="-100999888777",
        telegram_authorized_admin_ids="111222333,444555666",
        telegram_webhook_secret="tg-webhook-secret-999",
        min_free_disk_space_mb=64,
        max_infra_retries=2,
        retry_base_delay_seconds=0.0,
    )


@pytest.fixture()
def sample_video_factory(tmp_path: Path) -> Callable[..., Path]:
    counter = {"n": 0}

    def _make(
        name: str | None = None,
        *,
        duration: float = 4.0,
        vcodec: str = "libx264",
        acodec: str = "aac",
        color: str = "navy",
        freq: int = 440,
    ) -> Path:
        counter["n"] += 1
        fname = name or f"video_{counter['n']}.mp4"
        return generate_test_video(
            tmp_path / "fixtures" / fname,
            duration=duration,
            vcodec=vcodec,
            acodec=acodec,
            color=color,
            freq=freq + counter["n"] * 50,
        )

    return _make


@pytest.fixture()
def db_manager(test_settings: Settings) -> DatabaseManager:
    db = DatabaseManager(test_settings.database_path)
    db.create_all()
    yield db
    db.dispose()


@pytest.fixture()
def recording_notifier(test_settings: Settings) -> RecordingTelegramNotifier:
    return RecordingTelegramNotifier(test_settings)


@pytest.fixture()
def mock_publisher() -> MockPublishingAdapter:
    return MockPublishingAdapter(behavior="succeed")


@pytest.fixture()
def engine(
    test_settings: Settings,
    db_manager: DatabaseManager,
    mock_publisher: MockPublishingAdapter,
    recording_notifier: RecordingTelegramNotifier,
) -> MigrationEngine:
    eng = MigrationEngine(
        settings=test_settings,
        db=db_manager,
        publisher=mock_publisher,
        notifier=recording_notifier,
        sleep_fn=lambda _: None,
    )
    eng.initialize()
    return eng


@pytest.fixture()
def api_client(
    test_settings: Settings,
    mock_publisher: MockPublishingAdapter,
    recording_notifier: RecordingTelegramNotifier,
) -> TestClient:
    app = create_app(
        settings=test_settings,
        publisher=mock_publisher,
        notifier=recording_notifier,
    )
    with TestClient(app) as client:
        yield client
