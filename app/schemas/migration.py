"""Pydantic request/response schemas for all worker API endpoints (Phase 1-3)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database_ok: bool
    database_journal_mode: str
    ffmpeg_ok: bool
    ffprobe_ok: bool
    disk_ok: bool
    free_disk_mb: float
    worker_paused: bool
    active_migration_id: Optional[int] = None


class MigrationRecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_account: str
    source_shortcode: str
    source_url: Optional[str] = None
    original_caption: str
    destination_caption: Optional[str] = None
    effective_caption: str
    original_published_at: Optional[datetime] = None
    local_media_path: Optional[str] = None
    processed_media_path: Optional[str] = None
    thumbnail_path: Optional[str] = None
    has_thumbnail: bool = False
    has_local_media: bool = False
    media_sha256: Optional[str] = None
    media_size: Optional[int] = None
    video_duration: Optional[float] = None
    media_metadata: Optional[dict[str, Any]] = None
    status: str
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    destination_container_id: Optional[str] = None
    external_job_id: Optional[str] = None
    external_job_status: Optional[str] = None
    external_submitted_at: Optional[datetime] = None
    attempts: int
    manual_order: Optional[int] = None
    last_error: Optional[str] = None
    last_error_code: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    published_at: Optional[datetime] = None


class MigrationListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[MigrationRecordOut]


class StatisticsResponse(BaseModel):
    total_discovered: int
    published: int
    remaining: int
    failed: int
    needs_review: int
    awaiting_approval: int
    paused_records: int
    skipped: int
    in_progress: int
    open_issues: int = 0
    completion_percentage: float
    estimated_completion_at: Optional[datetime] = None
    free_disk_mb: float
    total_disk_mb: float
    disk_low: bool
    publishing_provider: str
    is_automated_provider: bool = False
    auto_publish_enabled: bool
    is_paused: bool
    pause_reason: Optional[str] = None
    active_migration_id: Optional[int] = None
    migration_ordering: str
    publishing_interval_hours: int
    preferred_publish_time: str
    timezone: str
    next_scheduled_at: Optional[datetime] = None
    last_successful_published_at: Optional[datetime] = None
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    setup_completed: bool = False
    setup_step: int = 1
    proxy_enabled: bool = False


class StatusResponse(BaseModel):
    worker_status: Literal["idle", "running", "paused"]
    is_paused: bool
    pause_reason: Optional[str] = None
    active_migration_id: Optional[int] = None
    publishing_provider: str
    auto_publish_enabled: bool
    statistics: StatisticsResponse


class ScheduleDueResponse(BaseModel):
    is_due: bool
    reason: Literal["due", "not_yet_due", "paused", "busy", "empty_queue"]
    now_utc: datetime
    next_scheduled_at: Optional[datetime] = None
    publishing_interval_hours: int
    preferred_publish_time: str
    timezone: str
    remaining: int
    is_paused: bool
    active_migration_id: Optional[int] = None


class ImportRequest(BaseModel):
    method: Literal["export", "instaloader"] = "export"
    source_path: Optional[str] = Field(
        default=None,
        description="Path to an Instagram export ZIP archive or extracted folder under /data/imports.",
    )
    source_account: Optional[str] = Field(
        default=None,
        description="Instagram username or profile URL owning the source content.",
    )
    max_items: Optional[int] = Field(default=None, ge=1, le=5000)
    download_media: bool = Field(
        default=False,
        description="For instaloader discovery: False inventories only and downloads lazily when migrating.",
    )


class ImportResponse(BaseModel):
    method: str
    source_account: str
    discovered: int
    added: int
    duplicates_skipped: int
    errors: list[str] = Field(default_factory=list)


class RunNextRequest(BaseModel):
    force_publish: bool = Field(
        default=False,
        description="Explicit administrator override when AUTO_PUBLISH_ENABLED is false (never bypasses global pause).",
    )
    migration_id: Optional[int] = Field(
        default=None,
        description="Optional specific migration ID to process instead of next in queue order.",
    )


class RunNextResponse(BaseModel):
    outcome: Literal[
        "published",
        "awaiting_approval",
        "awaiting_callback",
        "paused",
        "empty_queue",
        "failed",
        "needs_review",
        "dry_run_ok",
        "busy",
        "auto_publish_disabled",
    ]
    message: str
    migration: Optional[MigrationRecordOut] = None


class ApproveRequest(BaseModel):
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    publish_now: bool = False


class ReconcileRequest(BaseModel):
    resolution: Literal["mark_published", "requeue", "skip"]
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    note: Optional[str] = None


class CaptionUpdateRequest(BaseModel):
    destination_caption: str = Field(..., max_length=2200)


class OrderUpdateRequest(BaseModel):
    manual_order: Optional[int] = Field(default=None, ge=0)


class PauseRequest(BaseModel):
    reason: str = Field(default="Paused manually by administrator", min_length=1, max_length=500)


class ResumeRequest(BaseModel):
    skip_auth_check: bool = Field(
        default=False,
        description="If false (default), verifies provider connection when resuming after an auth/restriction pause.",
    )


class ScheduleUpdateRequest(BaseModel):
    publishing_interval_hours: Optional[int] = Field(default=None, ge=1, le=720)
    preferred_publish_time: Optional[str] = None
    timezone: Optional[str] = None
    migration_ordering: Optional[Literal["oldest_first", "newest_first", "manual"]] = None
    auto_publish_enabled: Optional[bool] = None

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                ZoneInfo(v)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"Invalid timezone: {v}") from exc
        return v

    @field_validator("preferred_publish_time")
    @classmethod
    def _validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            parts = v.split(":")
            if len(parts) != 2 or not (
                parts[0].isdigit()
                and parts[1].isdigit()
                and 0 <= int(parts[0]) <= 23
                and 0 <= int(parts[1]) <= 59
            ):
                raise ValueError("preferred_publish_time must be HH:MM (24h)")
            return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
        return v


# --- Phase 3: Accounts, Source Discovery, Providers, Proxy, Action Required, Setup Wizard, Webhook Callback ---


class SourceAccountConfigRequest(BaseModel):
    source_input: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="Source Instagram username (@handle) or full profile URL.",
    )
    provider: Literal["export", "instaloader"] = "export"


class SourceDiscoverRequest(BaseModel):
    source_input: Optional[str] = Field(default=None, max_length=512)
    max_items: Optional[int] = Field(default=None, ge=1, le=5000)
    download_media: bool = Field(
        default=False,
        description="False (recommended) inventories videos only and downloads lazily per migration job.",
    )


class DestinationAccountConnectRequest(BaseModel):
    provider: Literal["manual", "official_api", "upload_post", "webhook", "mock"]
    username: str = Field(default="", max_length=128)
    account_identifier: str = Field(default="", max_length=256)
    access_token: Optional[str] = Field(default=None, max_length=4096)
    api_key: Optional[str] = Field(default=None, max_length=4096)
    profile_username: Optional[str] = Field(default=None, max_length=256)
    webhook_url: Optional[str] = Field(default=None, max_length=1024)
    webhook_status_url: Optional[str] = Field(default=None, max_length=1024)
    webhook_secret: Optional[str] = Field(default=None, max_length=1024)
    webhook_idempotent: Optional[bool] = None
    credential_expires_at: Optional[datetime] = None
    test_after_save: bool = True


class AccountConnectionOut(BaseModel):
    role: str
    username: str
    profile_url: Optional[str] = None
    provider: str
    account_identifier: Optional[str] = None
    auth_status: str
    has_credentials: bool = False
    credential_expires_at: Optional[datetime] = None
    last_connected_at: Optional[datetime] = None
    last_checked_at: Optional[datetime] = None
    last_discovery_at: Optional[datetime] = None
    last_error: Optional[str] = None
    restrictions: list[str] = Field(default_factory=list)
    required_action: Optional[str] = None
    reconnect_url: Optional[str] = None
    failed_acquisitions: int = 0
    total_discovered: int = 0
    already_migrated: int = 0
    remaining: int = 0


class AccountsOverviewResponse(BaseModel):
    source: AccountConnectionOut
    destination: AccountConnectionOut
    providers: list[dict[str, Any]]


class ConnectionTestResponse(BaseModel):
    role: str
    connected: bool
    auth_status: str
    provider: str
    message: str
    required_action: Optional[str] = None
    reconnect_url: Optional[str] = None
    account: AccountConnectionOut


class InterventionIssueOut(BaseModel):
    id: int
    category: str
    status: str
    affected_account: str
    migration_id: Optional[int] = None
    summary: str
    detail: str
    recommended_resolution: str
    action_options: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[str] = None


class InterventionIssueListResponse(BaseModel):
    open_count: int
    total: int
    items: list[InterventionIssueOut]


class ResolveIssueRequest(BaseModel):
    status: Literal["RESOLVED", "DISMISSED"] = "RESOLVED"
    note: Optional[str] = Field(default=None, max_length=500)


class ProxySettingsOut(BaseModel):
    enabled: bool
    proxy_configured: bool
    proxy_masked: str = ""
    timeout_seconds: float
    env_managed: bool = False


class ProxySettingsUpdateRequest(BaseModel):
    enabled: bool
    proxy_url: Optional[str] = Field(
        default=None,
        max_length=1024,
        description="Optional HTTP/HTTPS proxy URL (leave empty to keep stored encrypted URL).",
    )
    clear_proxy_url: bool = False
    timeout_seconds: float = Field(default=30.0, ge=5.0, le=300.0)


class ProxyTestResponse(BaseModel):
    ok: bool
    proxy: str
    status_code: Optional[int] = None
    latency_ms: float
    message: str


class TelegramSettingsOut(BaseModel):
    configured: bool
    bot_token_configured: bool
    chat_id: str = ""
    authorized_admin_ids: str = ""
    source: Literal["dashboard", "environment", "unconfigured"]


class TelegramSettingsUpdateRequest(BaseModel):
    bot_token: Optional[str] = Field(default=None, max_length=512)
    chat_id: Optional[str] = Field(default=None, max_length=64)
    authorized_admin_ids: Optional[str] = Field(default=None, max_length=256)
    clear_bot_token: bool = False


class SetupStepUpdateRequest(BaseModel):
    step: int = Field(..., ge=1, le=9)
    completed: Optional[bool] = None
    enable_auto_publish: Optional[bool] = None


class SetupStateResponse(BaseModel):
    setup_completed: bool
    setup_step: int
    steps: list[dict[str, Any]]
    diagnostics: dict[str, Any]


class WebhookCallbackRequest(BaseModel):
    external_job_id: str = Field(..., min_length=1, max_length=256)
    status: Literal["submitted", "processing", "published", "failed", "uncertain"]
    destination_post_id: Optional[str] = Field(default=None, max_length=256)
    destination_post_url: Optional[str] = Field(default=None, max_length=1024)
    error: Optional[str] = Field(default=None, max_length=1000)


class ActivityLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    level: str
    event_type: str
    migration_id: Optional[int] = None
    message: str
    details: Optional[dict[str, Any]] = None
    created_at: datetime


class ActivityLogListResponse(BaseModel):
    total: int
    items: list[ActivityLogOut]


class WorkerTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    task_type: str
    status: str
    migration_id: Optional[int] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None


class CleanupResponse(BaseModel):
    media_files_removed: int
    bytes_freed: int
    log_files_removed: int
    backup_files_removed: int


class BackupResponse(BaseModel):
    backup_path: str
    size_bytes: int
    sha256: str
    integrity_ok: bool
