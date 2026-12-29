"""Validated application configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings validated at startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Runtime
    app_env: Literal["development", "testing", "production"] = "production"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    tz: str = "Africa/Douala"
    data_dir: Path = Path("/data")

    # Security & Authentication
    internal_api_token: str = Field(default="dev-internal-api-token-change-me-32chars")
    dashboard_admin_username: str = Field(default="admin", min_length=1)
    dashboard_admin_password: str = Field(default="change-me-dashboard-password", min_length=1)
    dashboard_session_secret: str = Field(default="dev-session-secret-change-me-32chars")
    credentials_encryption_key: str = ""
    dashboard_cookie_secure: bool = False
    dashboard_session_max_age_seconds: int = Field(default=43200, ge=300, le=604800)
    dashboard_login_max_attempts: int = Field(default=5, ge=1, le=50)
    dashboard_login_window_seconds: int = Field(default=900, ge=60, le=86400)
    dashboard_trust_proxy_headers: bool = False
    dashboard_public_url: str = ""

    # Accounts
    source_instagram_username: str = ""
    destination_instagram_account_id: str = ""
    destination_instagram_username: str = ""

    # Publishing
    publishing_provider: Literal["manual", "official_api", "upload_post", "webhook", "mock"] = "manual"
    auto_publish_enabled: bool = False

    # Official Instagram Content Publishing API (Meta Graph API)
    instagram_graph_api_version: str = "v27.0"
    instagram_graph_api_base_url: str = "https://graph.facebook.com"
    instagram_upload_base_url: str = "https://rupload.facebook.com"
    instagram_access_token: str = ""
    instagram_upload_mode: Literal["resumable", "video_url"] = "resumable"
    public_media_base_url: str = ""
    instagram_share_to_feed: bool = True
    instagram_container_poll_interval_seconds: int = Field(default=5, ge=1, le=60)
    instagram_container_poll_timeout_seconds: int = Field(default=300, ge=10, le=1800)

    # Third-Party Authorized Publishing (Upload-Post — no personal Meta Developer App required)
    upload_post_api_key: str = ""
    upload_post_profile_username: str = ""
    upload_post_api_base_url: str = "https://api.upload-post.com"
    upload_post_poll_interval_seconds: int = Field(default=5, ge=1, le=60)
    upload_post_poll_timeout_seconds: int = Field(default=300, ge=10, le=1800)

    # Optional HTTPS Webhook Bridge Publishing Provider
    publishing_webhook_url: str = ""
    publishing_webhook_status_url: str = ""
    publishing_webhook_secret: str = ""
    publishing_webhook_idempotent: bool = False
    publishing_webhook_poll_interval_seconds: int = Field(default=5, ge=1, le=60)
    publishing_webhook_poll_timeout_seconds: int = Field(default=180, ge=5, le=1800)
    publishing_webhook_callback_max_age_seconds: int = Field(default=300, ge=30, le=3600)

    # Optional Standard Outbound HTTP/HTTPS Proxy (disabled by default)
    outbound_proxy_enabled: bool = False
    outbound_proxy_url: str = ""
    outbound_proxy_timeout_seconds: float = Field(default=30.0, ge=5.0, le=300.0)

    # Scheduling & Queue
    publishing_interval_hours: int = Field(default=24, ge=1, le=720)
    preferred_publish_time: str = "10:00"
    migration_ordering: Literal["oldest_first", "newest_first", "manual"] = "oldest_first"

    # Caption transformations (disabled by default)
    caption_transform_enabled: bool = False
    caption_prefix: str = ""
    caption_suffix: str = ""
    caption_strip_hashtags: bool = False
    caption_max_length: int = Field(default=2200, ge=1, le=2200)

    # Media & Storage Retention
    min_free_disk_space_mb: int = Field(default=2048, ge=64)
    published_media_retention_days: int = Field(default=7, ge=1)
    log_retention_days: int = Field(default=30, ge=1)
    backup_retention_days: int = Field(default=30, ge=1)
    max_infra_retries: int = Field(default=3, ge=0, le=10)
    retry_base_delay_seconds: float = Field(default=5.0, ge=0.0, le=300.0)

    # Instaloader (optional authorized public acquisition)
    instaloader_enabled: bool = False
    instaloader_session_file: str = ""
    instaloader_request_delay_seconds: float = Field(default=5.0, ge=0.0, le=120.0)

    # Telegram Notifications & Admin Controls
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_authorized_admin_ids: str = ""
    telegram_webhook_secret: str = ""

    @field_validator("tz")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {value}") from exc
        return value

    @field_validator("preferred_publish_time")
    @classmethod
    def validate_publish_time(cls, value: str) -> str:
        parts = value.split(":")
        if len(parts) != 2:
            raise ValueError("preferred_publish_time must be in HH:MM format")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("preferred_publish_time must be a valid 24-hour HH:MM time")
        return f"{hour:02d}:{minute:02d}"

    @model_validator(mode="after")
    def validate_production_constraints(self) -> "Settings":
        if self.app_env == "production":
            weak_markers = ("replace-with-", "change-me", "changeme")
            if len(self.internal_api_token) < 16 or any(
                m in self.internal_api_token.lower() for m in weak_markers
            ):
                raise ValueError(
                    "INTERNAL_API_TOKEN must be a strong secret (>=16 chars) in production."
                )
            if len(self.dashboard_session_secret) < 16 or any(
                m in self.dashboard_session_secret.lower() for m in weak_markers
            ):
                raise ValueError(
                    "DASHBOARD_SESSION_SECRET must be a strong secret (>=16 chars) in production."
                )
            if any(m in self.dashboard_admin_password.lower() for m in weak_markers):
                raise ValueError(
                    "DASHBOARD_ADMIN_PASSWORD must be changed from placeholder in production."
                )

        # Validate trusted Meta & Upload-Post base URLs upfront so misconfiguration fails fast
        graph_parsed = urlparse(self.instagram_graph_api_base_url)
        if graph_parsed.scheme.lower() != "https" or (graph_parsed.hostname or "").lower() not in {
            "graph.facebook.com",
            "graph.instagram.com",
        }:
            raise ValueError(
                "INSTAGRAM_GRAPH_API_BASE_URL must use HTTPS on graph.facebook.com or graph.instagram.com."
            )
        upload_parsed = urlparse(self.instagram_upload_base_url)
        if upload_parsed.scheme.lower() != "https" or (upload_parsed.hostname or "").lower() not in {
            "rupload.facebook.com",
        }:
            raise ValueError(
                "INSTAGRAM_UPLOAD_BASE_URL must use HTTPS on rupload.facebook.com."
            )
        up_parsed = urlparse(self.upload_post_api_base_url)
        if up_parsed.scheme.lower() != "https" or (up_parsed.hostname or "").lower() not in {
            "api.upload-post.com",
        }:
            raise ValueError(
                "UPLOAD_POST_API_BASE_URL must use HTTPS on api.upload-post.com."
            )

        if self.publishing_provider == "official_api" and self.instagram_upload_mode == "video_url":
            if not self.public_media_base_url.strip():
                raise ValueError(
                    "PUBLIC_MEDIA_BASE_URL is required when INSTAGRAM_UPLOAD_MODE=video_url."
                )
        return self

    @property
    def database_dir(self) -> Path:
        return self.data_dir / "database"

    @property
    def database_path(self) -> Path:
        return self.database_dir / "migration.sqlite"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.database_path}"

    @property
    def imports_dir(self) -> Path:
        return self.data_dir / "imports"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def media_pending_dir(self) -> Path:
        return self.media_dir / "pending"

    @property
    def media_processed_dir(self) -> Path:
        return self.media_dir / "processed"

    @property
    def media_failed_dir(self) -> Path:
        return self.media_dir / "failed"

    @property
    def media_thumbnails_dir(self) -> Path:
        return self.media_dir / "thumbnails"

    @property
    def credentials_dir(self) -> Path:
        return self.data_dir / "credentials"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def authorized_telegram_admin_ids(self) -> set[int]:
        ids: set[int] = set()
        for raw in self.telegram_authorized_admin_ids.split(","):
            raw = raw.strip()
            if raw and raw.lstrip("-").isdigit():
                ids.add(int(raw))
        return ids

    def sensitive_values(self) -> list[str]:
        """Return configured secret strings for log/error scrubbing."""
        candidates = [
            self.internal_api_token,
            self.dashboard_admin_password,
            self.dashboard_session_secret,
            self.credentials_encryption_key,
            self.instagram_access_token,
            self.upload_post_api_key,
            self.publishing_webhook_secret,
            self.outbound_proxy_url,
            self.telegram_bot_token,
            self.telegram_webhook_secret,
        ]
        return [c for c in candidates if c and len(c) >= 6]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
