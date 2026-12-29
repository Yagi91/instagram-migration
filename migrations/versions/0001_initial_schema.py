"""Initial migration queue, system state, activity logs, and worker tasks schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-29 15:00:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "migration_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source_account", sa.String(length=128), nullable=False),
        sa.Column("source_shortcode", sa.String(length=128), nullable=False),
        sa.Column("source_url", sa.String(length=1024), nullable=True),
        sa.Column("original_caption", sa.Text(), nullable=False, server_default=""),
        sa.Column("destination_caption", sa.Text(), nullable=True),
        sa.Column("original_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("local_media_path", sa.String(length=1024), nullable=True),
        sa.Column("processed_media_path", sa.String(length=1024), nullable=True),
        sa.Column("media_sha256", sa.String(length=64), nullable=True),
        sa.Column("media_size", sa.BigInteger(), nullable=True),
        sa.Column("video_duration", sa.Float(), nullable=True),
        sa.Column("media_metadata_json", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("destination_post_id", sa.String(length=256), nullable=True),
        sa.Column("destination_post_url", sa.String(length=1024), nullable=True),
        sa.Column("destination_container_id", sa.String(length=256), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("manual_order", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("media_cleaned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source_account",
            "source_shortcode",
            name="uq_migration_source_account_shortcode",
        ),
    )
    op.create_index("ix_migration_records_source_account", "migration_records", ["source_account"])
    op.create_index("ix_migration_records_status", "migration_records", ["status"])
    op.create_index(
        "ix_migration_records_original_published_at",
        "migration_records",
        ["original_published_at"],
    )
    op.create_index("ix_migration_records_media_sha256", "migration_records", ["media_sha256"])
    op.create_index(
        "uq_migration_media_sha256_not_null",
        "migration_records",
        ["media_sha256"],
        unique=True,
        sqlite_where=sa.text("media_sha256 IS NOT NULL"),
    )
    op.create_index(
        "ix_migration_status_order",
        "migration_records",
        ["status", "manual_order", "original_published_at"],
    )

    op.create_table(
        "system_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("is_paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("pause_reason", sa.Text(), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active_migration_id", sa.Integer(), nullable=True),
        sa.Column("active_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "migration_ordering",
            sa.String(length=32),
            nullable=False,
            server_default="oldest_first",
        ),
        sa.Column("publishing_interval_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column(
            "preferred_publish_time",
            sa.String(length=8),
            nullable=False,
            server_default="10:00",
        ),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="Africa/Douala"),
        sa.Column("auto_publish_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_successful_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completion_notified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "activity_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False, server_default="INFO"),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("migration_id", sa.Integer(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_activity_logs_level", "activity_logs", ["level"])
    op.create_index("ix_activity_logs_event_type", "activity_logs", ["event_type"])
    op.create_index("ix_activity_logs_migration_id", "activity_logs", ["migration_id"])
    op.create_index("ix_activity_logs_created_at", "activity_logs", ["created_at"])

    op.create_table(
        "worker_tasks",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("task_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="QUEUED"),
        sa.Column("migration_id", sa.Integer(), nullable=True),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_worker_tasks_status", "worker_tasks", ["status"])


def downgrade() -> None:
    op.drop_table("worker_tasks")
    op.drop_table("activity_logs")
    op.drop_table("system_state")
    op.drop_table("migration_records")
