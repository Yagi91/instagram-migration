"""Queue management, atomic state transitions, accounts, intervention issues, locking, and crash recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import asc, case, delete, desc, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConcurrentExecutionError, MigrationPausedError
from app.core.logging import sanitize_text
from app.core.network import sanitize_url_for_logs
from app.database.session import DatabaseManager
from app.models.migration import (
    AccountAuthStatus,
    AccountConnection,
    ActivityLog,
    InterventionIssue,
    IssueCategory,
    IssueStatus,
    MigrationRecord,
    MigrationStatus,
    SystemState,
    WebhookCallbackNonce,
    utcnow,
)

logger = logging.getLogger(__name__)

# Statuses considered eligible to be picked for next processing
ELIGIBLE_RUN_STATUSES = (
    MigrationStatus.PENDING.value,
    MigrationStatus.DOWNLOADED.value,
    MigrationStatus.READY.value,
)

# Statuses representing in-flight work
IN_PROGRESS_STATUSES = (
    MigrationStatus.DOWNLOADING.value,
    MigrationStatus.VALIDATING.value,
    MigrationStatus.UPLOADING.value,
    MigrationStatus.VERIFYING.value,
)

# Statuses counted as "remaining" (not yet published or skipped)
REMAINING_STATUSES = (
    MigrationStatus.PENDING.value,
    MigrationStatus.DOWNLOADING.value,
    MigrationStatus.DOWNLOADED.value,
    MigrationStatus.VALIDATING.value,
    MigrationStatus.READY.value,
    MigrationStatus.AWAITING_APPROVAL.value,
    MigrationStatus.UPLOADING.value,
    MigrationStatus.VERIFYING.value,
    MigrationStatus.PAUSED.value,
)

AUTOMATED_PROVIDERS = frozenset({"official_api", "upload_post", "webhook", "mock"})


class QueueService:
    """Handles SQLite-backed migration queue, accounts, issues, locking, and crash recovery."""

    def __init__(
        self,
        db: DatabaseManager,
        settings: Settings,
        clock_fn=utcnow,
    ) -> None:
        self.db = db
        self.settings = settings
        self._clock = clock_fn

    def _sanitize(self, message: str) -> str:
        return sanitize_url_for_logs(sanitize_text(message, self.settings.sensitive_values()))

    def ensure_system_state(self, session: Session) -> SystemState:
        """Fetch or initialize the singleton SystemState row."""
        state = session.get(SystemState, 1)
        if state is None:
            now = self._clock()
            state = SystemState(
                id=1,
                is_paused=False,
                active_provider=self.settings.publishing_provider,
                migration_ordering=self.settings.migration_ordering,
                publishing_interval_hours=self.settings.publishing_interval_hours,
                preferred_publish_time=self.settings.preferred_publish_time,
                timezone=self.settings.tz,
                auto_publish_enabled=self.settings.auto_publish_enabled,
                setup_completed=False,
                setup_step=1,
                proxy_enabled=self.settings.outbound_proxy_enabled,
                proxy_timeout_seconds=self.settings.outbound_proxy_timeout_seconds,
                updated_at=now,
            )
            session.add(state)
            session.flush()
        return state

    def ensure_account_connection(self, session: Session, role: str) -> AccountConnection:
        """Fetch or initialize the persistent source or destination AccountConnection row."""
        conn = session.scalar(select(AccountConnection).where(AccountConnection.role == role))
        if conn is not None:
            return conn

        now = self._clock()
        if role == "source":
            handle = self.settings.source_instagram_username.strip().lstrip("@")
            conn = AccountConnection(
                role="source",
                username=handle,
                profile_url=f"https://www.instagram.com/{handle}/" if handle else None,
                provider="instaloader" if self.settings.instaloader_enabled else "export",
                account_identifier=handle or None,
                auth_status=(
                    AccountAuthStatus.CONNECTED.value
                    if handle
                    else AccountAuthStatus.DISCONNECTED.value
                ),
                created_at=now,
                updated_at=now,
            )
        else:
            state = self.ensure_system_state(session)
            provider = state.active_provider or self.settings.publishing_provider
            handle = self.settings.destination_instagram_username.strip().lstrip("@")
            acct_id = (
                self.settings.upload_post_profile_username
                if provider == "upload_post"
                else self.settings.destination_instagram_account_id
            ) or handle
            has_env_auth = (
                provider in ("manual", "mock")
                or (provider == "official_api" and bool(self.settings.instagram_access_token and acct_id))
                or (provider == "upload_post" and bool(self.settings.upload_post_api_key and acct_id))
                or (provider == "webhook" and bool(self.settings.publishing_webhook_url))
            )
            conn = AccountConnection(
                role="destination",
                username=handle,
                profile_url=f"https://www.instagram.com/{handle}/" if handle else None,
                provider=provider,
                account_identifier=acct_id or None,
                auth_status=(
                    AccountAuthStatus.CONNECTED.value
                    if has_env_auth
                    else AccountAuthStatus.DISCONNECTED.value
                ),
                created_at=now,
                updated_at=now,
            )
        session.add(conn)
        session.flush()
        return conn

    def log_activity(
        self,
        session: Session,
        *,
        event_type: str,
        message: str,
        level: str = "INFO",
        migration_id: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> ActivityLog:
        safe_msg = self._sanitize(message)
        safe_details = (
            self._sanitize(json.dumps(details, default=str))
            if details
            else None
        )
        entry = ActivityLog(
            level=level.upper(),
            event_type=event_type,
            migration_id=migration_id,
            message=safe_msg,
            details_json=safe_details,
            created_at=self._clock(),
        )
        session.add(entry)
        return entry

    # --- Action Required (Manual Intervention Issues) ---

    def open_issue(
        self,
        session: Session,
        *,
        category: IssueCategory,
        affected_account: str,
        summary: str,
        detail: str,
        recommended_resolution: str,
        migration_id: Optional[int] = None,
        action_options: Optional[list[str]] = None,
    ) -> InterventionIssue:
        """Create or update an open Action Required issue (deduplicated per category + migration)."""
        stmt = select(InterventionIssue).where(
            InterventionIssue.status == IssueStatus.OPEN.value,
            InterventionIssue.category == category.value,
        )
        if migration_id is not None:
            stmt = stmt.where(InterventionIssue.migration_id == migration_id)
        else:
            stmt = stmt.where(
                InterventionIssue.migration_id.is_(None),
                InterventionIssue.affected_account == affected_account,
            )

        existing = session.scalar(stmt)
        now = self._clock()
        safe_detail = self._sanitize(detail)
        safe_summary = self._sanitize(summary)[:250]
        options_json = json.dumps(action_options or [])

        if existing is not None:
            existing.summary = safe_summary
            existing.detail = safe_detail
            existing.recommended_resolution = recommended_resolution
            existing.action_options_json = options_json
            existing.updated_at = now
            session.flush()
            return existing

        issue = InterventionIssue(
            category=category.value,
            status=IssueStatus.OPEN.value,
            affected_account=affected_account,
            migration_id=migration_id,
            summary=safe_summary,
            detail=safe_detail,
            recommended_resolution=recommended_resolution,
            action_options_json=options_json,
            created_at=now,
            updated_at=now,
        )
        session.add(issue)
        session.flush()
        return issue

    def resolve_issue(
        self,
        session: Session,
        issue_id: int,
        *,
        new_status: IssueStatus = IssueStatus.RESOLVED,
        actor: str = "administrator",
        note: Optional[str] = None,
    ) -> InterventionIssue:
        issue = session.get(InterventionIssue, issue_id)
        if issue is None:
            raise KeyError(f"Intervention issue #{issue_id} not found")
        now = self._clock()
        issue.status = new_status.value
        issue.resolved_at = now
        issue.resolved_by = actor
        if note:
            issue.detail = f"{issue.detail}\n[{actor}]: {self._sanitize(note)}"
        issue.updated_at = now
        self.log_activity(
            session,
            level="INFO",
            event_type="ISSUE_RESOLVED",
            migration_id=issue.migration_id,
            message=f"Issue #{issue.id} ({issue.category}) marked {new_status.value} by {actor}.",
        )
        session.flush()
        return issue

    def resolve_open_issues(
        self,
        session: Session,
        *,
        categories: Optional[tuple[str, ...]] = None,
        migration_id: Optional[int] = None,
        actor: str = "system",
    ) -> int:
        """Auto-resolve matching OPEN issues once their underlying condition is fixed."""
        stmt = select(InterventionIssue).where(InterventionIssue.status == IssueStatus.OPEN.value)
        if categories:
            stmt = stmt.where(InterventionIssue.category.in_(categories))
        if migration_id is not None:
            stmt = stmt.where(InterventionIssue.migration_id == migration_id)
        issues = list(session.scalars(stmt))
        now = self._clock()
        for issue in issues:
            issue.status = IssueStatus.RESOLVED.value
            issue.resolved_at = now
            issue.resolved_by = actor
            issue.updated_at = now
        return len(issues)

    # --- Webhook Callback Replay Protection ---

    def claim_webhook_nonce(self, session: Session, nonce: str) -> bool:
        """Atomically record a callback nonce; returns False if already seen (replay)."""
        now = self._clock()
        cutoff = now - timedelta(hours=24)
        session.execute(
            delete(WebhookCallbackNonce).where(WebhookCallbackNonce.received_at < cutoff)
        )
        existing = session.get(WebhookCallbackNonce, nonce)
        if existing is not None:
            return False
        try:
            with session.begin_nested():
                session.add(WebhookCallbackNonce(nonce=nonce, received_at=now))
                session.flush()
            return True
        except IntegrityError:
            return False

    # --- Crash Recovery ---

    def recover_after_crash(self) -> dict[str, int]:
        """Recover records interrupted by a previous unexpected worker shutdown.

        - UPLOADING or VERIFYING (without pending webhook callback) -> NEEDS_REVIEW + open issue
          (publication may have succeeded; NEVER auto-upload again!)
        - DOWNLOADING or VALIDATING -> DOWNLOADED/PENDING safely
        - Clears stale active_migration_id lock in SystemState.
        """
        recovered_review = 0
        recovered_requeued = 0

        with self.db.session_scope() as session:
            state = self.ensure_system_state(session)
            self.ensure_account_connection(session, "source")
            self.ensure_account_connection(session, "destination")

            # 1. Records that might have been published during crash -> NEEDS_REVIEW
            uncertain_rows = list(
                session.scalars(
                    select(MigrationRecord).where(
                        MigrationRecord.status.in_(
                            (MigrationStatus.UPLOADING.value, MigrationStatus.VERIFYING.value)
                        )
                    )
                )
            )
            for rec in uncertain_rows:
                # Preserve legitimately waiting async webhook callbacks in VERIFYING so callbacks still land
                if (
                    rec.status == MigrationStatus.VERIFYING.value
                    and rec.external_job_id
                    and rec.external_job_status in ("SUBMITTED", "PROCESSING")
                ):
                    continue
                prev = rec.status
                rec.status = MigrationStatus.NEEDS_REVIEW.value
                rec.last_error_code = "CRASH_RECOVERY_UNCERTAIN"
                rec.last_error = (
                    f"Worker restarted while record was in {prev} state. "
                    "Verify whether the video was already published on the destination account "
                    "and reconcile manually before re-attempting."
                )
                rec.updated_at = self._clock()
                self.open_issue(
                    session,
                    category=IssueCategory.UNCERTAIN_PUBLICATION,
                    affected_account=rec.source_account,
                    migration_id=rec.id,
                    summary=f"Uncertain publication after restart (#{rec.id} {rec.source_shortcode})",
                    detail=rec.last_error,
                    recommended_resolution=(
                        "Check your destination Instagram profile. If the video is live, mark Published; "
                        "otherwise requeue or skip."
                    ),
                    action_options=["reconcile_published", "reconcile_requeue", "skip"],
                )
                self.log_activity(
                    session,
                    level="WARNING",
                    event_type="CRASH_RECOVERY",
                    migration_id=rec.id,
                    message=f"Marked record #{rec.id} ({rec.source_shortcode}) as NEEDS_REVIEW after crash during {prev}.",
                )
                recovered_review += 1

            # 2. Records interrupted before upload -> safely return to DOWNLOADED/PENDING
            pre_upload_rows = list(
                session.scalars(
                    select(MigrationRecord).where(
                        MigrationRecord.status.in_(
                            (MigrationStatus.DOWNLOADING.value, MigrationStatus.VALIDATING.value)
                        )
                    )
                )
            )
            for rec in pre_upload_rows:
                prev = rec.status
                rec.status = (
                    MigrationStatus.DOWNLOADED.value
                    if rec.local_media_path
                    else MigrationStatus.PENDING.value
                )
                rec.last_error = f"Recovered from worker restart during {prev}."
                rec.updated_at = self._clock()
                self.log_activity(
                    session,
                    level="INFO",
                    event_type="CRASH_RECOVERY",
                    migration_id=rec.id,
                    message=f"Reset record #{rec.id} ({rec.source_shortcode}) from {prev} to {rec.status}.",
                )
                recovered_requeued += 1

            # 3. Release any stale active lock
            if state.active_migration_id is not None:
                stale_id = state.active_migration_id
                state.active_migration_id = None
                state.active_started_at = None
                state.updated_at = self._clock()
                self.log_activity(
                    session,
                    level="WARNING",
                    event_type="CRASH_RECOVERY",
                    migration_id=stale_id,
                    message=f"Cleared stale active job lock for record #{stale_id} on startup.",
                )

        return {
            "needs_review": recovered_review,
            "requeued": recovered_requeued,
        }

    # --- Queue Operations ---

    def add_record_if_unique(
        self,
        session: Session,
        *,
        source_account: str,
        source_shortcode: str,
        source_url: Optional[str],
        original_caption: str,
        original_published_at: Optional[datetime],
        local_media_path: Optional[str],
        media_sha256: Optional[str],
        media_size: Optional[int],
        video_duration: Optional[float] = None,
        remote_media_url: Optional[str] = None,
        thumbnail_path: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        initial_status: MigrationStatus = MigrationStatus.DOWNLOADED,
    ) -> tuple[Optional[MigrationRecord], bool]:
        """Insert a migration record if neither (source_account, source_shortcode) nor media_sha256 exists."""
        existing_shortcode = session.scalar(
            select(MigrationRecord).where(
                MigrationRecord.source_account == source_account,
                MigrationRecord.source_shortcode == source_shortcode,
            )
        )
        if existing_shortcode is not None:
            # Refresh remote_media_url if newly discovered for a still-PENDING record
            if (
                remote_media_url
                and not existing_shortcode.local_media_path
                and existing_shortcode.status == MigrationStatus.PENDING.value
            ):
                existing_shortcode.remote_media_url = remote_media_url
                existing_shortcode.updated_at = self._clock()
            return existing_shortcode, False

        if media_sha256:
            existing_hash = session.scalar(
                select(MigrationRecord).where(MigrationRecord.media_sha256 == media_sha256)
            )
            if existing_hash is not None:
                return existing_hash, False

        now = self._clock()
        record = MigrationRecord(
            source_account=source_account,
            source_shortcode=source_shortcode,
            source_url=source_url,
            original_caption=original_caption,
            original_published_at=original_published_at,
            local_media_path=local_media_path,
            remote_media_url=remote_media_url,
            thumbnail_path=thumbnail_path,
            media_sha256=media_sha256,
            media_size=media_size,
            video_duration=video_duration,
            media_metadata_json=json.dumps(metadata) if metadata else None,
            status=initial_status.value,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        try:
            with session.begin_nested():
                session.add(record)
                session.flush()
            state = self.ensure_system_state(session)
            state.completion_notified = False
            return record, True
        except IntegrityError:
            return None, False

    def _order_clauses(self, ordering: str) -> list[Any]:
        if ordering == "newest_first":
            return [
                case((MigrationRecord.original_published_at.is_(None), 1), else_=0),
                desc(MigrationRecord.original_published_at),
                desc(MigrationRecord.id),
            ]
        if ordering == "manual":
            return [
                case((MigrationRecord.manual_order.is_(None), 1), else_=0),
                asc(MigrationRecord.manual_order),
                case((MigrationRecord.original_published_at.is_(None), 1), else_=0),
                asc(MigrationRecord.original_published_at),
                asc(MigrationRecord.id),
            ]
        return [
            case((MigrationRecord.original_published_at.is_(None), 1), else_=0),
            asc(MigrationRecord.original_published_at),
            asc(MigrationRecord.id),
        ]

    def select_next_eligible(
        self,
        session: Session,
        *,
        ordering: Optional[str] = None,
        migration_id: Optional[int] = None,
    ) -> Optional[MigrationRecord]:
        """Select the next eligible record according to configured ordering (read-only)."""
        state = self.ensure_system_state(session)
        active_ordering = ordering or state.migration_ordering

        if migration_id is not None:
            rec = session.get(MigrationRecord, migration_id)
            if rec and rec.status in ELIGIBLE_RUN_STATUSES:
                return rec
            return None

        stmt = (
            select(MigrationRecord)
            .where(MigrationRecord.status.in_(ELIGIBLE_RUN_STATUSES))
            .order_by(*self._order_clauses(active_ordering))
            .limit(1)
        )
        return session.scalar(stmt)

    def acquire_job_lock(
        self,
        *,
        migration_id: Optional[int] = None,
        allow_when_paused: bool = False,
    ) -> Optional[int]:
        """Atomically claim the next eligible migration job using an IMMEDIATE SQLite lock."""
        session = self.db.session_factory()
        try:
            session.execute(text("BEGIN IMMEDIATE"))
            state = self.ensure_system_state(session)

            if state.is_paused and not allow_when_paused:
                session.rollback()
                raise MigrationPausedError(
                    state.pause_reason or "Migration is currently paused."
                )

            if state.active_migration_id is not None:
                active_id = state.active_migration_id
                session.rollback()
                raise ConcurrentExecutionError(
                    f"Another migration job (#{active_id}) is already active."
                )

            record = self.select_next_eligible(session, migration_id=migration_id)
            if record is None:
                session.commit()
                return None

            now = self._clock()
            state.active_migration_id = record.id
            state.active_started_at = now
            state.updated_at = now

            record.status = (
                MigrationStatus.DOWNLOADING.value
                if not record.local_media_path
                else MigrationStatus.VALIDATING.value
            )
            record.updated_at = now
            session.commit()
            return record.id
        except Exception:
            if session.in_transaction():
                session.rollback()
            raise
        finally:
            session.close()

    def release_job_lock(self, migration_id: Optional[int] = None) -> None:
        """Release the active job lock atomically."""
        with self.db.session_scope() as session:
            state = self.ensure_system_state(session)
            if migration_id is None or state.active_migration_id == migration_id:
                state.active_migration_id = None
                state.active_started_at = None
                state.updated_at = self._clock()

    def transition_status(
        self,
        migration_id: int,
        new_status: MigrationStatus,
        *,
        last_error: Optional[str] = None,
        last_error_code: Optional[str] = None,
        clear_error: bool = False,
        increment_attempts: bool = False,
        destination_post_id: Optional[str] = None,
        destination_post_url: Optional[str] = None,
        destination_container_id: Optional[str] = None,
        external_job_id: Optional[str] = None,
        external_job_status: Optional[str] = None,
        external_submitted_at: Optional[datetime] = None,
        processed_media_path: Optional[str] = None,
        local_media_path: Optional[str] = None,
        thumbnail_path: Optional[str] = None,
        media_sha256: Optional[str] = None,
        video_duration: Optional[float] = None,
        media_size: Optional[int] = None,
        media_metadata: Optional[dict[str, Any]] = None,
        published_at: Optional[datetime] = None,
    ) -> MigrationRecord:
        """Atomically transition a migration record's state and associated fields."""
        with self.db.session_scope() as session:
            rec = session.get(MigrationRecord, migration_id)
            if rec is None:
                raise KeyError(f"Migration record #{migration_id} not found")

            rec.status = new_status.value
            if increment_attempts:
                rec.attempts += 1
            if clear_error:
                rec.last_error = None
                rec.last_error_code = None
            elif last_error is not None:
                rec.last_error = self._sanitize(last_error)
            if last_error_code is not None:
                rec.last_error_code = last_error_code
            if destination_post_id is not None:
                rec.destination_post_id = destination_post_id
            if destination_post_url is not None:
                rec.destination_post_url = destination_post_url
            if destination_container_id is not None:
                rec.destination_container_id = destination_container_id
            if external_job_id is not None:
                rec.external_job_id = external_job_id
            if external_job_status is not None:
                rec.external_job_status = external_job_status
            if external_submitted_at is not None:
                rec.external_submitted_at = external_submitted_at
            if processed_media_path is not None:
                rec.processed_media_path = processed_media_path
            if local_media_path is not None:
                rec.local_media_path = local_media_path
            if thumbnail_path is not None:
                rec.thumbnail_path = thumbnail_path
            if media_sha256 is not None:
                rec.media_sha256 = media_sha256
            if video_duration is not None:
                rec.video_duration = video_duration
            if media_size is not None:
                rec.media_size = media_size
            if media_metadata is not None:
                rec.media_metadata_json = json.dumps(media_metadata)
            if published_at is not None:
                rec.published_at = published_at
            rec.updated_at = self._clock()
            session.flush()
            return rec

    def pause_system(
        self,
        *,
        reason: str,
        actor: str = "administrator",
        migration_id: Optional[int] = None,
    ) -> SystemState:
        """Pause global migration publishing atomically and record activity."""
        safe_reason = self._sanitize(reason)
        with self.db.session_scope() as session:
            state = self.ensure_system_state(session)
            now = self._clock()
            state.is_paused = True
            state.pause_reason = safe_reason
            state.paused_at = now
            state.last_error = safe_reason
            state.last_error_at = now
            state.updated_at = now
            self.log_activity(
                session,
                level="WARNING",
                event_type="MIGRATION_PAUSED",
                migration_id=migration_id,
                message=f"Migration paused by {actor}: {safe_reason}",
            )
            session.flush()
            return state

    def resume_system(self, *, actor: str = "administrator") -> SystemState:
        """Resume global migration publishing and unpause PAUSED records back to READY/PENDING."""
        with self.db.session_scope() as session:
            state = self.ensure_system_state(session)
            now = self._clock()
            state.is_paused = False
            state.pause_reason = None
            state.paused_at = None
            state.updated_at = now

            paused_records = list(
                session.scalars(
                    select(MigrationRecord).where(
                        MigrationRecord.status == MigrationStatus.PAUSED.value
                    )
                )
            )
            for rec in paused_records:
                rec.status = (
                    MigrationStatus.READY.value
                    if rec.local_media_path
                    else MigrationStatus.PENDING.value
                )
                rec.updated_at = now

            self.log_activity(
                session,
                level="INFO",
                event_type="MIGRATION_RESUMED",
                message=f"Migration resumed by {actor} ({len(paused_records)} paused record(s) re-enabled).",
            )
            session.flush()
            return state

    def compute_schedule_window(
        self,
        state: SystemState,
        *,
        remaining: int,
        now_utc: Optional[datetime] = None,
    ) -> tuple[bool, str, Optional[datetime]]:
        """Evaluate whether a scheduled migration run is due right now based on dashboard settings."""
        now = now_utc or self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        if state.is_paused:
            return False, "paused", None
        if state.active_migration_id is not None:
            return False, "busy", None
        if remaining <= 0:
            return False, "empty_queue", None

        tz = ZoneInfo(state.timezone)
        now_local = now.astimezone(tz)
        interval_hours = max(int(state.publishing_interval_hours), 1)
        hour, minute = (int(p) for p in state.preferred_publish_time.split(":"))
        today_anchor = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)

        last_pub = state.last_successful_published_at
        if last_pub is None:
            if now_local >= today_anchor:
                return True, "due", today_anchor.astimezone(timezone.utc)
            return False, "not_yet_due", today_anchor.astimezone(timezone.utc)

        if last_pub.tzinfo is None:
            last_pub = last_pub.replace(tzinfo=timezone.utc)
        last_pub_local = last_pub.astimezone(tz)

        if 24 % interval_hours == 0:
            min_next_local = last_pub_local + timedelta(hours=interval_hours) - timedelta(minutes=15)
            slot = min_next_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            while slot > min_next_local:
                slot -= timedelta(hours=interval_hours)
            while slot < min_next_local:
                slot += timedelta(hours=interval_hours)
            next_utc = slot.astimezone(timezone.utc)
        else:
            next_utc = last_pub + timedelta(hours=interval_hours)

        if now >= next_utc:
            return True, "due", next_utc
        return False, "not_yet_due", next_utc

    def evaluate_schedule_due(self, session: Session, *, now_utc: Optional[datetime] = None) -> dict[str, Any]:
        """Return structured due status for n8n's heartbeat trigger."""
        now = now_utc or self._clock()
        state = self.ensure_system_state(session)
        eligible_count = int(
            session.scalar(
                select(func.count(MigrationRecord.id)).where(
                    MigrationRecord.status.in_(ELIGIBLE_RUN_STATUSES)
                )
            )
            or 0
        )
        is_due, reason, next_scheduled = self.compute_schedule_window(
            state, remaining=eligible_count, now_utc=now
        )
        return {
            "is_due": is_due,
            "reason": reason,
            "now_utc": now,
            "next_scheduled_at": next_scheduled,
            "publishing_interval_hours": state.publishing_interval_hours,
            "preferred_publish_time": state.preferred_publish_time,
            "timezone": state.timezone,
            "remaining": eligible_count,
            "is_paused": state.is_paused,
            "active_migration_id": state.active_migration_id,
        }

    def compute_statistics(
        self,
        session: Session,
        *,
        free_disk_mb: float,
        total_disk_mb: float,
        disk_low: bool,
    ) -> dict[str, Any]:
        """Aggregate queue metrics, completion percentage, open issues, next schedule, and ETA."""
        state = self.ensure_system_state(session)

        rows = session.execute(
            select(MigrationRecord.status, func.count(MigrationRecord.id)).group_by(
                MigrationRecord.status
            )
        ).all()
        counts: dict[str, int] = {status: count for status, count in rows}

        open_issues = int(
            session.scalar(
                select(func.count(InterventionIssue.id)).where(
                    InterventionIssue.status == IssueStatus.OPEN.value
                )
            )
            or 0
        )

        total = sum(counts.values())
        published = counts.get(MigrationStatus.PUBLISHED.value, 0)
        failed = counts.get(MigrationStatus.FAILED.value, 0)
        needs_review = counts.get(MigrationStatus.NEEDS_REVIEW.value, 0)
        awaiting_approval = counts.get(MigrationStatus.AWAITING_APPROVAL.value, 0)
        paused_records = counts.get(MigrationStatus.PAUSED.value, 0)
        skipped = counts.get(MigrationStatus.SKIPPED.value, 0)
        in_progress = sum(counts.get(s, 0) for s in IN_PROGRESS_STATUSES)
        remaining = sum(counts.get(s, 0) for s in REMAINING_STATUSES)

        eligible_total = max(total - skipped, 0)
        completion_pct = round((published / eligible_total) * 100.0, 2) if eligible_total > 0 else 0.0

        now_utc = self._clock()
        interval_hours = max(state.publishing_interval_hours, 1)
        _, _, next_scheduled = self.compute_schedule_window(
            state, remaining=remaining, now_utc=now_utc
        )

        estimated_completion: Optional[datetime] = None
        if remaining > 0:
            base_time = max(next_scheduled, now_utc) if next_scheduled else now_utc
            estimated_completion = base_time + timedelta(hours=interval_hours * max(remaining - 1, 0))

        active_provider = state.active_provider or self.settings.publishing_provider
        return {
            "total_discovered": total,
            "published": published,
            "remaining": remaining,
            "failed": failed,
            "needs_review": needs_review,
            "awaiting_approval": awaiting_approval,
            "paused_records": paused_records,
            "skipped": skipped,
            "in_progress": in_progress,
            "open_issues": open_issues,
            "completion_percentage": completion_pct,
            "estimated_completion_at": estimated_completion,
            "free_disk_mb": free_disk_mb,
            "total_disk_mb": total_disk_mb,
            "disk_low": disk_low,
            "publishing_provider": active_provider,
            "is_automated_provider": active_provider in AUTOMATED_PROVIDERS,
            "auto_publish_enabled": state.auto_publish_enabled,
            "is_paused": state.is_paused,
            "pause_reason": state.pause_reason,
            "active_migration_id": state.active_migration_id,
            "migration_ordering": state.migration_ordering,
            "publishing_interval_hours": state.publishing_interval_hours,
            "preferred_publish_time": state.preferred_publish_time,
            "timezone": state.timezone,
            "next_scheduled_at": next_scheduled,
            "last_successful_published_at": state.last_successful_published_at,
            "last_error": state.last_error,
            "last_error_at": state.last_error_at,
            "setup_completed": state.setup_completed,
            "setup_step": state.setup_step,
            "proxy_enabled": state.proxy_enabled,
        }
