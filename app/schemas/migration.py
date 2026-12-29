"""Pydantic request/response schemas for all worker API endpoints."""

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
    media_sha256: Optional[str] = None
    media_size: Optional[int] = None
    video_duration: Optional[float] = None
    media_metadata: Optional[dict[str, Any]] = None
    status: str
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    destination_container_id: Optional[str] = None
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
    completion_percentage: float
    estimated_completion_at: Optional[datetime] = None
    free_disk_mb: float
    total_disk_mb: float
    disk_low: bool
    publishing_provider: str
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
        description="Path to an Instagram export ZIP archive or extracted folder under /data/imports (or absolute path in dev/test).",
    )
    source_account: Optional[str] = Field(
        default=None,
        description="Instagram username owning the source content. Falls back to SOURCE_INSTAGRAM_USERNAME.",
    )
    max_items: Optional[int] = Field(default=None, ge=1, le=5000)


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
        description="Explicit administrator override when AUTO_PUBLISH_ENABLED is false.",
    )
    migration_id: Optional[int] = Field(
        default=None,
        description="Optional specific migration ID to process instead of next in queue order.",
    )


class RunNextResponse(BaseModel):
    outcome: Literal[
        "published",
        "awaiting_approval",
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
    destination_post_id: Optional[str] = Field(
        default=None,
        description="Optional destination post ID when confirming manual publication.",
    )
    destination_post_url: Optional[str] = Field(
        default=None,
        description="Optional destination post URL when confirming manual publication.",
    )
    publish_now: bool = Field(
        default=False,
        description="If true and provider is automated, immediately publish via the configured provider.",
    )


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
