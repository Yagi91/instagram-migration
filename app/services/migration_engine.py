"""Core migration orchestration engine: discovery, accounts, auth, proxy, issues, wizard, webhooks, publishing."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import io
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import desc, func, select

from app.adapters.acquisition.export_adapter import InstagramExportAdapter
from app.adapters.acquisition.instaloader_adapter import (
    InstaloaderAcquisitionAdapter,
    normalize_instagram_source,
)
from app.adapters.publishing.base import (
    PublishingAdapter,
    PublishRequest,
    build_provider_catalog,
    create_publishing_adapter,
)
from app.adapters.publishing.webhook_adapter import verify_webhook_callback_signature
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.exceptions import (
    AccountInterventionRequiredError,
    AccountRestrictionError,
    AuthenticationError,
    CaptchaRequiredError,
    ConcurrentExecutionError,
    ExpiredAccessTokenError,
    InsufficientDiskSpaceError,
    MediaValidationError,
    MigrationError,
    MigrationPausedError,
    RateLimitError,
    SecurityChallengeError,
    TransientInfrastructureError,
    UncertainPublicationError,
)
from app.core.logging import sanitize_text
from app.core.network import sanitize_url_for_logs, test_proxy_connection, validate_proxy_url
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
    WorkerJobStatus,
    WorkerTask,
    utcnow,
)
from app.notifications.telegram import TelegramNotifier
from app.services.media_processor import MediaProcessor
from app.services.queue_service import AUTOMATED_PROVIDERS, REMAINING_STATUSES, QueueService
from app.services.storage import BackupInfo, CleanupSummary, StorageService

logger = logging.getLogger(__name__)


def _issue_category_for_exception(exc: Exception) -> IssueCategory:
    if isinstance(exc, (ExpiredAccessTokenError, AuthenticationError)):
        return IssueCategory.AUTH_EXPIRED
    if isinstance(exc, (SecurityChallengeError, CaptchaRequiredError)):
        return IssueCategory.VERIFICATION_REQUIRED
    if isinstance(exc, (AccountRestrictionError, RateLimitError)):
        return IssueCategory.ACCOUNT_RESTRICTED
    if isinstance(exc, UncertainPublicationError):
        return IssueCategory.UNCERTAIN_PUBLICATION
    if isinstance(exc, MediaValidationError):
        return IssueCategory.INVALID_MEDIA
    if isinstance(exc, InsufficientDiskSpaceError):
        return IssueCategory.LOW_DISK_SPACE
    return IssueCategory.PROVIDER_UNAVAILABLE


def _recommended_resolution_for_category(category: IssueCategory) -> str:
    mapping = {
        IssueCategory.AUTH_EXPIRED: (
            "Open Accounts on your phone, tap Reconnect (or paste a fresh token/API key), "
            "run Test Connection, then Resume migration."
        ),
        IssueCategory.VERIFICATION_REQUIRED: (
            "Open the Instagram app on your phone and complete the security prompt manually. "
            "Afterward, run Test Connection in Accounts and tap Resume."
        ),
        IssueCategory.ACCOUNT_RESTRICTED: (
            "Check your Instagram account status and publishing quotas. Wait until the restriction "
            "or rate-limit window clears, verify connection in Accounts, then Resume."
        ),
        IssueCategory.SOURCE_INACCESSIBLE: (
            "Confirm the source Instagram account is public and accessible, or upload an official "
            "Instagram Data Export ZIP archive in Accounts / Setup instead."
        ),
        IssueCategory.UNCERTAIN_PUBLICATION: (
            "Check your destination Instagram profile to see whether the Reel was published. "
            "Then tap Reconcile to Mark Published, Requeue, or Skip (prevents duplicates)."
        ),
        IssueCategory.INVALID_MEDIA: (
            "Inspect the video file duration/integrity in Migration Queue. Replace the file or Skip this item."
        ),
        IssueCategory.PROVIDER_UNAVAILABLE: (
            "Verify your publishing provider or webhook bridge is online, check outbound proxy settings "
            "if enabled, then Retry the failed video."
        ),
        IssueCategory.LOW_DISK_SPACE: (
            "Free disk space on your Netcup VPS or run Retention Cleanup in Activity, then Resume migration."
        ),
        IssueCategory.PROXY_ERROR: (
            "Open Settings → Outbound Proxy, verify your proxy URL/credentials with Test Proxy, "
            "or disable the proxy if not required."
        ),
    }
    return mapping.get(category, "Review details in the dashboard and resolve manually before resuming.")


class MigrationEngine:
    """High-level application service coordinating all migration, account, auth, and recovery workflows."""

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
        self.cipher = CredentialCipher(settings)
        self.storage = storage or StorageService(settings)
        self.media_processor = media_processor or MediaProcessor(settings)
        self.queue = queue or QueueService(db, settings, clock_fn=clock_fn)
        self._explicit_publisher = publisher
        self.notifier = notifier or TelegramNotifier(settings)
        self._sleep = sleep_fn
        self._clock = clock_fn

    @property
    def publisher(self) -> PublishingAdapter:
        """Return injected publisher (tests) or dynamically resolved active provider."""
        return self.get_active_publisher()

    def get_active_proxy_url(self) -> Optional[str]:
        """Return decrypted outbound proxy URL ONLY when explicitly enabled (never silently switches)."""
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if not state.proxy_enabled:
                return None
            if state.proxy_url_encrypted:
                decrypted = self.cipher.decrypt_str(state.proxy_url_encrypted)
                if decrypted:
                    return decrypted
            return self.settings.outbound_proxy_url.strip() or None

    def _load_destination_credentials(self) -> tuple[str, dict[str, Any]]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            dest = self.queue.ensure_account_connection(session, "destination")
            provider = state.active_provider or dest.provider or self.settings.publishing_provider
            creds = self.cipher.decrypt_json(dest.credentials_encrypted)
            if not creds:
                file_creds = self.cipher.load_encrypted_file("destination_credentials.enc")
                if file_creds and file_creds.get("_provider") == provider:
                    creds = file_creds
            if dest.account_identifier and "account_identifier" not in creds:
                creds["account_identifier"] = dest.account_identifier
            return provider, creds

    def get_active_publisher(self) -> PublishingAdapter:
        if self._explicit_publisher is not None:
            return self._explicit_publisher
        provider, creds = self._load_destination_credentials()
        proxy_url = self.get_active_proxy_url()
        return create_publishing_adapter(
            self.settings,
            provider_override=provider,
            credentials=creds,
            proxy_url=proxy_url,
        )

    def _hydrate_telegram_overrides(self) -> None:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            token = self.cipher.decrypt_str(state.telegram_bot_token_encrypted)
            self.notifier.apply_runtime_overrides(
                bot_token=token,
                chat_id=state.telegram_chat_id,
                authorized_admin_ids=state.telegram_authorized_admin_ids,
            )

    def initialize(self) -> dict[str, int]:
        """Prepare directories, ensure singleton & account rows, hydrate encrypted creds, and recover."""
        self.storage.ensure_directories()
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if self._explicit_publisher is not None:
                state.active_provider = self._explicit_publisher.provider_name
            self.queue.ensure_account_connection(session, "source")
            dest = self.queue.ensure_account_connection(session, "destination")
            if self._explicit_publisher is not None:
                dest.provider = self._explicit_publisher.provider_name
            # Hydrate encrypted credentials snapshot if DB was recreated over persistent /data/credentials
            if not dest.credentials_encrypted:
                snap = self.cipher.load_encrypted_file("destination_credentials.enc")
                if snap:
                    dest.credentials_encrypted = self.cipher.encrypt_json(snap)
                    if snap.get("_provider"):
                        dest.provider = str(snap["_provider"])
                        state.active_provider = dest.provider
        self._hydrate_telegram_overrides()
        return self.queue.recover_after_crash()

    def _sanitize(self, text: str) -> str:
        secrets = list(self.settings.sensitive_values())
        proxy = self.get_active_proxy_url()
        if proxy:
            secrets.append(proxy)
        _, creds = self._load_destination_credentials()
        for k in ("access_token", "api_key", "webhook_secret"):
            val = str(creds.get(k) or "")
            if val and len(val) >= 6:
                secrets.append(val)
        return sanitize_url_for_logs(sanitize_text(text, secrets))

    # --- Source Account Management & Automatic Discovery (Requirement #2) ---

    def configure_source_account(
        self,
        *,
        source_input: str,
        provider: str = "export",
    ) -> dict[str, Any]:
        username, profile_url = normalize_instagram_source(source_input)
        now = self._clock()
        with self.db.session_scope() as session:
            src = self.queue.ensure_account_connection(session, "source")
            src.username = username
            src.profile_url = profile_url
            src.account_identifier = username
            src.provider = provider
            src.auth_status = AccountAuthStatus.CONNECTED.value
            src.last_error = None
            src.required_action = None
            src.updated_at = now
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="SOURCE_ACCOUNT_CONFIGURED",
                message=f"Configured source account @{username} (mode={provider}).",
            )
        return self.get_account_summary("source")

    def test_source_account(self) -> dict[str, Any]:
        """Verify source account accessibility (profile check for Instaloader or export readiness)."""
        with self.db.session_scope() as session:
            src = self.queue.ensure_account_connection(session, "source")
            username = src.username
            provider = src.provider

        now = self._clock()
        if not username:
            return {
                "role": "source",
                "connected": False,
                "auth_status": AccountAuthStatus.DISCONNECTED.value,
                "provider": provider,
                "message": "No source Instagram username or URL configured yet.",
                "required_action": "Enter your source Instagram username or profile URL in Accounts.",
                "reconnect_url": None,
                "account": self.get_account_summary("source"),
            }

        if provider == "export":
            archives = [
                p.name for p in self.settings.imports_dir.iterdir() if not p.name.startswith(".")
            ] if self.settings.imports_dir.is_dir() else []
            with self.db.session_scope() as session:
                src = self.queue.ensure_account_connection(session, "source")
                src.auth_status = AccountAuthStatus.CONNECTED.value
                src.last_connected_at = now
                src.last_checked_at = now
                src.last_error = None
                src.required_action = None
                src.updated_at = now
                self.queue.resolve_open_issues(
                    session, categories=(IssueCategory.SOURCE_INACCESSIBLE.value,), actor="source_check"
                )
            return {
                "role": "source",
                "connected": True,
                "auth_status": AccountAuthStatus.CONNECTED.value,
                "provider": "export",
                "message": f"Export mode ready for @{username} ({len(archives)} file(s)/folder(s) staged in /data/imports).",
                "required_action": None,
                "reconnect_url": None,
                "account": self.get_account_summary("source"),
            }

        adapter = InstaloaderAcquisitionAdapter(
            self.settings, proxy_url=self.get_active_proxy_url()
        )
        res = adapter.check_profile_access(username)
        with self.db.session_scope() as session:
            src = self.queue.ensure_account_connection(session, "source")
            src.last_checked_at = now
            src.updated_at = now
            if res.accessible:
                src.auth_status = AccountAuthStatus.CONNECTED.value
                src.last_connected_at = now
                src.last_error = None
                src.required_action = None
                self.queue.resolve_open_issues(
                    session, categories=(IssueCategory.SOURCE_INACCESSIBLE.value,), actor="source_check"
                )
            else:
                src.auth_status = (
                    AccountAuthStatus.RESTRICTED.value
                    if res.error_code in ("RATE_LIMITED", "ACCOUNT_RESTRICTION")
                    else AccountAuthStatus.ERROR.value
                )
                src.last_error = self._sanitize(res.message)
                src.required_action = (
                    "Ensure the source profile is public or import an official Instagram Data Export ZIP."
                )
                self.queue.open_issue(
                    session,
                    category=IssueCategory.SOURCE_INACCESSIBLE,
                    affected_account=f"@{username}",
                    summary=f"Source profile @{username} is inaccessible",
                    detail=res.message,
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.SOURCE_INACCESSIBLE
                    ),
                    action_options=["test_source", "import_export", "dismiss"],
                )
        return {
            "role": "source",
            "connected": res.accessible,
            "auth_status": AccountAuthStatus.CONNECTED.value if res.accessible else AccountAuthStatus.ERROR.value,
            "provider": "instaloader",
            "message": res.message,
            "required_action": None if res.accessible else "Check source profile privacy or use Instagram Data Export.",
            "reconnect_url": None,
            "account": self.get_account_summary("source"),
        }

    def discover_source_content(
        self,
        *,
        source_input: Optional[str] = None,
        max_items: Optional[int] = None,
        download_media: bool = False,
    ) -> dict[str, Any]:
        """Incremental authorized discovery of eligible videos & Reels from the source account."""
        if source_input:
            self.configure_source_account(source_input=source_input, provider="instaloader")

        with self.db.session_scope() as session:
            src = self.queue.ensure_account_connection(session, "source")
            username = src.username or self.settings.source_instagram_username.strip().lstrip("@")
            if not username:
                raise ValueError("Configure a source Instagram username or profile URL before discovering content.")
            existing_codes = set(
                session.scalars(
                    select(MigrationRecord.source_shortcode).where(
                        MigrationRecord.source_account == username
                    )
                )
            )

        if download_media:
            self._check_disk_or_raise()

        adapter = InstaloaderAcquisitionAdapter(
            self.settings, proxy_url=self.get_active_proxy_url()
        )
        now = self._clock()
        try:
            acq = adapter.acquire(
                source_account=username,
                staging_dir=self.settings.media_pending_dir,
                max_items=max_items,
                download_media=download_media,
                existing_shortcodes=existing_codes,
                force_enabled=True,
            )
        except AccountInterventionRequiredError as exc:
            with self.db.session_scope() as session:
                src = self.queue.ensure_account_connection(session, "source")
                src.failed_acquisitions += 1
                src.auth_status = AccountAuthStatus.RESTRICTED.value
                src.last_error = self._sanitize(str(exc))
                src.required_action = (
                    "Instagram restricted automated source discovery. Pause & use an official "
                    "Instagram Data Export ZIP, or retry later."
                )
                src.updated_at = now
                self.queue.open_issue(
                    session,
                    category=IssueCategory.SOURCE_INACCESSIBLE,
                    affected_account=f"@{username}",
                    summary=f"Source discovery restricted for @{username} ({exc.code})",
                    detail=str(exc),
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.SOURCE_INACCESSIBLE
                    ),
                    action_options=["test_source", "import_export", "resume"],
                )
            self.queue.pause_system(reason=str(exc), actor="source_discovery_guard")
            self.notifier.notify_intervention_required(
                category=exc.code,
                reason=str(exc),
            )
            raise
        except Exception as exc:
            with self.db.session_scope() as session:
                src = self.queue.ensure_account_connection(session, "source")
                src.failed_acquisitions += 1
                src.last_error = self._sanitize(str(exc))
                src.updated_at = now
                self.queue.open_issue(
                    session,
                    category=IssueCategory.SOURCE_INACCESSIBLE,
                    affected_account=f"@{username}",
                    summary=f"Source discovery error for @{username}",
                    detail=str(exc),
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.SOURCE_INACCESSIBLE
                    ),
                    action_options=["test_source", "import_export", "dismiss"],
                )
            raise

        added = 0
        duplicates = 0
        with self.db.session_scope() as session:
            for video in acq.videos:
                initial_status = (
                    MigrationStatus.DOWNLOADED
                    if video.local_media_path
                    else MigrationStatus.PENDING
                )
                thumb_path: Optional[str] = None
                if video.local_media_path:
                    thumb = self.media_processor.generate_thumbnail(
                        video.local_media_path, f"thumb_{video.source_shortcode}"
                    )
                    thumb_path = str(thumb) if thumb else None

                _, created = self.queue.add_record_if_unique(
                    session,
                    source_account=video.source_account,
                    source_shortcode=video.source_shortcode,
                    source_url=video.source_url,
                    original_caption=video.original_caption,
                    original_published_at=video.original_published_at,
                    local_media_path=str(video.local_media_path) if video.local_media_path else None,
                    remote_media_url=video.remote_media_url,
                    thumbnail_path=thumb_path,
                    media_sha256=video.media_sha256,
                    media_size=video.media_size,
                    video_duration=video.video_duration,
                    metadata=video.metadata,
                    initial_status=initial_status,
                )
                if created:
                    added += 1
                else:
                    duplicates += 1

            src = self.queue.ensure_account_connection(session, "source")
            src.auth_status = AccountAuthStatus.CONNECTED.value
            src.last_connected_at = now
            src.last_checked_at = now
            src.last_discovery_at = now
            src.last_error = None
            src.required_action = None
            src.updated_at = now
            self.queue.resolve_open_issues(
                session, categories=(IssueCategory.SOURCE_INACCESSIBLE.value,), actor="discovery"
            )
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="SOURCE_DISCOVERY",
                message=(
                    f"Discovered @{username}: total_videos={len(acq.videos)}, "
                    f"new={added}, existing={duplicates}, lazy_download={not download_media}"
                ),
            )

        return {
            "method": "instaloader",
            "source_account": username,
            "discovered": len(acq.videos),
            "added": added,
            "duplicates_skipped": duplicates,
            "errors": acq.errors,
        }

    # --- Destination Account & Persistent Encrypted Auth (Requirements #4 & #5) ---

    def connect_destination_account(
        self,
        *,
        provider: str,
        username: str = "",
        account_identifier: str = "",
        access_token: Optional[str] = None,
        api_key: Optional[str] = None,
        profile_username: Optional[str] = None,
        webhook_url: Optional[str] = None,
        webhook_status_url: Optional[str] = None,
        webhook_secret: Optional[str] = None,
        webhook_idempotent: Optional[bool] = None,
        credential_expires_at: Optional[datetime] = None,
        test_after_save: bool = True,
    ) -> dict[str, Any]:
        """Persist encrypted destination credentials & provider selection across restarts/redeploys."""
        now = self._clock()
        clean_user = username.strip().lstrip("@")

        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            dest = self.queue.ensure_account_connection(session, "destination")
            existing_creds = self.cipher.decrypt_json(dest.credentials_encrypted)

            merged: dict[str, Any] = dict(existing_creds)
            merged["_provider"] = provider
            if account_identifier.strip():
                merged["account_identifier"] = account_identifier.strip()
            if access_token is not None and access_token.strip():
                merged["access_token"] = access_token.strip()
            if api_key is not None and api_key.strip():
                merged["api_key"] = api_key.strip()
            if profile_username is not None and profile_username.strip():
                merged["profile_username"] = profile_username.strip()
                if not account_identifier.strip():
                    merged["account_identifier"] = profile_username.strip()
            if webhook_url is not None and webhook_url.strip():
                merged["webhook_url"] = webhook_url.strip()
            if webhook_status_url is not None:
                merged["webhook_status_url"] = webhook_status_url.strip()
            if webhook_secret is not None and webhook_secret.strip():
                merged["webhook_secret"] = webhook_secret.strip()
            if webhook_idempotent is not None:
                merged["webhook_idempotent"] = bool(webhook_idempotent)

            dest.provider = provider
            if clean_user:
                dest.username = clean_user
                dest.profile_url = f"https://www.instagram.com/{clean_user}/"
            if merged.get("account_identifier"):
                dest.account_identifier = str(merged["account_identifier"])
            elif account_identifier.strip():
                dest.account_identifier = account_identifier.strip()

            dest.credentials_encrypted = self.cipher.encrypt_json(merged)
            if credential_expires_at is not None:
                dest.credential_expires_at = credential_expires_at
            dest.updated_at = now
            state.active_provider = provider
            state.updated_at = now

            self.cipher.save_encrypted_file("destination_credentials.enc", merged)
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="DESTINATION_CONNECTED",
                message=f"Updated destination provider to '{provider}' (account={dest.account_identifier or dest.username or 'unset'}).",
            )

        if test_after_save:
            return self.test_destination_connection()

        return {
            "role": "destination",
            "connected": True,
            "auth_status": AccountAuthStatus.CONNECTED.value,
            "provider": provider,
            "message": f"Saved encrypted configuration for '{provider}'.",
            "required_action": None,
            "reconnect_url": None,
            "account": self.get_account_summary("destination"),
        }

    def test_destination_connection(self, *, pause_on_failure: bool = True) -> dict[str, Any]:
        """Run authentication health check on the active destination publishing provider."""
        adapter = self.get_active_publisher()
        res = adapter.test_connection()
        now = self._clock()

        with self.db.session_scope() as session:
            dest = self.queue.ensure_account_connection(session, "destination")
            dest.provider = adapter.provider_name
            dest.auth_status = res.auth_status
            dest.last_checked_at = now
            dest.updated_at = now
            if res.account_identifier:
                dest.account_identifier = res.account_identifier
            if res.username:
                dest.username = res.username
                dest.profile_url = f"https://www.instagram.com/{res.username}/"
            if res.credential_expires_at is not None:
                dest.credential_expires_at = res.credential_expires_at
            dest.restrictions_json = json.dumps(res.restrictions) if res.restrictions else None
            dest.required_action = res.required_action

            extra = {}
            if dest.extra_metadata_json:
                try:
                    extra = json.loads(dest.extra_metadata_json)
                except json.JSONDecodeError:
                    extra = {}
            extra["reconnect_url"] = res.reconnect_url
            dest.extra_metadata_json = json.dumps(extra)

            if res.connected:
                dest.last_connected_at = now
                dest.last_error = None
                self.queue.resolve_open_issues(
                    session,
                    categories=(
                        IssueCategory.AUTH_EXPIRED.value,
                        IssueCategory.VERIFICATION_REQUIRED.value,
                        IssueCategory.ACCOUNT_RESTRICTED.value,
                    ),
                    actor="auth_health_check",
                )
            else:
                dest.last_error = self._sanitize(res.message)
                cat = IssueCategory.AUTH_EXPIRED
                if res.auth_status == "verification_required":
                    cat = IssueCategory.VERIFICATION_REQUIRED
                elif res.auth_status == "restricted":
                    cat = IssueCategory.ACCOUNT_RESTRICTED
                elif res.auth_status == "error":
                    cat = IssueCategory.PROVIDER_UNAVAILABLE

                if res.auth_status in ("expired", "verification_required", "restricted"):
                    self.queue.open_issue(
                        session,
                        category=cat,
                        affected_account=f"@{dest.username or dest.account_identifier or adapter.provider_name}",
                        summary=f"Destination {adapter.provider_name} auth issue ({res.auth_status})",
                        detail=res.message,
                        recommended_resolution=res.required_action
                        or _recommended_resolution_for_category(cat),
                        action_options=["reconnect_account", "test_destination", "resume"],
                    )

        if (
            pause_on_failure
            and not res.connected
            and res.auth_status in ("expired", "verification_required", "restricted")
        ):
            self.queue.pause_system(
                reason=f"Destination authentication check failed ({res.auth_status}): {res.message}",
                actor="auth_health_check",
            )
            self.notifier.notify_intervention_required(
                category=res.auth_status.upper(),
                reason=res.message,
            )

        return {
            "role": "destination",
            "connected": res.connected,
            "auth_status": res.auth_status,
            "provider": adapter.provider_name,
            "message": res.message,
            "required_action": res.required_action,
            "reconnect_url": res.reconnect_url,
            "account": self.get_account_summary("destination"),
        }

    def generate_destination_reconnect_url(self) -> Optional[str]:
        adapter = self.get_active_publisher()
        url = adapter.generate_reconnect_url()
        if url:
            with self.db.session_scope() as session:
                dest = self.queue.ensure_account_connection(session, "destination")
                extra = {}
                if dest.extra_metadata_json:
                    try:
                        extra = json.loads(dest.extra_metadata_json)
                    except json.JSONDecodeError:
                        extra = {}
                extra["reconnect_url"] = url
                dest.extra_metadata_json = json.dumps(extra)
                dest.updated_at = self._clock()
        return url

    def disconnect_destination_account(self) -> dict[str, Any]:
        """Wipe stored destination credentials securely and disable auto-publishing."""
        now = self._clock()
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            dest = self.queue.ensure_account_connection(session, "destination")
            dest.credentials_encrypted = None
            dest.credential_expires_at = None
            dest.auth_status = AccountAuthStatus.DISCONNECTED.value
            dest.last_error = None
            dest.required_action = "Connect a publishing provider in Accounts before resuming automated migration."
            dest.updated_at = now
            state.auto_publish_enabled = False
            state.updated_at = now
            self.queue.log_activity(
                session,
                level="WARNING",
                event_type="DESTINATION_DISCONNECTED",
                message="Destination account credentials wiped and auto-publishing disabled.",
            )
        self.cipher.delete_encrypted_file("destination_credentials.enc")
        return self.get_account_summary("destination")

    def get_account_summary(self, role: str) -> dict[str, Any]:
        with self.db.session_scope() as session:
            conn = self.queue.ensure_account_connection(session, role)
            creds = self.cipher.decrypt_json(conn.credentials_encrypted)
            has_creds = bool(
                creds.get("access_token")
                or creds.get("api_key")
                or creds.get("webhook_secret")
                or creds.get("webhook_url")
                or (role == "destination" and conn.provider == "official_api" and self.settings.instagram_access_token)
                or (role == "destination" and conn.provider == "upload_post" and self.settings.upload_post_api_key)
                or (role == "destination" and conn.provider == "webhook" and self.settings.publishing_webhook_url)
                or (role == "destination" and conn.provider in ("manual", "mock"))
            )
            restrictions: list[str] = []
            if conn.restrictions_json:
                try:
                    restrictions = json.loads(conn.restrictions_json)
                except json.JSONDecodeError:
                    restrictions = []
            reconnect_url: Optional[str] = None
            if conn.extra_metadata_json:
                try:
                    reconnect_url = json.loads(conn.extra_metadata_json).get("reconnect_url")
                except json.JSONDecodeError:
                    reconnect_url = None

            total_discovered = int(session.scalar(select(func.count(MigrationRecord.id))) or 0)
            published = int(
                session.scalar(
                    select(func.count(MigrationRecord.id)).where(
                        MigrationRecord.status == MigrationStatus.PUBLISHED.value
                    )
                )
                or 0
            )
            remaining = int(
                session.scalar(
                    select(func.count(MigrationRecord.id)).where(
                        MigrationRecord.status.in_(REMAINING_STATUSES)
                    )
                )
                or 0
            )

            return {
                "role": conn.role,
                "username": conn.username,
                "profile_url": conn.profile_url,
                "provider": conn.provider,
                "account_identifier": conn.account_identifier,
                "auth_status": conn.auth_status,
                "has_credentials": has_creds,
                "credential_expires_at": conn.credential_expires_at,
                "last_connected_at": conn.last_connected_at,
                "last_checked_at": conn.last_checked_at,
                "last_discovery_at": conn.last_discovery_at,
                "last_error": conn.last_error,
                "restrictions": restrictions,
                "required_action": conn.required_action,
                "reconnect_url": reconnect_url,
                "failed_acquisitions": conn.failed_acquisitions,
                "total_discovered": total_discovered,
                "already_migrated": published,
                "remaining": remaining,
            }

    def get_accounts_overview(self) -> dict[str, Any]:
        source = self.get_account_summary("source")
        destination = self.get_account_summary("destination")
        active_provider, creds = self._load_destination_credentials()
        providers = build_provider_catalog(
            self.settings,
            active_provider=active_provider,
            stored_credentials=creds,
            destination_account_id=destination.get("account_identifier"),
        )
        return {
            "source": source,
            "destination": destination,
            "providers": providers,
        }

    # --- Optional Outbound Proxy Configuration (Requirement #6) ---

    def get_proxy_settings(self) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            decrypted = self.cipher.decrypt_str(state.proxy_url_encrypted)
            env_url = self.settings.outbound_proxy_url.strip()
            effective = decrypted or env_url
            return {
                "enabled": state.proxy_enabled,
                "proxy_configured": bool(effective),
                "proxy_masked": sanitize_url_for_logs(effective) if effective else "",
                "timeout_seconds": state.proxy_timeout_seconds,
                "env_managed": bool(env_url and not decrypted),
            }

    def update_proxy_settings(
        self,
        *,
        enabled: bool,
        proxy_url: Optional[str] = None,
        clear_proxy_url: bool = False,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if clear_proxy_url:
                state.proxy_url_encrypted = None
            elif proxy_url is not None and proxy_url.strip():
                validated = validate_proxy_url(proxy_url)
                state.proxy_url_encrypted = self.cipher.encrypt_str(validated)
            if enabled and not (state.proxy_url_encrypted or self.settings.outbound_proxy_url.strip()):
                raise ValueError("Provide a valid http:// or https:// proxy URL before enabling proxy routing.")
            state.proxy_enabled = enabled
            state.proxy_timeout_seconds = timeout_seconds
            state.updated_at = self._clock()
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="PROXY_UPDATED",
                message=f"Outbound proxy {'enabled' if enabled else 'disabled'} (timeout={timeout_seconds}s).",
            )
        return self.get_proxy_settings()

    def test_proxy(self, *, client=None) -> dict[str, Any]:
        proxy_url = self.get_active_proxy_url()
        if not proxy_url:
            with self.db.session_scope() as session:
                state = self.queue.ensure_system_state(session)
                proxy_url = self.cipher.decrypt_str(state.proxy_url_encrypted) or self.settings.outbound_proxy_url.strip()
        if not proxy_url:
            return {
                "ok": False,
                "proxy": "",
                "status_code": None,
                "latency_ms": 0.0,
                "message": "No outbound proxy URL is configured.",
            }
        with self.db.session_scope() as session:
            timeout = self.queue.ensure_system_state(session).proxy_timeout_seconds
        res = test_proxy_connection(proxy_url, timeout_seconds=timeout, client=client)
        with self.db.session_scope() as session:
            if res["ok"]:
                self.queue.resolve_open_issues(
                    session, categories=(IssueCategory.PROXY_ERROR.value,), actor="proxy_test"
                )
            else:
                self.queue.open_issue(
                    session,
                    category=IssueCategory.PROXY_ERROR,
                    affected_account="outbound_proxy",
                    summary="Outbound proxy connection failed",
                    detail=str(res["message"]),
                    recommended_resolution=_recommended_resolution_for_category(IssueCategory.PROXY_ERROR),
                    action_options=["test_proxy", "open_settings", "dismiss"],
                )
        return res

    # --- Dashboard-Configurable Telegram Settings ---

    def get_telegram_settings(self) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            has_db_token = bool(self.cipher.decrypt_str(state.telegram_bot_token_encrypted))
            has_env_token = bool(self.settings.telegram_bot_token)
            chat_id = state.telegram_chat_id or self.settings.telegram_chat_id
            admin_ids = (
                state.telegram_authorized_admin_ids
                if state.telegram_authorized_admin_ids is not None
                else self.settings.telegram_authorized_admin_ids
            )
            source = "dashboard" if (has_db_token or state.telegram_chat_id) else (
                "environment" if (has_env_token or self.settings.telegram_chat_id) else "unconfigured"
            )
            return {
                "configured": bool((has_db_token or has_env_token) and chat_id),
                "bot_token_configured": has_db_token or has_env_token,
                "chat_id": chat_id or "",
                "authorized_admin_ids": admin_ids or "",
                "source": source,
            }

    def update_telegram_settings(
        self,
        *,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        authorized_admin_ids: Optional[str] = None,
        clear_bot_token: bool = False,
    ) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            if clear_bot_token:
                state.telegram_bot_token_encrypted = None
            elif bot_token is not None and bot_token.strip():
                state.telegram_bot_token_encrypted = self.cipher.encrypt_str(bot_token.strip())
            if chat_id is not None:
                state.telegram_chat_id = chat_id.strip() or None
            if authorized_admin_ids is not None:
                state.telegram_authorized_admin_ids = authorized_admin_ids.strip() or None
            state.updated_at = self._clock()
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="TELEGRAM_UPDATED",
                message="Updated Telegram notification configuration.",
            )
        self._hydrate_telegram_overrides()
        return self.get_telegram_settings()

    def test_telegram(self) -> dict[str, Any]:
        sent = self.notifier.notify_test()
        return {
            "sent": sent,
            "configured": self.notifier.is_configured,
            "message": (
                "Test Telegram notification sent successfully."
                if sent
                else "Telegram notification failed or bot token/chat ID is not configured."
            ),
        }

    # --- Action Required (Manual Intervention Center — Requirement #7) ---

    def list_issues(self, *, status: Optional[str] = None, limit: int = 100) -> dict[str, Any]:
        with self.db.session_scope() as session:
            open_count = int(
                session.scalar(
                    select(func.count(InterventionIssue.id)).where(
                        InterventionIssue.status == IssueStatus.OPEN.value
                    )
                )
                or 0
            )
            stmt = select(InterventionIssue)
            if status:
                stmt = stmt.where(InterventionIssue.status == status.upper())
            all_rows = list(session.scalars(stmt))
            items = list(session.scalars(stmt.order_by(desc(InterventionIssue.id)).limit(limit)))
            return {
                "open_count": open_count,
                "total": len(all_rows),
                "items": items,
            }

    def resolve_issue(
        self,
        issue_id: int,
        *,
        new_status: str = "RESOLVED",
        note: Optional[str] = None,
        actor: str = "administrator",
    ) -> InterventionIssue:
        with self.db.session_scope() as session:
            return self.queue.resolve_issue(
                session,
                issue_id,
                new_status=IssueStatus(new_status),
                actor=actor,
                note=note,
            )

    # --- First-Time Setup Wizard (9 Steps — Requirement #10) ---

    def get_setup_state(self) -> dict[str, Any]:
        stats = self.get_statistics()
        accounts = self.get_accounts_overview()
        tg = self.get_telegram_settings()
        proxy = self.get_proxy_settings()
        db_ok = self.db.check_health()
        ffmpeg_ok = MediaProcessor.is_ffmpeg_available() and MediaProcessor.is_ffprobe_available()

        src_done = bool(accounts["source"]["username"]) or stats["total_discovered"] > 0
        dest_done = bool(
            accounts["destination"]["username"] or accounts["destination"]["account_identifier"]
        ) or stats["publishing_provider"] in ("manual", "mock")
        active_provider_info = next(
            (p for p in accounts["providers"] if p["id"] == stats["publishing_provider"]),
            None,
        )
        provider_done = bool(active_provider_info and active_provider_info.get("configured"))

        steps = [
            {
                "number": 1,
                "title": "Administrator Access & Security",
                "done": True,
                "scope": "docker_env",
                "summary": "Dashboard login, CSRF tokens, login rate limiting, and internal API token are managed via Docker .env.",
            },
            {
                "number": 2,
                "title": "Source Account or Instagram Export",
                "done": src_done,
                "scope": "dashboard",
                "summary": (
                    f"Source @{accounts['source']['username'] or 'export'} ({stats['total_discovered']} videos discovered)."
                    if src_done
                    else "Enter source username/URL or upload an official Instagram Data Export ZIP."
                ),
            },
            {
                "number": 3,
                "title": "Destination Account",
                "done": dest_done,
                "scope": "dashboard",
                "summary": f"Destination: @{accounts['destination']['username'] or accounts['destination']['account_identifier'] or 'not set'}.",
            },
            {
                "number": 4,
                "title": "Publishing Provider",
                "done": provider_done,
                "scope": "dashboard",
                "summary": f"Active: {stats['publishing_provider']} ({'ready' if provider_done else 'needs credentials'}).",
            },
            {
                "number": 5,
                "title": "Telegram Notifications",
                "done": tg["configured"],
                "scope": "dashboard",
                "summary": "Connected" if tg["configured"] else "Optional — add Bot Token & Chat ID for mobile alerts.",
            },
            {
                "number": 6,
                "title": "Publishing Frequency & Timezone",
                "done": True,
                "scope": "dashboard",
                "summary": f"Every {stats['publishing_interval_hours']}h at {stats['preferred_publish_time']} ({stats['timezone']}, {stats['migration_ordering']}).",
            },
            {
                "number": 7,
                "title": "Connectivity & Media Processing Check",
                "done": db_ok and ffmpeg_ok and not stats["disk_low"],
                "scope": "diagnostic",
                "summary": f"SQLite={'OK' if db_ok else 'ERR'}, FFmpeg={'OK' if ffmpeg_ok else 'ERR'}, Free Disk={stats['free_disk_mb']:.0f} MB.",
            },
            {
                "number": 8,
                "title": "Preview First Migration & Dry Run",
                "done": stats["total_discovered"] > 0,
                "scope": "dashboard",
                "summary": "Inspect video thumbnail/caption and run Dry-Run validation (publishes nothing).",
            },
            {
                "number": 9,
                "title": "Administrator Approval & Enable Scheduling",
                "done": stats["setup_completed"],
                "scope": "dashboard",
                "summary": "Explicitly confirm setup completion and optionally enable automatic publishing.",
            },
        ]

        return {
            "setup_completed": stats["setup_completed"],
            "setup_step": stats["setup_step"],
            "steps": steps,
            "diagnostics": {
                "database_ok": db_ok,
                "ffmpeg_ok": ffmpeg_ok,
                "disk_ok": not stats["disk_low"],
                "free_disk_mb": stats["free_disk_mb"],
                "proxy_enabled": proxy["enabled"],
                "telegram_configured": tg["configured"],
                "provider_configured": provider_done,
                "total_discovered": stats["total_discovered"],
            },
        }

    def update_setup_state(
        self,
        *,
        step: int,
        completed: Optional[bool] = None,
        enable_auto_publish: Optional[bool] = None,
    ) -> dict[str, Any]:
        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            state.setup_step = max(1, min(9, step))
            if completed is not None:
                state.setup_completed = bool(completed)
            if enable_auto_publish is not None:
                state.auto_publish_enabled = bool(enable_auto_publish)
            state.updated_at = self._clock()
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="SETUP_WIZARD_UPDATED",
                message=(
                    f"Setup wizard step={state.setup_step}, completed={state.setup_completed}, "
                    f"auto_publish={state.auto_publish_enabled}."
                ),
            )
        return self.get_setup_state()

    # --- Content Import (Method A & Method B) ---

    def _check_disk_or_raise(self) -> None:
        try:
            self.storage.assert_sufficient_disk_space()
        except InsufficientDiskSpaceError as exc:
            disk = self.storage.get_disk_usage()
            with self.db.session_scope() as session:
                self.queue.open_issue(
                    session,
                    category=IssueCategory.LOW_DISK_SPACE,
                    affected_account="vps_storage",
                    summary=f"Low VPS disk space ({disk.free_mb:.0f} MB free)",
                    detail=str(exc),
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.LOW_DISK_SPACE
                    ),
                    action_options=["run_cleanup", "resume"],
                )
                self.queue.log_activity(
                    session,
                    level="ERROR",
                    event_type="LOW_DISK_SPACE",
                    message=str(exc),
                )
            self.notifier.notify_low_disk_space(free_mb=disk.free_mb, threshold_mb=disk.threshold_mb)
            raise

    def import_content(
        self,
        *,
        method: str = "export",
        source_path: Optional[str] = None,
        source_account: Optional[str] = None,
        max_items: Optional[int] = None,
        download_media: bool = False,
    ) -> dict[str, Any]:
        """Acquire videos from an Instagram export or Instaloader and enqueue unique records."""
        if method == "instaloader":
            raw_acc = source_account or self.settings.source_instagram_username
            if not self.settings.instaloader_enabled:
                raise AccountRestrictionError(
                    "Instaloader acquisition is disabled by configuration (INSTALOADER_ENABLED=false). "
                    "Use Instagram Export Import or Source Discovery in Accounts."
                )
            return self.discover_source_content(
                source_input=raw_acc or None,
                max_items=max_items,
                download_media=download_media,
            )

        account = (source_account or self.settings.source_instagram_username or "unknown_account").strip().lstrip("@")
        if account and account != "unknown_account":
            try:
                account, _ = normalize_instagram_source(account)
            except ValueError:
                pass

        self._check_disk_or_raise()

        if method != "export":
            raise ValueError(f"Unsupported import method: {method}")

        resolved_path = self._resolve_import_path(source_path)
        adapter = InstagramExportAdapter()
        acq = adapter.acquire(
            source_account=account,
            staging_dir=self.settings.media_pending_dir,
            source_path=resolved_path,
            max_items=max_items,
        )

        added = 0
        duplicates = 0
        now = self._clock()
        with self.db.session_scope() as session:
            for video in acq.videos:
                thumb_path: Optional[str] = None
                if video.local_media_path:
                    thumb = self.media_processor.generate_thumbnail(
                        video.local_media_path, f"thumb_{video.source_shortcode}"
                    )
                    thumb_path = str(thumb) if thumb else None
                _, created = self.queue.add_record_if_unique(
                    session,
                    source_account=video.source_account,
                    source_shortcode=video.source_shortcode,
                    source_url=video.source_url,
                    original_caption=video.original_caption,
                    original_published_at=video.original_published_at,
                    local_media_path=str(video.local_media_path) if video.local_media_path else None,
                    thumbnail_path=thumb_path,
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

            src = self.queue.ensure_account_connection(session, "source")
            if account != "unknown_account":
                src.username = account
                src.profile_url = f"https://www.instagram.com/{account}/"
            src.last_discovery_at = now
            src.last_connected_at = now
            src.auth_status = AccountAuthStatus.CONNECTED.value
            src.updated_at = now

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
            if self.settings.app_env == "production":
                resolved = candidate.resolve()
                allowed_root = self.settings.data_dir.resolve()
                if not str(resolved).startswith(str(allowed_root)):
                    raise ValueError("Import source_path must reside inside DATA_DIR in production.")
            return candidate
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
                "outcome": "dry_run_ok",
                "message": (
                    f"Record #{record_id} is queued for lazy on-demand download. "
                    "Media will be downloaded and FFprobe-validated when migrated. No content published."
                ),
                "migration": self.get_record(record_id),
            }

        try:
            probe = self.media_processor.probe(
                Path(media_path_str),
                publishing_provider=self.publisher.provider_name,
            )
            thumb = self.media_processor.generate_thumbnail(
                Path(media_path_str), f"thumb_{record_id}"
            )
            with self.db.session_scope() as session:
                rec = session.get(MigrationRecord, record_id)
                if rec:
                    rec.video_duration = probe.duration
                    rec.media_size = probe.file_size
                    rec.media_metadata_json = json.dumps(probe.to_dict())
                    if thumb:
                        rec.thumbnail_path = str(thumb)
                    rec.updated_at = self._clock()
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
        """Process one eligible video through lazy download, validation, publishing, verification, and notification."""
        # Check any timed-out pending external jobs first
        self.poll_pending_external_jobs()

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
        active_publisher = self.get_active_publisher()
        with self.db.session_scope() as session:
            rec = session.get(MigrationRecord, record_id)
            state = self.queue.ensure_system_state(session)
            if rec is None:
                return {"outcome": "empty_queue", "message": "Record disappeared.", "migration": None}
            auto_publish = state.auto_publish_enabled
            media_path_str = rec.local_media_path
            remote_media_url = rec.remote_media_url
            source_account = rec.source_account
            shortcode = rec.source_shortcode
            media_sha256 = rec.media_sha256
            effective_caption = self.media_processor.format_caption(rec.effective_caption)

        # 2. Disk space check before download or FFmpeg conversion
        try:
            self._check_disk_or_raise()
        except InsufficientDiskSpaceError as exc:
            self.queue.transition_status(
                record_id,
                MigrationStatus.PAUSED,
                last_error=str(exc),
                last_error_code=exc.code,
            )
            self.queue.pause_system(reason=str(exc), actor="disk_monitor", migration_id=record_id)
            return {
                "outcome": "paused",
                "message": str(exc),
                "migration": self.get_record(record_id),
            }

        # 3. Lazy on-demand media download when discovered without eager download
        if not media_path_str or not Path(media_path_str).is_file():
            if remote_media_url or source_account:
                try:
                    self.queue.transition_status(record_id, MigrationStatus.DOWNLOADING)
                    dl_adapter = InstaloaderAcquisitionAdapter(
                        self.settings, proxy_url=self.get_active_proxy_url()
                    )
                    dl_path, dl_sha, dl_size = dl_adapter.download_single_video(
                        source_account=source_account,
                        shortcode=shortcode,
                        staging_dir=self.settings.media_pending_dir,
                        remote_media_url=remote_media_url,
                    )
                    media_path_str = str(dl_path)
                    media_sha256 = dl_sha
                    self.queue.transition_status(
                        record_id,
                        MigrationStatus.VALIDATING,
                        local_media_path=media_path_str,
                        media_sha256=dl_sha,
                        media_size=dl_size,
                    )
                except AccountInterventionRequiredError as exc:
                    self.queue.transition_status(
                        record_id,
                        MigrationStatus.PAUSED,
                        last_error=str(exc),
                        last_error_code=exc.code,
                    )
                    with self.db.session_scope() as session:
                        src = self.queue.ensure_account_connection(session, "source")
                        src.failed_acquisitions += 1
                        src.last_error = self._sanitize(str(exc))
                        self.queue.open_issue(
                            session,
                            category=IssueCategory.SOURCE_INACCESSIBLE,
                            affected_account=f"@{source_account}",
                            migration_id=record_id,
                            summary=f"Source download restricted for {shortcode}",
                            detail=str(exc),
                            recommended_resolution=_recommended_resolution_for_category(
                                IssueCategory.SOURCE_INACCESSIBLE
                            ),
                            action_options=["test_source", "import_export", "resume"],
                        )
                    self.queue.pause_system(
                        reason=str(exc), actor=f"download_guard:{exc.code}", migration_id=record_id
                    )
                    self.notifier.notify_intervention_required(
                        category=exc.code, reason=str(exc), source_shortcode=shortcode
                    )
                    return {
                        "outcome": "paused",
                        "message": str(exc),
                        "migration": self.get_record(record_id),
                    }
                except Exception as exc:
                    err_msg = f"Failed to retrieve media for #{record_id} ({shortcode}): {exc}"
                    rec_failed = self.queue.transition_status(
                        record_id,
                        MigrationStatus.FAILED,
                        last_error=err_msg,
                        last_error_code="DOWNLOAD_FAILED",
                        increment_attempts=True,
                    )
                    with self.db.session_scope() as session:
                        src = self.queue.ensure_account_connection(session, "source")
                        src.failed_acquisitions += 1
                        self.queue.open_issue(
                            session,
                            category=IssueCategory.SOURCE_INACCESSIBLE,
                            affected_account=f"@{source_account}",
                            migration_id=record_id,
                            summary=f"Media download failed for #{record_id} ({shortcode})",
                            detail=err_msg,
                            recommended_resolution=_recommended_resolution_for_category(
                                IssueCategory.SOURCE_INACCESSIBLE
                            ),
                            action_options=["retry", "skip", "import_export"],
                        )
                    self.notifier.notify_failed(
                        source_shortcode=shortcode,
                        error_code="DOWNLOAD_FAILED",
                        error_message=err_msg,
                        attempts=rec_failed.attempts,
                    )
                    return {
                        "outcome": "failed",
                        "message": err_msg,
                        "migration": self.get_record(record_id),
                    }
            else:
                err_msg = f"Local media file missing for record #{record_id} ({shortcode})."
                rec_failed = self.queue.transition_status(
                    record_id,
                    MigrationStatus.FAILED,
                    last_error=err_msg,
                    last_error_code="INVALID_MEDIA",
                    increment_attempts=True,
                )
                with self.db.session_scope() as session:
                    self.queue.open_issue(
                        session,
                        category=IssueCategory.INVALID_MEDIA,
                        affected_account=f"@{source_account}",
                        migration_id=record_id,
                        summary=f"Missing media file for #{record_id} ({shortcode})",
                        detail=err_msg,
                        recommended_resolution=_recommended_resolution_for_category(
                            IssueCategory.INVALID_MEDIA
                        ),
                        action_options=["skip", "import_export"],
                    )
                self.notifier.notify_failed(
                    source_shortcode=shortcode,
                    error_code="INVALID_MEDIA",
                    error_message=err_msg,
                    attempts=rec_failed.attempts,
                )
                return {
                    "outcome": "failed",
                    "message": err_msg,
                    "migration": self.get_record(record_id),
                }

        # 4. Validate, generate thumbnail, and conditionally convert via FFprobe/FFmpeg
        try:
            ready_path, probe_info, was_converted = self.media_processor.validate_and_prepare(
                Path(media_path_str),
                publishing_provider=active_publisher.provider_name,
            )
            thumb = self.media_processor.generate_thumbnail(
                ready_path, f"thumb_{record_id}_{shortcode}"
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
                self.queue.open_issue(
                    session,
                    category=IssueCategory.INVALID_MEDIA,
                    affected_account=f"@{source_account}",
                    migration_id=record_id,
                    summary=f"Incompatible video #{record_id} ({shortcode})",
                    detail=str(exc),
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.INVALID_MEDIA
                    ),
                    action_options=["skip", "retry"],
                )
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
            thumbnail_path=str(thumb) if thumb else None,
            video_duration=probe_info.duration,
            media_size=probe_info.file_size,
            media_metadata=probe_info.to_dict(),
            clear_error=True,
        )

        # 5. Safety check: if manual provider OR auto_publish is disabled without force_publish
        if active_publisher.requires_manual_approval or (not auto_publish and not force_publish):
            self.queue.transition_status(
                record_id,
                MigrationStatus.AWAITING_APPROVAL,
                clear_error=True,
            )
            reason = (
                "Prepared for manual publication and approval (semi-automated mode)."
                if active_publisher.requires_manual_approval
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
                    if active_publisher.requires_manual_approval
                    else "auto_publish_disabled"
                ),
                "message": reason,
                "migration": self.get_record(record_id),
            }

        # 6. Automated publishing with bounded retries for transient errors ONLY
        return self._publish_and_verify(
            publisher=active_publisher,
            record_id=record_id,
            shortcode=shortcode,
            media_path=ready_path,
            media_sha256=media_sha256,
            caption=effective_caption,
            media_size=probe_info.file_size,
            video_duration=probe_info.duration,
        )

    def _record_destination_auth_issue(
        self,
        *,
        exc: AccountInterventionRequiredError,
        provider_name: str,
        record_id: int,
        shortcode: str,
    ) -> None:
        cat = _issue_category_for_exception(exc)
        auth_status = AccountAuthStatus.EXPIRED.value
        if cat == IssueCategory.VERIFICATION_REQUIRED:
            auth_status = AccountAuthStatus.VERIFICATION_REQUIRED.value
        elif cat == IssueCategory.ACCOUNT_RESTRICTED:
            auth_status = AccountAuthStatus.RESTRICTED.value

        with self.db.session_scope() as session:
            dest = self.queue.ensure_account_connection(session, "destination")
            dest.auth_status = auth_status
            dest.last_error = self._sanitize(str(exc))
            dest.required_action = _recommended_resolution_for_category(cat)
            dest.updated_at = self._clock()
            self.queue.open_issue(
                session,
                category=cat,
                affected_account=f"@{dest.username or dest.account_identifier or provider_name}",
                migration_id=record_id,
                summary=f"{exc.code} while publishing {shortcode}",
                detail=str(exc),
                recommended_resolution=_recommended_resolution_for_category(cat),
                action_options=["reconnect_account", "test_destination", "resume"],
            )

    def _publish_and_verify(
        self,
        *,
        publisher: PublishingAdapter,
        record_id: int,
        shortcode: str,
        media_path: Path,
        media_sha256: Optional[str],
        caption: str,
        media_size: int,
        video_duration: Optional[float],
    ) -> dict[str, Any]:
        max_retries = self.settings.max_infra_retries
        attempt = 0
        idempotency_key = f"ig-mig-{record_id}-{(media_sha256 or shortcode)[:16]}"

        def _on_container_created(container_id: str) -> None:
            self.queue.transition_status(
                record_id,
                MigrationStatus.UPLOADING,
                destination_container_id=container_id,
            )

        def _on_external_submitted(external_job_id: str, ext_status: str) -> None:
            self.queue.transition_status(
                record_id,
                MigrationStatus.UPLOADING,
                external_job_id=external_job_id,
                external_job_status=ext_status,
                external_submitted_at=self._clock(),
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
                media_sha256=media_sha256,
                video_duration=video_duration,
                destination_account_id=self.settings.destination_instagram_account_id,
                idempotency_key=idempotency_key,
                on_container_created=_on_container_created,
                on_external_submitted=_on_external_submitted,
            )

            try:
                pub_result = publisher.publish(req)
                break
            except AccountInterventionRequiredError as exc:
                self.queue.transition_status(
                    record_id,
                    MigrationStatus.PAUSED,
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                self._record_destination_auth_issue(
                    exc=exc,
                    provider_name=publisher.provider_name,
                    record_id=record_id,
                    shortcode=shortcode,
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
                    external_job_status="UNCERTAIN",
                    last_error=str(exc),
                    last_error_code=exc.code,
                )
                with self.db.session_scope() as session:
                    state = self.queue.ensure_system_state(session)
                    state.last_error = self._sanitize(str(exc))
                    state.last_error_at = self._clock()
                    self.queue.open_issue(
                        session,
                        category=IssueCategory.UNCERTAIN_PUBLICATION,
                        affected_account=publisher.provider_name,
                        migration_id=record_id,
                        summary=f"Uncertain publication for #{record_id} ({shortcode})",
                        detail=str(exc),
                        recommended_resolution=_recommended_resolution_for_category(
                            IssueCategory.UNCERTAIN_PUBLICATION
                        ),
                        action_options=["reconcile_published", "reconcile_requeue", "skip"],
                    )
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
                    state.last_error_at = self._clock()
                    self.queue.open_issue(
                        session,
                        category=IssueCategory.PROVIDER_UNAVAILABLE,
                        affected_account=publisher.provider_name,
                        migration_id=record_id,
                        summary=f"Provider unavailable for #{record_id} ({shortcode})",
                        detail=str(exc),
                        recommended_resolution=_recommended_resolution_for_category(
                            IssueCategory.PROVIDER_UNAVAILABLE
                        ),
                        action_options=["retry", "skip"],
                    )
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
                cat = _issue_category_for_exception(exc)
                with self.db.session_scope() as session:
                    state = self.queue.ensure_system_state(session)
                    state.last_error = self._sanitize(str(exc))
                    state.last_error_at = self._clock()
                    self.queue.open_issue(
                        session,
                        category=cat,
                        affected_account=publisher.provider_name,
                        migration_id=record_id,
                        summary=f"Publication failed for #{record_id} ({shortcode})",
                        detail=str(exc),
                        recommended_resolution=_recommended_resolution_for_category(cat),
                        action_options=["retry", "skip"],
                    )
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
                external_job_id=pub_result.external_job_id,
                external_job_status=pub_result.external_job_status,
                clear_error=True,
            )
            return {
                "outcome": "awaiting_approval",
                "message": "Video prepared for manual approval.",
                "migration": self.get_record(record_id),
            }

        # Async webhook submission awaiting signed callback confirmation
        if pub_result.awaiting_callback:
            self.queue.transition_status(
                record_id,
                MigrationStatus.VERIFYING,
                destination_post_id=pub_result.destination_post_id,
                destination_post_url=pub_result.destination_post_url,
                external_job_id=pub_result.external_job_id or idempotency_key,
                external_job_status="SUBMITTED",
                external_submitted_at=self._clock(),
                clear_error=True,
            )
            with self.db.session_scope() as session:
                self.queue.log_activity(
                    session,
                    level="INFO",
                    event_type="WEBHOOK_SUBMITTED",
                    migration_id=record_id,
                    message=(
                        f"Submitted #{record_id} ({shortcode}) to webhook bridge "
                        f"(job_id={pub_result.external_job_id or idempotency_key}); awaiting signed callback."
                    ),
                )
            return {
                "outcome": "awaiting_callback",
                "message": (
                    f"Submitted to webhook bridge (job_id={pub_result.external_job_id or idempotency_key}). "
                    "Awaiting signed callback confirmation before marking PUBLISHED."
                ),
                "migration": self.get_record(record_id),
            }

        # Step 6: Independent Verification Phase
        self.queue.transition_status(
            record_id,
            MigrationStatus.VERIFYING,
            destination_post_id=pub_result.destination_post_id,
            destination_post_url=pub_result.destination_post_url,
            destination_container_id=pub_result.destination_container_id,
            external_job_id=pub_result.external_job_id,
            external_job_status=pub_result.external_job_status,
        )

        try:
            verify_target = pub_result.external_job_id if publisher.provider_name == "webhook" else (
                pub_result.destination_post_id or pub_result.external_job_id or ""
            )
            verify_res = publisher.verify(verify_target)
            if not verify_res.verified:
                raise UncertainPublicationError(
                    f"Publication verification returned unverified: {verify_res.detail}"
                )
        except AccountInterventionRequiredError as exc:
            self.queue.transition_status(
                record_id,
                MigrationStatus.NEEDS_REVIEW,
                last_error=str(exc),
                last_error_code=exc.code,
            )
            self._record_destination_auth_issue(
                exc=exc,
                provider_name=publisher.provider_name,
                record_id=record_id,
                shortcode=shortcode,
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
                external_job_status="UNCERTAIN",
                last_error=str(exc),
                last_error_code=exc.code,
            )
            with self.db.session_scope() as session:
                state = self.queue.ensure_system_state(session)
                state.last_error = self._sanitize(str(exc))
                state.last_error_at = self._clock()
                self.queue.open_issue(
                    session,
                    category=IssueCategory.UNCERTAIN_PUBLICATION,
                    affected_account=publisher.provider_name,
                    migration_id=record_id,
                    summary=f"Verification uncertain for #{record_id} ({shortcode})",
                    detail=str(exc),
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.UNCERTAIN_PUBLICATION
                    ),
                    action_options=["reconcile_published", "reconcile_requeue", "skip"],
                )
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
        return self._finalize_published(
            record_id=record_id,
            shortcode=shortcode,
            post_id=final_post_id,
            post_url=final_post_url,
            event_type="PUBLISHED",
        )

    def _finalize_published(
        self,
        *,
        record_id: int,
        shortcode: str,
        post_id: Optional[str],
        post_url: Optional[str],
        event_type: str = "PUBLISHED",
    ) -> dict[str, Any]:
        pub_time = self._clock()
        self.queue.transition_status(
            record_id,
            MigrationStatus.PUBLISHED,
            destination_post_id=post_id,
            destination_post_url=post_url,
            external_job_status="PUBLISHED",
            published_at=pub_time,
            clear_error=True,
        )

        with self.db.session_scope() as session:
            state = self.queue.ensure_system_state(session)
            state.last_successful_published_at = pub_time
            state.updated_at = pub_time
            dest = self.queue.ensure_account_connection(session, "destination")
            dest.auth_status = AccountAuthStatus.CONNECTED.value
            dest.last_connected_at = pub_time
            dest.last_error = None
            dest.updated_at = pub_time
            self.queue.resolve_open_issues(session, migration_id=record_id, actor="published")
            self.queue.log_activity(
                session,
                level="INFO",
                event_type=event_type,
                migration_id=record_id,
                message=f"Published #{record_id} ({shortcode}) -> {post_url or post_id}",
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
            destination_url=post_url,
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

    # --- Signed Webhook Callback & Pending External Job Timeout Handling (Requirement #8) ---

    def handle_webhook_callback(
        self,
        *,
        raw_body: bytes,
        timestamp: str,
        signature: str,
        nonce: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Process an authenticated, timestamped, replay-protected webhook publication callback."""
        _, creds = self._load_destination_credentials()
        secret = str(creds.get("webhook_secret") or self.settings.publishing_webhook_secret or "").strip()
        if not secret:
            raise PermissionError("Webhook callback secret is not configured.")

        if not verify_webhook_callback_signature(
            secret=secret,
            timestamp=timestamp,
            signature_header=signature,
            raw_body=raw_body,
            now_ts=int(self._clock().timestamp()),
            max_age_seconds=self.settings.publishing_webhook_callback_max_age_seconds,
        ):
            raise PermissionError("Invalid or expired webhook callback signature.")

        if not nonce or len(nonce) < 8:
            raise PermissionError("Missing or invalid X-Migration-Nonce replay header.")

        with self.db.session_scope() as session:
            if not self.queue.claim_webhook_nonce(session, nonce):
                raise PermissionError("Replayed webhook callback nonce rejected.")

            ext_id = str(payload.get("external_job_id") or "")
            rec = session.scalar(
                select(MigrationRecord).where(MigrationRecord.external_job_id == ext_id)
            )
            if rec is None:
                raise KeyError(f"No migration record found for external_job_id={ext_id}")
            record_id = rec.id
            shortcode = rec.source_shortcode
            current_status = rec.status

        if current_status == MigrationStatus.PUBLISHED.value:
            return {"accepted": True, "status": "already_published", "migration_id": record_id}

        cb_status = str(payload.get("status") or "").lower()
        if cb_status in ("submitted", "processing"):
            self.queue.transition_status(
                record_id,
                MigrationStatus.VERIFYING,
                external_job_status=cb_status.upper(),
            )
            return {"accepted": True, "status": cb_status, "migration_id": record_id}

        if cb_status == "published":
            post_id = payload.get("destination_post_id")
            post_url = payload.get("destination_post_url")
            if not post_id and not post_url:
                raise ValueError("Published callback must provide destination_post_id or destination_post_url.")
            self._finalize_published(
                record_id=record_id,
                shortcode=shortcode,
                post_id=str(post_id) if post_id else ext_id,
                post_url=str(post_url) if post_url else None,
                event_type="WEBHOOK_CALLBACK_PUBLISHED",
            )
            return {"accepted": True, "status": "published", "migration_id": record_id}

        if cb_status == "failed":
            err = self._sanitize(str(payload.get("error") or "Webhook callback reported failure"))
            rec_failed = self.queue.transition_status(
                record_id,
                MigrationStatus.FAILED,
                external_job_status="FAILED",
                last_error=err,
                last_error_code="WEBHOOK_CALLBACK_FAILED",
            )
            with self.db.session_scope() as session:
                self.queue.open_issue(
                    session,
                    category=IssueCategory.PROVIDER_UNAVAILABLE,
                    affected_account="webhook",
                    migration_id=record_id,
                    summary=f"Webhook bridge failed publishing #{record_id} ({shortcode})",
                    detail=err,
                    recommended_resolution=_recommended_resolution_for_category(
                        IssueCategory.PROVIDER_UNAVAILABLE
                    ),
                    action_options=["retry", "skip"],
                )
            self.notifier.notify_failed(
                source_shortcode=shortcode,
                error_code="WEBHOOK_CALLBACK_FAILED",
                error_message=err,
                attempts=rec_failed.attempts,
            )
            return {"accepted": True, "status": "failed", "migration_id": record_id}

        # uncertain
        err = self._sanitize(str(payload.get("error") or "Webhook callback reported uncertain outcome"))
        self.queue.transition_status(
            record_id,
            MigrationStatus.NEEDS_REVIEW,
            external_job_status="UNCERTAIN",
            last_error=err,
            last_error_code="UNCERTAIN_PUBLICATION",
        )
        with self.db.session_scope() as session:
            self.queue.open_issue(
                session,
                category=IssueCategory.UNCERTAIN_PUBLICATION,
                affected_account="webhook",
                migration_id=record_id,
                summary=f"Uncertain webhook publication for #{record_id} ({shortcode})",
                detail=err,
                recommended_resolution=_recommended_resolution_for_category(
                    IssueCategory.UNCERTAIN_PUBLICATION
                ),
                action_options=["reconcile_published", "reconcile_requeue", "skip"],
            )
        return {"accepted": True, "status": "needs_review", "migration_id": record_id}

    def poll_pending_external_jobs(self) -> int:
        """Mark timed-out external VERIFYING jobs as NEEDS_REVIEW so they never hang silently."""
        timeout_seconds = self.settings.publishing_webhook_poll_timeout_seconds
        now = self._clock()
        timed_out = 0
        with self.db.session_scope() as session:
            pending = list(
                session.scalars(
                    select(MigrationRecord).where(
                        MigrationRecord.status == MigrationStatus.VERIFYING.value,
                        MigrationRecord.external_job_id.is_not(None),
                        MigrationRecord.external_submitted_at.is_not(None),
                    )
                )
            )
            for rec in pending:
                submitted = rec.external_submitted_at
                if submitted is None:
                    continue
                if submitted.tzinfo is None:
                    submitted = submitted.replace(tzinfo=timezone.utc)
                if now - submitted > timedelta(seconds=timeout_seconds):
                    rec.status = MigrationStatus.NEEDS_REVIEW.value
                    rec.external_job_status = "UNCERTAIN"
                    rec.last_error_code = "PUBLICATION_CALLBACK_TIMEOUT"
                    rec.last_error = (
                        f"Timed out waiting >{timeout_seconds}s for publication confirmation "
                        f"(external_job_id={rec.external_job_id}). Verify destination profile and reconcile."
                    )
                    rec.updated_at = now
                    self.queue.open_issue(
                        session,
                        category=IssueCategory.UNCERTAIN_PUBLICATION,
                        affected_account="webhook",
                        migration_id=rec.id,
                        summary=f"Publication confirmation timed out (#{rec.id} {rec.source_shortcode})",
                        detail=rec.last_error,
                        recommended_resolution=_recommended_resolution_for_category(
                            IssueCategory.UNCERTAIN_PUBLICATION
                        ),
                        action_options=["reconcile_published", "reconcile_requeue", "skip"],
                    )
                    timed_out += 1
        return timed_out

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
        """Approve a staged video (confirm manual post or trigger automated publish if unpaused)."""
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

        active_publisher = self.get_active_publisher()
        if publish_now and not active_publisher.requires_manual_approval:
            # Global pause MUST apply to every publishing entry point!
            with self.db.session_scope() as session:
                state = self.queue.ensure_system_state(session)
                if state.is_paused:
                    return {
                        "outcome": "paused",
                        "message": state.pause_reason or "Migration is currently paused.",
                        "migration": self.get_record(migration_id),
                    }
            self.queue.transition_status(migration_id, MigrationStatus.READY, clear_error=True)
            return self.run_next(force_publish=True, migration_id=migration_id)

        # Manual confirmation path
        post_id = destination_post_id or f"manual_{rec.source_shortcode}_{rec.id}"
        return self._finalize_published(
            record_id=migration_id,
            shortcode=rec.source_shortcode,
            post_id=post_id,
            post_url=destination_post_url,
            event_type="MANUAL_APPROVED",
        )

    def retry_migration(self, migration_id: int) -> MigrationRecord:
        """Requeue an eligible FAILED, PAUSED, or SKIPPED record back to DOWNLOADED/PENDING."""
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
        updated = self.queue.transition_status(migration_id, target_status, clear_error=True)
        with self.db.session_scope() as session:
            self.queue.resolve_open_issues(session, migration_id=migration_id, actor="retry")
            self.queue.log_activity(
                session,
                level="INFO",
                event_type="RETRY_QUEUED",
                migration_id=migration_id,
                message=f"Requeued record #{migration_id} ({rec.source_shortcode}) to {target_status.value}.",
            )
        return updated

    def skip_migration(self, migration_id: int) -> MigrationRecord:
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")
        if rec.status == MigrationStatus.PUBLISHED.value:
            raise ValueError("Cannot skip an already published record.")
        updated = self.queue.transition_status(migration_id, MigrationStatus.SKIPPED)
        with self.db.session_scope() as session:
            self.queue.resolve_open_issues(session, migration_id=migration_id, actor="skip")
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
        """Manually reconcile an uncertain NEEDS_REVIEW (or VERIFYING / FAILED) record."""
        rec = self.get_record(migration_id)
        if rec is None:
            raise KeyError(f"Migration record #{migration_id} not found")
        if rec.status not in (
            MigrationStatus.NEEDS_REVIEW.value,
            MigrationStatus.FAILED.value,
            MigrationStatus.VERIFYING.value,
        ):
            raise ValueError(
                f"Record #{migration_id} is in status {rec.status} and does not require reconciliation."
            )

        if resolution == "mark_published":
            pub_time = self._clock()
            updated = self.queue.transition_status(
                migration_id,
                MigrationStatus.PUBLISHED,
                destination_post_id=destination_post_id or rec.destination_post_id or f"reconciled_{migration_id}",
                destination_post_url=destination_post_url or rec.destination_post_url,
                external_job_status="PUBLISHED",
                published_at=pub_time,
                clear_error=True,
            )
        elif resolution == "requeue":
            target = MigrationStatus.DOWNLOADED if rec.local_media_path else MigrationStatus.PENDING
            updated = self.queue.transition_status(
                migration_id, target, external_job_status=None, clear_error=True
            )
        elif resolution == "skip":
            updated = self.queue.transition_status(
                migration_id, MigrationStatus.SKIPPED, clear_error=True
            )
        else:
            raise ValueError(f"Invalid reconciliation resolution: {resolution}")

        with self.db.session_scope() as session:
            self.queue.resolve_open_issues(session, migration_id=migration_id, actor="reconcile")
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
            rec.updated_at = self._clock()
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
            rec.updated_at = self._clock()
            session.flush()
            return rec

    # --- Global Controls & Settings ---

    def pause(self, *, reason: str, actor: str = "administrator") -> dict[str, Any]:
        state = self.queue.pause_system(reason=reason, actor=actor)
        self.notifier.notify_paused(reason=reason, automatic=(actor != "administrator"))
        return {"is_paused": state.is_paused, "pause_reason": state.pause_reason}

    def resume(self, *, actor: str = "administrator", verify_auth: bool = False) -> dict[str, Any]:
        """Resume global scheduling; optionally verify provider reconnection first if paused by auth failure."""
        if verify_auth:
            with self.db.session_scope() as session:
                dest = self.queue.ensure_account_connection(session, "destination")
                dest_unhealthy = dest.auth_status in (
                    AccountAuthStatus.EXPIRED.value,
                    AccountAuthStatus.VERIFICATION_REQUIRED.value,
                    AccountAuthStatus.RESTRICTED.value,
                )
            if dest_unhealthy:
                check = self.test_destination_connection(pause_on_failure=False)
                if not check["connected"]:
                    raise AuthenticationError(
                        f"Cannot resume until destination connection succeeds: {check['message']}"
                    )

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
            state.updated_at = self._clock()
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

    def ensure_record_thumbnail(self, migration_id: int) -> Optional[Path]:
        rec = self.get_record(migration_id)
        if rec is None:
            return None
        if rec.thumbnail_path and Path(rec.thumbnail_path).is_file():
            return Path(rec.thumbnail_path)
        media_str = rec.processed_media_path or rec.local_media_path
        if not media_str or not Path(media_str).is_file():
            return None
        thumb = self.media_processor.generate_thumbnail(
            Path(media_str), f"thumb_{rec.id}_{rec.source_shortcode}"
        )
        if thumb:
            with self.db.session_scope() as session:
                row = session.get(MigrationRecord, migration_id)
                if row:
                    row.thumbnail_path = str(thumb)
        return thumb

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
                "external_job_id",
                "external_job_status",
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
                    r.external_job_id or "",
                    r.external_job_status or "",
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
            disk = self.storage.get_disk_usage()
            if not disk.is_low:
                self.queue.resolve_open_issues(
                    session, categories=(IssueCategory.LOW_DISK_SPACE.value,), actor="cleanup"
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

    # --- Persistent Async Task Tracking ---

    def create_worker_task(self, task_type: str, migration_id: Optional[int] = None) -> WorkerTask:
        task_id = uuid.uuid4().hex
        now = self._clock()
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
            task.updated_at = self._clock()

        try:
            result = fn()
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
                    task.completed_at = self._clock()
                    task.updated_at = self._clock()
        except Exception as exc:
            safe_err = self._sanitize(str(exc))
            with self.db.session_scope() as session:
                task = session.get(WorkerTask, task_id)
                if task:
                    task.status = WorkerJobStatus.FAILED.value
                    task.error = safe_err
                    task.completed_at = self._clock()
                    task.updated_at = self._clock()

    def get_worker_task(self, task_id: str) -> Optional[WorkerTask]:
        with self.db.session_scope() as session:
            return session.get(WorkerTask, task_id)

    # --- Telegram Authorized Admin Commands ---

    def handle_telegram_update(self, update: dict[str, Any]) -> dict[str, Any]:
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
                f"Remaining: {stats['remaining']} | Action Required: {stats['open_issues']}\n"
                f"Failed: {stats['failed']} | Needs Review: {stats['needs_review']}\n"
                f"Free Disk: {stats['free_disk_mb']:.1f} MB"
            )
        elif cmd == "/pause":
            self.pause(reason=f"Paused via Telegram by admin {user_id}", actor=f"telegram:{user_id}")
            reply = "Migration has been paused."
        elif cmd == "/resume":
            try:
                self.resume(actor=f"telegram:{user_id}", verify_auth=True)
                reply = "Migration has been resumed."
            except AuthenticationError as exc:
                reply = f"Cannot resume yet: {exc}"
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
                "/resume — Verify auth & resume migration\n"
                "/run_next — Run next migration\n"
                "/last_error — View latest error"
            )

        if chat_id:
            self.notifier.send_message(reply, chat_id=chat_id)
        return {"handled": True, "authorized": True, "command": cmd, "reply": reply}
