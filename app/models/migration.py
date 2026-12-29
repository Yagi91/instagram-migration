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


class ExternalJobState(StrEnum):
    """Distinct asynchronous states returned by external publishing providers/webhooks."""

    SUBMITTED = "SUBMITTED"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"


class WorkerJobStatus(StrEnum):
    """Lifecycle states for asynchronous HTTP-triggered worker tasks."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class AccountAuthStatus(StrEnum):
    """Connection and authentication health states for source & destination accounts."""

    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    EXPIRED = "expired"
    VERIFICATION_REQUIRED = "verification_required"
    RESTRICTED = "restricted"
    ERROR = "error"


class IssueCategory(StrEnum):
    """Structured categories for the Action Required manual intervention center."""

    AUTH_EXPIRED = "AUTH_EXPIRED"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    ACCOUNT_RESTRICTED = "ACCOUNT_RESTRICTED"
    SOURCE_INACCESSIBLE = "SOURCE_INACCESSIBLE"
    UNCERTAIN_PUBLICATION = "UNCERTAIN_PUBLICATION"
    INVALID_MEDIA = "INVALID_MEDIA"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    LOW_DISK_SPACE = "LOW_DISK_SPACE"
    PROXY_ERROR = "PROXY_ERROR"


class IssueStatus(StrEnum):
    """Lifecycle status for an Action Required issue."""

    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    DISMISSED = "DISMISSED"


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
    thumbnail_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    remote_media_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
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
    external_job_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True, index=True)
    external_job_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    external_submitted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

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
    """Singleton state table holding pause status, lock, dynamic settings, proxy & wizard state."""

    __tablename__ = "system_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    is_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pause_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    active_migration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    active_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    active_provider: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    migration_ordering: Mapped[str] = mapped_column(
        String(32), nullable=False, default="oldest_first"
    )
    publishing_interval_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    preferred_publish_time: Mapped[str] = mapped_column(String(8), nullable=False, default="10:00")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Africa/Douala")
    auto_publish_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # First-time setup wizard state
    setup_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    setup_step: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # Optional outbound HTTP/HTTPS proxy settings (encrypted at rest)
    proxy_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proxy_url_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    proxy_timeout_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=30.0)

    # Dashboard-configurable Telegram notification overrides (token encrypted at rest)
    telegram_bot_token_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    telegram_chat_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    telegram_authorized_admin_ids: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)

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


class AccountConnection(Base):
    """Persistent source & destination account state with encrypted credentials at rest."""

    __tablename__ = "account_connections"
    __table_args__ = (UniqueConstraint("role", name="uq_account_connection_role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # source | destination
    username: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    profile_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    account_identifier: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)

    auth_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AccountAuthStatus.DISCONNECTED.value
    )
    # Fernet-encrypted JSON blob holding tokens/API keys/session data (NEVER returned raw)
    credentials_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    credential_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_discovery_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    restrictions_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    required_action: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failed_acquisitions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    extra_metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class InterventionIssue(Base):
    """Persistent Action Required issue requiring administrator attention."""

    __tablename__ = "intervention_issues"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=IssueStatus.OPEN.value, index=True
    )
    affected_account: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    migration_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    summary: Mapped[str] = mapped_column(String(256), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    recommended_resolution: Mapped[str] = mapped_column(Text, nullable=False, default="")
    action_options_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolved_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)


class WebhookCallbackNonce(Base):
    """Persistent replay-protection table for authenticated publishing webhook callbacks."""

    __tablename__ = "webhook_callback_nonces"

    nonce: Mapped[str] = mapped_column(String(128), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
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
