"""Phase 3 schema: account_connections, intervention_issues, webhook nonces, thumbnails, lazy download, proxy & wizard state.

Revision ID: 0002_phase3_accounts_issues
Revises: 0001_initial_schema
Create Date: 2026-12-29 20:55:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_phase3_accounts_issues"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend migration_records with thumbnails, lazy remote media URL, and external job tracking
    with op.batch_alter_table("migration_records") as batch:
        batch.add_column(sa.Column("thumbnail_path", sa.String(length=1024), nullable=True))
        batch.add_column(sa.Column("remote_media_url", sa.String(length=2048), nullable=True))
        batch.add_column(sa.Column("external_job_id", sa.String(length=256), nullable=True))
        batch.add_column(sa.Column("external_job_status", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("external_submitted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_migration_records_external_job_id", ["external_job_id"])

    # 2. Extend system_state with active_provider, wizard progress, proxy, and encrypted Telegram overrides
    with op.batch_alter_table("system_state") as batch:
        batch.add_column(
            sa.Column("active_provider", sa.String(length=32), nullable=False, server_default="manual")
        )
        batch.add_column(
            sa.Column("setup_completed", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(
            sa.Column("setup_step", sa.Integer(), nullable=False, server_default="1")
        )
        batch.add_column(
            sa.Column("proxy_enabled", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("proxy_url_encrypted", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column("proxy_timeout_seconds", sa.Float(), nullable=False, server_default="30.0")
        )
        batch.add_column(sa.Column("telegram_bot_token_encrypted", sa.Text(), nullable=True))
        batch.add_column(sa.Column("telegram_chat_id", sa.String(length=64), nullable=True))
        batch.add_column(
            sa.Column("telegram_authorized_admin_ids", sa.String(length=256), nullable=True)
        )

    # 3. Create account_connections table
    op.create_table(
        "account_connections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("username", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("profile_url", sa.String(length=512), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False, server_default="manual"),
        sa.Column("account_identifier", sa.String(length=256), nullable=True),
        sa.Column("auth_status", sa.String(length=32), nullable=False, server_default="disconnected"),
        sa.Column("credentials_encrypted", sa.Text(), nullable=True),
        sa.Column("credential_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_discovery_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("restrictions_json", sa.Text(), nullable=True),
        sa.Column("required_action", sa.Text(), nullable=True),
        sa.Column("failed_acquisitions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("extra_metadata_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("role", name="uq_account_connection_role"),
    )
    op.create_index("ix_account_connections_role", "account_connections", ["role"])

    # 4. Create intervention_issues table (Action Required Center)
    op.create_table(
        "intervention_issues",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="OPEN"),
        sa.Column("affected_account", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("migration_id", sa.Integer(), nullable=True),
        sa.Column("summary", sa.String(length=256), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("recommended_resolution", sa.Text(), nullable=False, server_default=""),
        sa.Column("action_options_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_intervention_issues_category", "intervention_issues", ["category"])
    op.create_index("ix_intervention_issues_status", "intervention_issues", ["status"])
    op.create_index("ix_intervention_issues_migration_id", "intervention_issues", ["migration_id"])
    op.create_index("ix_intervention_issues_created_at", "intervention_issues", ["created_at"])

    # 5. Create webhook_callback_nonces table (Replay protection)
    op.create_table(
        "webhook_callback_nonces",
        sa.Column("nonce", sa.String(length=128), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("nonce"),
    )
    op.create_index(
        "ix_webhook_callback_nonces_received_at", "webhook_callback_nonces", ["received_at"]
    )


def downgrade() -> None:
    op.drop_table("webhook_callback_nonces")
    op.drop_table("intervention_issues")
    op.drop_table("account_connections")

    with op.batch_alter_table("system_state") as batch:
        batch.drop_column("telegram_authorized_admin_ids")
        batch.drop_column("telegram_chat_id")
        batch.drop_column("telegram_bot_token_encrypted")
        batch.drop_column("proxy_timeout_seconds")
        batch.drop_column("proxy_url_encrypted")
        batch.drop_column("proxy_enabled")
        batch.drop_column("setup_step")
        batch.drop_column("setup_completed")
        batch.drop_column("active_provider")

    with op.batch_alter_table("migration_records") as batch:
        batch.drop_index("ix_migration_records_external_job_id")
        batch.drop_column("external_submitted_at")
        batch.drop_column("external_job_status")
        batch.drop_column("external_job_id")
        batch.drop_column("remote_media_url")
        batch.drop_column("thumbnail_path")
