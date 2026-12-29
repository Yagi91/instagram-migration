"""Core migration orchestration engine: import, dry-run, publish, retry, recover, notify."""

from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import desc, select

from app.adapters.acquisition.export_adapter import InstagramExportAdapter
from app.adapters.acquisition.instaloader_adapter import InstaloaderAcquisitionAdapter
from app.adapters.publishing.base import PublishingAdapter, PublishRequest, create_publishing_adapter
from app.core.config import Settings
from app.core.exceptions import (
    AccountInterventionRequiredError,
    ConcurrentExecutionError,
    InsufficientDiskSpaceError,
    MediaValidationError,
    MigrationError,
    MigrationPausedError,
    TransientInfrastructureError,
    UncertainPublicationError,
)
from app.core.logging import sanitize_text
from app.database.session import DatabaseManager
from app.models.migration import (
    ActivityLog,
    MigrationRecord,
    MigrationStatus,
    WorkerJobStatus,
    WorkerTask,
    utcnow,
)
from app.notifications.telegram import TelegramNotifier
from app.services.media_processor import MediaProcessor
from app.services.queue_service import QueueService
from app.services.storage import BackupInfo, CleanupSummary, StorageService

logger = logging.getLogger(__name__)


class MigrationEngine:
    """High-level application service coordinating all migration workflows."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        storage: Optional[StorageService] = None,
        media_processor: Optional[MediaProcessor] = None,
        queue: Optional[QueueService] = None,
        publisher: Optional[PublishingAdapter] = None,
        notifier: Optional[TelegramNotifier] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn=utcnow,
    ) -> None:
        self.settings = settings
        self.db = db
        self.storage = storage or StorageService(settings)
        self.media_processor = media_processor or MediaProcessor(settings)
        self.queue = queue or QueueService(db, settings, clock_fn=clock_fn)
        self.publisher = publisher or create_publishing_adapter(settings)
        self.notifier = notifier or TelegramNotifier(settings)
        self._sleep = sleep_fn
        self._clock = clock_fn

    def initialize(self) -> dict[str, int]:
        """Prepare directories, ensure singleton state, and run crash recovery."""
        self.storage.ensure_directories()
        with self.db.session_scope() as session:
            self.queue.ensure_system_state(session)
        return self.queue.recover_after_crash()

    def _sanitize(self, text: str) -> str:
        return sanitize_text(text, self.settings.sensitive_values())

    # --- Content Import (Method A & Method B) ---

    def import_content(
        self,
        *,
        method: str = "export",
        source_path: Optional[str] = None,
        source_account: Optional[str] = None,
        max_items: Optional[int] = None,
    ) -> dict[str, Any]:
        """Acquire videos from an Instagram export or Instaloader and enqueue unique records."""
        account = (source_account or self.settings.source_instagram_username or "unknown_account").strip()

        # Guard disk space before staging new media
        try:
            self.storage.assert_sufficient_disk_space()
        except InsufficientDiskSpaceError as exc:
            disk = self.storage.get_disk_usage()
            self.notifier.notify_low_disk_space(free_mb=disk.free_mb, threshold_mb=disk.threshold_mb)
            with self.db.session_scope() as session:
                self.queue.log_activity(
                    session,
                    level="ERROR",
                    event_type="LOW_DISK_SPACE",
                    message=str(exc),
                )
            raise

        if method == "export":
            resolved_path = self._resolve_import_path(source_path)
            adapter = InstagramExportAdapter()
            acq = adapter.acquire(
                source_account=account,
                staging_dir=self.settings.media_pending_dir,
                source_path=resolved_path,
                max_items=max_items,
            )
        elif method == "instaloader":
            adapter = InstaloaderAcquisitionAdapter(self.settings)
            try:
                acq = adapter.acquire(
                    source_account=account,
                    staging_dir=self.settings.media_pending_dir,
                    max_items=max_items,
                )
            except AccountInterventionRequiredError as exc:
                self.queue.pause_system(reason=str(exc), actor="acquisition_guard")
                self.notifier.notify_intervention_required(
                    category=exc.code,
                    reason=str(exc),
                )
                raise
        else:
            raise ValueError(f"Unsupported import method: {method}")

        added = 0
        duplicates = 0
        with self.db.session_scope() as session:
            for video in acq.videos:
                rec, created = self.queue.add_record_if_unique(
                    session,
                    source_account=video.source_account,
                    source_shortcode=video.source_shortcode,
                    source_url=video.source_url,
                    original_caption=video.original_caption,
                    original_published_at=video.original_published_at,
                    local_media_path=str(video.local_media_path),
                    media_sha256=video.media_sha256,
                    media_size=video.media_size,
                    video_duration=video.video_duration,
                    metadata=video.metadata,
                    initial_status=MigrationStatus.DOWNLOADED,
                )
                if created:
                    added += 1
                else:
                    duplicates += 1
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="CONTENT_IMPORT",
                message=(
                    f"Imported via {method} for @{account}: "
                    f"discovered={len(acq.videos)}, added={added}, duplicates={duplicates}"
                ),
                details={"errors": acq.errors[:10]},
            )

        return {
            "method": method,
            "source_account": account,
            "discovered": len(acq.videos),
            "added": added,
            "duplicates_skipped": duplicates,
            "errors": acq.errors,
        }

    def _resolve_import_path(self, raw_path: Optional[str]) -> Path:
        if not raw_path:
            # Look for the newest archive or directory in /data/imports
            candidates = sorted(
                self.settings.imports_dir.iterdir(),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not candidates:
                raise FileNotFoundError(
                    f"No export archives or folders found in {self.settings.imports_dir}"
                )
            return candidates[0]

        candidate = Path(raw_path)
        if candidate.is_absolute():
            # In production, restrict absolute paths to DATA_DIR to prevent arbitrary FS reads
            if self.settings.app_env == "production":
                resolved = candidate.resolve()
                allowed_root = self.settings.data_dir.resolve()
                if not str(resolved).startswith(str(allowed_root)):
                    raise ValueError("Import source_path must reside inside DATA_DIR in production.")
            return candidate
        # Relative path resolved inside /data/imports
        resolved = (self.settings.imports_dir / candidate).resolve()
        if not str(resolved).startswith(str(self.settings.imports_dir.resolve())):
            raise ValueError("Invalid relative path traversal in source_path.")
        return resolved

    # --- Dry Run Validation (No Publishing!) ---

    def dry_run_next(self, *, migration_id: Optional[int] = None) -> dict[str, Any]:
        """Validate the next eligible video with FFprobe without publishing anything."""
        with self.db.session_scope() as session:
            record = self.queue.select_next_eligible(session, migration_id=migration_id)
            if record is None:
                return {
                    "outcome": "empty_queue",
                    "message": "No eligible videos found in the migration queue for dry-run validation.",
                    "migration": None,
                }
            record_id = record.id
            media_path_str = record.local_media_path

        if not media_path_str:
            return {
                "outcome": "failed",
                "message": f"Record #{record_id} has no staged local media file.",
                "migration": self.get_record(record_id),
            }

        try:
            probe = self.media_processor.probe(
                Path(media_path_str),
                publishing_provider=self.publisher.provider_name,
            )
            with self.db.session_scope() as session:
                rec = session.get(MigrationRecord, record_id)
                if rec:
                    rec.video_duration = probe.duration
                    rec.media_size = probe.file_size
                    rec.media_metadata_json = json.dumps(probe.to_dict())
                    rec.updated_at = utcnow()
                self.queue.log_activity(
                    session,
                    level="INFO",
                    event_type="DRY_RUN",
                    migration_id=record_id,
                    message=(
                        f"Dry-run validation passed for #{record_id}: "
                        f"{probe.width}x{probe.height}, {probe.duration}s, "
                        f"compatible={probe.compatible_for_publishing}"
                    ),
                )
            return {
                "outcome": "dry_run_ok",
                "message": (
                    f"Dry-run valid ({probe.width}x{probe.height}, {probe.duration:.1f}s, "
                    f"codec={probe.video_codec}/{probe.audio_codec or 'none'}, "
                    f"needs_conversion={not probe.compatible_for_publishing}). No content published."
                ),
                "migration": self.get_record(record_id),
            }
        except MediaValidationError as exc:
            with self.db.session_scope() as session:
                self.queue.log_activity(
                    session,
                    level="WARNING",
                    event_type="DRY_RUN_FAILED",
                    migration_id=record_id,
                    message=f"Dry-run validation failed for #{record_id}: {exc}",
                )
            return {
                "outcome": "failed",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }

    # --- Execute Next Migration Job ---

    def run_next(
        self,
        *,
        force_publish: bool = False,
        migration_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Process one eligible video through validation, publishing, verification, and notification."""
        # 1. Atomically acquire single-job lock
        try:
            claimed_id = self.queue.acquire_job_lock(migration_id=migration_id)
        except MigrationPausedError as exc:
            return {
                "outcome": "paused",
                "message": str(exc),
                "migration": None,
            }
        except ConcurrentExecutionError as exc:
            return {
                "outcome": "busy",
                "message": str(exc),
                "migration": None,
            }

        if claimed_id is None:
            self._maybe_notify_completion()
            return {
                "outcome": "empty_queue",
                "message": "No eligible videos remaining in the migration queue.",
                "migration": None,
            }

        try:
            return self._process_claimed_record(claimed_id, force_publish=force_publish)
        finally:
            self.queue.release_job_lock(claimed_id)

    def _process_claimed_record(self, record_id: int, *, force_publish: bool) -> dict[str, Any]:
        with self.db.session_scope() as session:
            rec = session.get(MigrationRecord, record_id)
            state = self.queue.ensure_system_state(session)
            if rec is None:
                return {"outcome": "empty_queue", "message": "Record disappeared.", "migration": None}
            auto_publish = state.auto_publish_enabled
            media_path_str = rec.local_media_path
            shortcode = rec.source_shortcode
            effective_caption = self.media_processor.format_caption(rec.effective_caption)

        # 2. Disk space check before potential FFmpeg conversion
        try:
            self.storage.assert_sufficient_disk_space()
        except InsufficientDiskSpaceError as exc:
            disk = self.storage.get_disk_usage()
            self.queue.transition_status(
                record_id,
                MigrationStatus.PAUSED,
                last_error=str(exc),
                last_error_code=exc.code,
            )
            self.queue.pause_system(reason=str(exc), actor="disk_monitor", migration_id=record_id)
            self.notifier.notify_low_disk_space(free_mb=disk.free_mb, threshold_mb=disk.threshold_mb)
            return {
                "outcome": "paused",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }

        # 3. Validate & conditionally prepare media via FFprobe / FFmpeg
        if not media_path_str or not Path(media_path_str).is_file():
            err_msg = f"Local media file missing for record #{record_id} ({shortcode})."
            self.queue.transition_status(
                record_id,
                MigrationStatus.FAILED,
                last_error=err_msg,
                last_error_code="INVALID_MEDIA",
                increment_attempts=True,
            )
            self.notifier.notify_failed(
                source_shortcode=shortcode,
                error_code="INVALID_MEDIA",
                error_message=err_msg,
                attempts=self.get_record(record_id).attempts,
            )
            return {
                "outcome": "failed",
                "message": err_msg,
                "migration": self.get_record(record_id),
            }

        try:
            ready_path, probe_info, was_converted = self.media_processor.validate_and_prepare(
                Path(media_path_str),
                publishing_provider=self.publisher.provider_name,
            )
        except MediaValidationError as exc:
            failed_path = self.storage.move_to_failed(media_path_str)
            rec_updated = self.queue.transition_status(
                record_id,
                MigrationStatus.FAILED,
                last_error=str(exc),
                last_error_code=exc.code,
                local_media_path=failed_path,
                increment_attempts=True,
            )
            with self.db.session_scope() as session:
                self.queue.log_activity(
                    session,
                    level="ERROR",
                    event_type="MEDIA_VALIDATION_FAILED",
                    migration_id=record_id,
                    message=str(exc),
                )
            self.notifier.notify_failed(
                source_shortcode=shortcode,
                error_code=exc.code,
                error_message=str(exc),
                attempts=rec_updated.attempts,
            )
            return {
                "outcome": "failed",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }

        self.queue.transition_status(
            record_id,
            MigrationStatus.READY,
            processed_media_path=str(ready_path) if was_converted else None,
            video_duration=probe_info.duration,
            media_size=probe_info.file_size,
            media_metadata=probe_info.to_dict(),
            clear_error=True,
        )

        # 4. Safety check: if manual provider OR auto_publish is disabled without force_publish
        if self.publisher.requires_manual_approval or (not auto_publish and not force_publish):
            self.queue.transition_status(
                record_id,
                MigrationStatus.AWAITING_APPROVAL,
                clear_error=True,
            )
            reason = (
                "Prepared for manual publication and approval."
                if self.publisher.requires_manual_approval
                else "Automatic publishing is disabled (AUTO_PUBLISH_ENABLED=false); staged for administrator approval."
            )
            with self.db.session_scope() as session:
                self.queue.log_activity(
                    session,
                    level="INFO",
                    event_type="AWAITING_APPROVAL",
                    migration_id=record_id,
                    message=f"Record #{record_id} ({shortcode}): {reason}",
                )
            self.notifier.notify_awaiting_approval(
                migration_id=record_id,
                source_shortcode=shortcode,
                caption_preview=effective_caption,
                dashboard_url=self.settings.dashboard_public_url,
            )
            return {
                "outcome": (
                    "awaiting_approval"
                    if self.publisher.requires_manual_approval
                    else "auto_publish_disabled"
                ),
                "message": reason,
                "migration": self.get_record(record_id),
            }

        # 5. Automated publishing with bounded exponential backoff for transient errors ONLY
        return self._publish_and_verify(
            record_id=record_id,
            shortcode=shortcode,
            media_path=ready_path,
            caption=effective_caption,
            media_size=probe_info.file_size,
            video_duration=probe_info.duration,
        )

    def _publish_and_verify(
        self,
        *,
        record_id: int,
        shortcode: str,
        media_path: Path,
        caption: str,
        media_size: int,
        video_duration: Optional[float],
    ) -> dict[str, Any]:
        max_retries = self.settings.max_infra_retries
        attempt = 0

        def _on_container_created(container_id: str) -> None:
            self.queue.transition_status(
                record_id,
                MigrationStatus.UPLOADING,
                destination_container_id=container_id,
            )

        while True:
            attempt += 1
            self.queue.transition_status(
                record_id,
                MigrationStatus.UPLOADING,
                increment_attempts=True,
            )
            req = PublishRequest(
                migration_id=record_id,
                source_shortcode=shortcode,
                media_path=media_path,
                caption=caption,
                media_size=media_size,
                video_duration=video_duration,
                destination_account_id=self.settings.destination_instagram_account_id,
                on_container_created=_on_container_created,
            )

            try:
                pub_result = self.publisher.publish(req)
                break
            except AccountInterventionRequiredError as exc:
                # NEVER retry security challenges, CAPTCHAs, expired tokens, or account restrictions!
                self.queue.transition_status(
                    record_id,
                    MigrationStatus.PAUSED,
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                self.queue.pause_system(
                    reason=str(exc),
                    actor=f"safety_guard:{exc.code}",
                    migration_id=record_id,
                )
                self.notifier.notify_intervention_required(
                    category=exc.code,
                    reason=str(exc),
                    source_shortcode=shortcode,
                )
                return {
                    "outcome": "paused",
                    "message": str(exc),
                    "migration": self.get_record(record_id),
                }
            except UncertainPublicationError as exc:
                # Publication may have succeeded — NEVER auto-retry; require manual reconciliation!
                self.queue.transition_status(
                    record_id,
                    MigrationStatus.NEEDS_REVIEW,
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                with self.db.session_scope() as session:
                    state = self.queue.ensure_system_state(session)
                    state.last_error = self._sanitize(str(exc))
                    state.last_error_at = utcnow()
                    self.queue.log_activity(
                        session,
                        level="WARNING",
                        event_type="UNCERTAIN_PUBLICATION",
                        migration_id=record_id,
                        message=f"Record #{record_id} ({shortcode}) marked NEEDS_REVIEW: {exc}",
                    )
                self.notifier.notify_failed(
                    source_shortcode=shortcode,
                    error_code=exc.code,
                    error_message=str(exc),
                    attempts=self.get_record(record_id).attempts,
                )
                return {
                    "outcome": "needs_review",
                    "message": str(exc),
                    "migration": self.get_record(record_id),
                }
            except TransientInfrastructureError as exc:
                if attempt <= max_retries:
                    delay = self.settings.retry_base_delay_seconds * (2 ** (attempt - 1))
                    logger.warning(
                        "Transient error publishing #%s (attempt %s/%s), backing off %.1fs: %s",
                        record_id,
                        attempt,
                        max_retries + 1,
                        delay,
                        self._sanitize(str(exc)),
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue

                rec_failed = self.queue.transition_status(
                    record_id,
                    MigrationStatus.FAILED,
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                with self.db.session_scope() as session:
                    state = self.queue.ensure_system_state(session)
                    state.last_error = self._sanitize(str(exc))
                    state.last_error_at = utcnow()
                    self.queue.log_activity(
                        session,
                        level="ERROR",
                        event_type="PUBLICATION_FAILED",
                        migration_id=record_id,
                        message=f"Exhausted retries for #{record_id} ({shortcode}): {exc}",
                    )
                self.notifier.notify_failed(
                    source_shortcode=shortcode,
                    error_code=exc.code,
                    error_message=str(exc),
                    attempts=rec_failed.attempts,
                )
                return {
                    "outcome": "failed",
                    "message": str(exc),
                    "migration": self.get_record(record_id),
                }
            except MigrationError as exc:
                rec_failed = self.queue.transition_status(
                    record_id,
                    MigrationStatus.FAILED,
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                with self.db.session_scope() as session:
                    state = self.queue.ensure_system_state(session)
                    state.last_error = self._sanitize(str(exc))
                    state.last_error_at = utcnow()
                    self.queue.log_activity(
                        session,
                        level="ERROR",
                        event_type="PUBLICATION_FAILED",
                        migration_id=record_id,
                        message=f"Failed publishing #{record_id} ({shortcode}): {exc}",
                    )
                self.notifier.notify_failed(
                    source_shortcode=shortcode,
                    error_code=exc.code,
                    error_message=str(exc),
                    attempts=rec_failed.attempts,
                )
                return {
                    "outcome": "failed",
                    "message": str(exc),
                    "migration": self.get_record(record_id),
                }

        if pub_result.awaiting_manual_approval:
            self.queue.transition_status(
                record_id,
                MigrationStatus.AWAITING_APPROVAL,
                clear_error=True,
            )
            return {
                "outcome": "awaiting_approval",
                "message": "Video prepared for manual approval.",
                "migration": self.get_record(record_id),
            }

        # Step 6: Verification phase
        self.queue.transition_status(
            record_id,
            MigrationStatus.VERIFYING,
            destination_post_id=pub_result.destination_post_id,
            destination_post_url=pub_result.destination_post_url,
            destination_container_id=pub_result.destination_container_id,
        )

        try:
            verify_res = self.publisher.verify(pub_result.destination_post_id or "")
            if not verify_res.verified:
                raise UncertainPublicationError(
                    f"Publication verification returned unverified: {verify_res.detail}"
                )
        except AccountInterventionRequiredError as exc:
            # Post may already exist on Instagram, AND the account requires manual intervention!
            self.queue.transition_status(
                record_id,
                MigrationStatus.NEEDS_REVIEW,
                last_error=str(exc),
                last_error_code=exc.code,
            )
            self.queue.pause_system(
                reason=str(exc),
                actor=f"safety_guard:{exc.code}",
                migration_id=record_id,
            )
            self.notifier.notify_intervention_required(
                category=exc.code,
                reason=str(exc),
                source_shortcode=shortcode,
            )
            return {
                "outcome": "paused",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }
        except UncertainPublicationError as exc:
            self.queue.transition_status(
                record_id,
                MigrationStatus.NEEDS_REVIEW,
                last_error=str(exc),
                last_error_code=exc.code,
            )
            with self.db.session_scope() as session:
                state = self.queue.ensure_system_state(session)
                state.last_error = self._sanitize(str(exc))
                state.last_error_at = self._clock()
                self.queue.log_activity(
                    session,
                    level="WARNING",
                    event_type="VERIFICATION_FAILED",
                    migration_id=record_id,
                    message=f"Verification uncertain for #{record_id} ({shortcode}): {exc}",
                )
            self.notifier.notify_failed(
                source_shortcode=shortcode,
                error_code=exc.code,
                error_message=str(exc),
                attempts=self.get_record(record_id).attempts,
            )
            return {
                "outcome": "needs_review",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }

        # Step 7: Mark PUBLISHED & notify Telegram
        final_post_id = verify_res.destination_post_id or pub_result.destination_post_id
        final_post_url = verify_res.destination_post_url or pub_result.destination_post_url
        pub_time = self._clock()

        self.queue.transition_status(
            record_id,
            MigrationStatus.PUBLISHED,
            destination_post_id=final_post_id,
            destination_post_url=final_post_url,
            published_at=pub_time,
            clear_error=True,
        )

        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            state.last_successful_published_at = pub_time
            state.updated_at = pub_time
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="PUBLISHED",
                migration_id=record_id,
                message=f"Published #{record_id} ({shortcode}) -> {final_post_url or final_post_id}",
            )
            disk = self.storage.get_disk_usage()
            stats = self.queue.compute_statistics(
                session,
                free_disk_mb=disk.free_mb,
                total_disk_mb=disk.total_mb,
                disk_low=disk.is_low,
            )

        self.notifier.notify_published(
            source_shortcode=shortcode,
            destination_url=final_post_url,
            published_count=stats["published"],
            total_count=stats["total_discovered"],
            remaining_count=stats["remaining"],
        )
        self._maybe_notify_completion()

        return {
            "outcome": "published",
            "message": f"Successfully published {shortcode}.",
            "migration": self.get_record(record_id),
        }

    def _maybe_notify_completion(self) -> None:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if state.completion_notified:
                return
            disk = self.storage.get_disk_usage()
            stats = self.queue.compute_statistics(
                session,
                free_disk_mb=disk.free_mb,
                total_disk_mb=disk.total_mb,
                disk_low=disk.is_low,
            )
            if (
                stats["total_discovered"] > 0
                and stats["remaining"] == 0
                and stats["needs_review"] == 0
                and stats["failed"] == 0
            ):
                state.completion_notified = True
                self.queue.log_activity(
                    session,
                    level="INFO",
                    event_type="MIGRATION_COMPLETED",
                    message=f"All {stats['published']} eligible videos have been published.",
                )
                self.notifier.notify_migration_completed(
                    published_count=stats["published"],
                    total_count=stats["total_discovered"],
                )

    # --- Administrator Record Actions ---

    def approve_migration(
        self,
        migration_id: int,
        *,
        destination_post_id: Optional[str] = None,
        destination_post_url: Optional[str] = None,
        publish_now: bool = False,
    ) -> dict[str, Any]:
        """Approve a staged video (either confirm manual post or trigger immediate automated publish)."""
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")

        if rec.status not in (
            MigrationStatus.AWAITING_APPROVAL.value,
            MigrationStatus.READY.value,
            MigrationStatus.DOWNLOADED.value,
            MigrationStatus.PENDING.value,
        ):
            raise ValueError(f"Record #{migration_id} cannot be approved from status {rec.status}.")

        if publish_now and not self.publisher.requires_manual_approval:
            # Transition to READY so run_next can claim and publish it with force_publish=True
            self.queue.transition_status(migration_id, MigrationStatus.READY, clear_error=True)
            return self.run_next(force_publish=True, migration_id=migration_id)

        # Manual confirmation path
        pub_time = utcnow()
        post_id = destination_post_id or f"manual_{rec.source_shortcode}_{rec.id}"
        self.queue.transition_status(
            migration_id,
            MigrationStatus.PUBLISHED,
            destination_post_id=post_id,
            destination_post_url=destination_post_url,
            published_at=pub_time,
            clear_error=True,
        )
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            state.last_successful_published_at = pub_time
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="MANUAL_APPROVED",
                migration_id=migration_id,
                message=f"Administrator confirmed publication of #{migration_id} ({rec.source_shortcode}).",
            )
            disk = self.storage.get_disk_usage()
            stats = self.queue.compute_statistics(
                session,
                free_disk_mb=disk.free_mb,
                total_disk_mb=disk.total_mb,
                disk_low=disk.is_low,
            )

        self.notifier.notify_published(
            source_shortcode=rec.source_shortcode,
            destination_url=destination_post_url,
            published_count=stats["published"],
            total_count=stats["total_discovered"],
            remaining_count=stats["remaining"],
        )
        self._maybe_notify_completion()
        return {
            "outcome": "published",
            "message": f"Record #{migration_id} marked as published.",
            "migration": self.get_record(migration_id),
        }

    def retry_migration(self, migration_id: int) -> MigrationRecord:
        """Requeue an eligible FAILED or PAUSED record back to DOWNLOADED/PENDING."""
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")
        if rec.status not in (
            MigrationStatus.FAILED.value,
            MigrationStatus.PAUSED.value,
            MigrationStatus.SKIPPED.value,
        ):
            raise ValueError(
                f"Only FAILED, PAUSED, or SKIPPED records can be retried directly "
                f"(record #{migration_id} is {rec.status}; use reconcile for NEEDS_REVIEW)."
            )
        target_status = (
            MigrationStatus.DOWNLOADED if rec.local_media_path else MigrationStatus.PENDING
        )
        updated = self.queue.transition_status(
            migration_id, target_status, clear_error=True
        )
        with self.db.session_scope() as session:
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="RETRY_QUEUED",
                migration_id=migration_id,
                message=f"Requeued record #{migration_id} ({rec.source_shortcode}) to {target_status.value}.",
            )
        return updated

    def skip_migration(self, migration_id: int) -> MigrationRecord:
        """Mark a non-published record as SKIPPED."""
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")
        if rec.status == MigrationStatus.PUBLISHED.value:
            raise ValueError("Cannot skip an already published record.")
        updated = self.queue.transition_status(migration_id, MigrationStatus.SKIPPED)
        with self.db.session_scope() as session:
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="SKIPPED",
                migration_id=migration_id,
                message=f"Skipped record #{migration_id} ({rec.source_shortcode}).",
            )
        return updated

    def reconcile_migration(
        self,
        migration_id: int,
        *,
        resolution: str,
        destination_post_id: Optional[str] = None,
        destination_post_url: Optional[str] = None,
        note: Optional[str] = None,
    ) -> MigrationRecord:
        """Manually reconcile an uncertain NEEDS_REVIEW (or FAILED) record."""
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")
        if rec.status not in (MigrationStatus.NEEDS_REVIEW.value, MigrationStatus.FAILED.value):
            raise ValueError(
                f"Record #{migration_id} is in status {rec.status} and does not require reconciliation."
            )

        if resolution == "mark_published":
            pub_time = utcnow()
            updated = self.queue.transition_status(
                migration_id,
                MigrationStatus.PUBLISHED,
                destination_post_id=destination_post_id or rec.destination_post_id or f"reconciled_{migration_id}",
                destination_post_url=destination_post_url or rec.destination_post_url,
                published_at=pub_time,
                clear_error=True,
            )
        elif resolution == "requeue":
            target = MigrationStatus.DOWNLOADED if rec.local_media_path else MigrationStatus.PENDING
            updated = self.queue.transition_status(migration_id, target, clear_error=True)
        elif resolution == "skip":
            updated = self.queue.transition_status(migration_id, MigrationStatus.SKIPPED, clear_error=True)
        else:
            raise ValueError(f"Invalid reconciliation resolution: {resolution}")

        with self.db.session_scope() as session:
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="RECONCILED",
                migration_id=migration_id,
                message=f"Reconciled #{migration_id} ({rec.source_shortcode}) -> {resolution}"
                + (f" ({note})" if note else ""),
            )
        return updated

    def update_caption(self, migration_id: int, destination_caption: str) -> MigrationRecord:
        with self.db.session_scope() as session:
            rec = session.get(MigrationRecord, migration_id)
            if rec is None:
                raise KeyError(f"Migration record #{migration_id} not found")
            rec.destination_caption = destination_caption
            rec.updated_at = utcnow()
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="CAPTION_UPDATED",
                migration_id=migration_id,
                message=f"Updated destination caption for #{migration_id} ({rec.source_shortcode}).",
            )
            session.flush()
            return rec

    def update_manual_order(self, migration_id: int, manual_order: Optional[int]) -> MigrationRecord:
        with self.db.session_scope() as session:
            rec = session.get(MigrationRecord, migration_id)
            if rec is None:
                raise KeyError(f"Migration record #{migration_id} not found")
            rec.manual_order = manual_order
            rec.updated_at = utcnow()
            session.flush()
            return rec

    # --- Global Controls & Settings ---

    def pause(self, *, reason: str, actor: str = "administrator") -> dict[str, Any]:
        state = self.queue.pause_system(reason=reason, actor=actor)
        self.notifier.notify_paused(reason=reason, automatic=(actor != "administrator"))
        return {"is_paused": state.is_paused, "pause_reason": state.pause_reason}

    def resume(self, *, actor: str = "administrator") -> dict[str, Any]:
        state = self.queue.resume_system(actor=actor)
        self.notifier.notify_resumed(actor=actor)
        return {"is_paused": state.is_paused, "pause_reason": state.pause_reason}

    def update_schedule(
        self,
        *,
        publishing_interval_hours: Optional[int] = None,
        preferred_publish_time: Optional[str] = None,
        timezone_name: Optional[str] = None,
        migration_ordering: Optional[str] = None,
        auto_publish_enabled: Optional[bool] = None,
    ) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if publishing_interval_hours is not None:
                state.publishing_interval_hours = publishing_interval_hours
            if preferred_publish_time is not None:
                state.preferred_publish_time = preferred_publish_time
            if timezone_name is not None:
                state.timezone = timezone_name
            if migration_ordering is not None:
                state.migration_ordering = migration_ordering
            if auto_publish_enabled is not None:
                state.auto_publish_enabled = auto_publish_enabled
            state.updated_at = utcnow()
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="SCHEDULE_UPDATED",
                message=(
                    f"Updated schedule: interval={state.publishing_interval_hours}h, "
                    f"time={state.preferred_publish_time}, tz={state.timezone}, "
                    f"ordering={state.migration_ordering}, auto_publish={state.auto_publish_enabled}"
                ),
            )
            disk = self.storage.get_disk_usage()
            return self.queue.compute_statistics(
                session,
                free_disk_mb=disk.free_mb,
                total_disk_mb=disk.total_mb,
                disk_low=disk.is_low,
            )

    # --- Queries, Reports, Maintenance & Async Job Tracking ---

    def get_record(self, migration_id: int) -> Optional[MigrationRecord]:
        with self.db.session_scope() as session:
            return session.get(MigrationRecord, migration_id)

    def list_records(
        self,
        *,
        status: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[MigrationRecord]]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            base_stmt = select(MigrationRecord)
            if status:
                base_stmt = base_stmt.where(MigrationRecord.status == status)
            if search:
                like = f"%{search.strip()}%"
                base_stmt = base_stmt.where(
                    (MigrationRecord.source_shortcode.ilike(like))
                    | (MigrationRecord.original_caption.ilike(like))
                    | (MigrationRecord.destination_caption.ilike(like))
                )

            all_matching = list(session.scalars(base_stmt))
            total = len(all_matching)

            ordered_stmt = (
                base_stmt.order_by(*self.queue._order_clauses(state.migration_ordering))
                .limit(limit)
                .offset(offset)
            )
            items = list(session.scalars(ordered_stmt))
            return total, items

    def get_statistics(self) -> dict[str, Any]:
        disk = self.storage.get_disk_usage()
        with self.db.session_scope() as session:
            return self.queue.compute_statistics(
                session,
                free_disk_mb=disk.free_mb,
                total_disk_mb=disk.total_mb,
                disk_low=disk.is_low,
            )

    def get_schedule_due(self) -> dict[str, Any]:
        with self.db.session_scope() as session:
            return self.queue.evaluate_schedule_due(session)

    def get_logs(self, *, limit: int = 100, level: Optional[str] = None) -> tuple[int, list[ActivityLog]]:
        with self.db.session_scope() as session:
            stmt = select(ActivityLog)
            if level:
                stmt = stmt.where(ActivityLog.level == level.upper())
            all_rows = list(session.scalars(stmt))
            total = len(all_rows)
            items = list(session.scalars(stmt.order_by(desc(ActivityLog.id)).limit(limit)))
            return total, items

    def export_csv(self) -> str:
        """Export complete migration history as RFC-4180 CSV."""
        _, records = self.list_records(limit=100_000, offset=0)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "source_account",
                "source_shortcode",
                "source_url",
                "original_published_at",
                "status",
                "media_size",
                "video_duration",
                "media_sha256",
                "destination_post_id",
                "destination_post_url",
                "attempts",
                "last_error_code",
                "last_error",
                "published_at",
                "created_at",
                "original_caption",
                "destination_caption",
            ]
        )
        for r in records:
            writer.writerow(
                [
                    r.id,
                    r.source_account,
                    r.source_shortcode,
                    r.source_url or "",
                    r.original_published_at.isoformat() if r.original_published_at else "",
                    r.status,
                    r.media_size or "",
                    r.video_duration or "",
                    r.media_sha256 or "",
                    r.destination_post_id or "",
                    r.destination_post_url or "",
                    r.attempts,
                    r.last_error_code or "",
                    r.last_error or "",
                    r.published_at.isoformat() if r.published_at else "",
                    r.created_at.isoformat(),
                    r.original_caption,
                    r.destination_caption or "",
                ]
            )
        return buf.getvalue()

    def send_daily_report(self) -> dict[str, Any]:
        stats = self.get_statistics()
        sent = self.notifier.notify_daily_summary(
            total=stats["total_discovered"],
            published=stats["published"],
            remaining=stats["remaining"],
            failed=stats["failed"],
            needs_review=stats["needs_review"],
            completion_pct=stats["completion_percentage"],
            free_disk_mb=stats["free_disk_mb"],
            is_paused=stats["is_paused"],
            last_error=stats["last_error"],
        )
        return {"sent": sent, "statistics": stats}

    def run_cleanup(self) -> CleanupSummary:
        with self.db.session_scope() as session:
            summary = self.storage.run_retention_cleanup(session)
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="STORAGE_CLEANUP",
                message=(
                    f"Retention cleanup complete: media={summary.media_files_removed}, "
                    f"logs={summary.log_files_removed}, backups={summary.backup_files_removed}, "
                    f"freed={summary.bytes_freed} bytes."
                ),
            )
            return summary

    def run_backup(self) -> BackupInfo:
        info = self.storage.create_sqlite_backup()
        with self.db.session_scope() as session:
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="DATABASE_BACKUP",
                message=f"Created SQLite backup {info.backup_path.name} ({info.size_bytes} bytes, integrity={info.integrity_ok}).",
            )
        return info

    # --- Persistent Async Task Tracking (Prevents n8n HTTP Timeouts) ---

    def create_worker_task(self, task_type: str, migration_id: Optional[int] = None) -> WorkerTask:
        task_id = uuid.uuid4().hex
        now = utcnow()
        with self.db.session_scope() as session:
            task = WorkerTask(
                id=task_id,
                task_type=task_type,
                status=WorkerJobStatus.QUEUED.value,
                migration_id=migration_id,
                created_at=now,
                updated_at=now,
            )
            session.add(task)
            session.flush()
            return task

    def execute_worker_task(self, task_id: str, fn: Callable[[], dict[str, Any]]) -> None:
        with self.db.session_scope() as session:
            task = session.get(WorkerTask, task_id)
            if task is None:
                return
            task.status = WorkerJobStatus.RUNNING.value
            task.updated_at = utcnow()

        try:
            result = fn()
            # Serialize ORM MigrationRecord if present
            serializable = dict(result)
            mig = serializable.get("migration")
            if isinstance(mig, MigrationRecord):
                serializable["migration_id"] = mig.id
                serializable["migration_status"] = mig.status
                serializable["source_shortcode"] = mig.source_shortcode
                serializable.pop("migration", None)
            with self.db.session_scope() as session:
                task = session.get(WorkerTask, task_id)
                if task:
                    task.status = WorkerJobStatus.COMPLETED.value
                    task.migration_id = serializable.get("migration_id") or task.migration_id
                    task.result_json = json.dumps(serializable, default=str)
                    task.completed_at = utcnow()
                    task.updated_at = utcnow()
        except Exception as exc:
            safe_err = self._sanitize(str(exc))
            with self.db.session_scope() as session:
                task = session.get(WorkerTask, task_id)
                if task:
                    task.status = WorkerJobStatus.FAILED.value
                    task.error = safe_err
                    task.completed_at = utcnow()
                    task.updated_at = utcnow()

    def get_worker_task(self, task_id: str) -> Optional[WorkerTask]:
        with self.db.session_scope() as session:
            return session.get(WorkerTask, task_id)

    # --- Telegram Authorized Admin Commands ---

    def handle_telegram_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """Process an incoming Telegram bot webhook command from authorized admins only."""
        user_id, chat_id, cmd = self.notifier.parse_webhook_command(update)
        if not cmd:
            return {"handled": False, "reason": "no_command"}

        if not self.notifier.is_authorized_admin(user_id):
            logger.warning("Rejected unauthorized Telegram command %s from user_id=%s", cmd, user_id)
            if chat_id:
                self.notifier.send_message(
                    "Unauthorized. Your Telegram user ID is not permitted to control this system.",
                    chat_id=chat_id,
                )
            return {"handled": False, "authorized": False, "command": cmd}

        if cmd == "/status":
            stats = self.get_statistics()
            reply = (
                "Instagram Migration Status\n\n"
                f"State: {'PAUSED' if stats['is_paused'] else 'ACTIVE'}\n"
                f"Provider: {stats['publishing_provider']}\n"
                f"Published: {stats['published']} / {stats['total_discovered']} ({stats['completion_percentage']:.1f}%)\n"
                f"Remaining: {stats['remaining']}\n"
                f"Failed: {stats['failed']} | Needs Review: {stats['needs_review']}\n"
                f"Free Disk: {stats['free_disk_mb']:.1f} MB"
            )
        elif cmd == "/pause":
            self.pause(reason=f"Paused via Telegram by admin {user_id}", actor=f"telegram:{user_id}")
            reply = "Migration has been paused."
        elif cmd == "/resume":
            self.resume(actor=f"telegram:{user_id}")
            reply = "Migration has been resumed."
        elif cmd == "/run_next":
            res = self.run_next(force_publish=False)
            reply = f"Run Next outcome: {res['outcome']}\n{res['message']}"
        elif cmd == "/last_error":
            stats = self.get_statistics()
            reply = (
                f"Latest Error: {stats['last_error']}"
                if stats.get("last_error")
                else "No errors recorded."
            )
        else:
            reply = (
                "Available commands:\n"
                "/status — View migration status\n"
                "/pause — Pause migration\n"
                "/resume — Resume migration\n"
                "/run_next — Run next migration\n"
                "/last_error — View latest error"
            )

        if chat_id:
            self.notifier.send_message(reply, chat_id=chat_id)
        return {"handled": True, "authorized": True, "command": cmd, "reply": reply}
