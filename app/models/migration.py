"""SQLAlchemy ORM models for the Instagram content migration system."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class MigrationStatus(StrEnum):
    """All lifecycle states for a video migration job."""

    PENDING = "PENDING"
    DOWNLOADING = "DOWNLOADING"
    DOWNLOADED = "DOWNLOADED"
    VALIDATING = "VALIDATING"
    READY = "READY"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    UPLOADING = "UPLOADING"
    VERIFYING = "VERIFYING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    PAUSED = "PAUSED"
    SKIPPED = "SKIPPED"


class WorkerJobStatus(StrEnum):
    """Lifecycle states for asynchronous HTTP-triggered worker tasks."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class MigrationRecord(Base):
    """Persistent migration queue record for a single Instagram video/Reel."""

    __tablename__ = "migration_records"
    __table_args__ = (
        UniqueConstraint(
            "source_account",
            "source_shortcode",
            name="uq_migration_source_account_shortcode",
        ),
        Index(
            "uq_migration_media_sha256_not_null",
            "media_sha256",
            unique=True,
            sqlite_where=text("media_sha256 IS NOT NULL"),
        ),
        Index("ix_migration_status_order", "status", "manual_order", "original_published_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_account: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_shortcode: Mapped[str] = mapped_column(String(128), nullable=False)
    source_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    original_caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    destination_caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    original_published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    local_media_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    processed_media_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    media_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    media_size: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    video_duration: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    media_metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=MigrationStatus.PENDING.value, index=True
    )
    destination_post_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    destination_post_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    destination_container_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)

    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    manual_order: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    media_cleaned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def effective_caption(self) -> str:
        """Return destination caption override if set, else original caption unchanged."""
        return (
            self.destination_caption
            if self.destination_caption is not None
            else self.original_caption
        )


class SystemState(Base):
    """Singleton state table holding global pause status, lock, and dynamic schedule settings."""

    __tablename__ = "system_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    is_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pause_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    active_migration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    active_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    migration_ordering: Mapped[str] = mapped_column(
        String(32), nullable=False, default="oldest_first"
    )
    publishing_interval_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    preferred_publish_time: Mapped[str] = mapped_column(String(8), nullable=False, default="10:00")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Africa/Douala")
    auto_publish_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    last_successful_published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completion_notified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class ActivityLog(Base):
    """Persistent audit and activity log for dashboard visibility and troubleshooting."""

    __tablename__ = "activity_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO", index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    migration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )


class WorkerTask(Base):
    """Persistent async task tracker so n8n can poll long-running operations without timeouts."""

    __tablename__ = "worker_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=WorkerJobStatus.QUEUED.value, index=True
    )
    migration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
