"""Provider-independent publishing interface, capability catalog, and adapter factory."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from app.core.config import Settings


@dataclass(slots=True)
class PublishRequest:
    """Normalized publication payload passed to any PublishingAdapter."""

    migration_id: int
    source_shortcode: str
    media_path: Path
    caption: str
    media_size: int
    media_sha256: Optional[str] = None
    video_duration: Optional[float] = None
    destination_account_id: str = ""
    idempotency_key: Optional[str] = None
    on_container_created: Optional[Callable[[str], None]] = None
    on_external_submitted: Optional[Callable[[str, str], None]] = None


@dataclass(slots=True)
class PublishResult:
    """Outcome returned by PublishingAdapter.publish()."""

    awaiting_manual_approval: bool = False
    awaiting_callback: bool = False
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    destination_container_id: Optional[str] = None
    external_job_id: Optional[str] = None
    external_job_status: str = "PUBLISHED"
    raw_details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class VerificationResult:
    """Outcome returned by PublishingAdapter.verify()."""

    verified: bool
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    detail: str = ""


@dataclass(slots=True)
class PublicationStatusResult:
    """Status returned when polling an external asynchronous publishing job."""

    state: Literal["SUBMITTED", "PROCESSING", "PUBLISHED", "FAILED", "UNCERTAIN"]
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    detail: str = ""


@dataclass(slots=True)
class ConnectionCheckResult:
    """Authentication and health check outcome for a destination publishing provider."""

    connected: bool
    auth_status: Literal[
        "connected",
        "disconnected",
        "expired",
        "verification_required",
        "restricted",
        "error",
    ]
    provider: str
    account_identifier: Optional[str] = None
    username: Optional[str] = None
    credential_expires_at: Optional[datetime] = None
    restrictions: list[str] = field(default_factory=list)
    required_action: Optional[str] = None
    reconnect_url: Optional[str] = None
    message: str = ""


class PublishingAdapter(ABC):
    """Provider-independent contract for publishing videos to destination Instagram."""

    provider_name: str = "base"
    provider_category: Literal[
        "official",
        "third_party_authorized",
        "manual",
        "testing",
    ] = "manual"
    requires_manual_approval: bool = False

    @abstractmethod
    def publish(self, request: PublishRequest) -> PublishResult:
        """Upload and publish (or stage for manual approval / async callback) a single video."""

    @abstractmethod
    def verify(self, post_id: str) -> VerificationResult:
        """Independently confirm that a published post exists on the destination account."""

    def test_connection(self) -> ConnectionCheckResult:
        """Verify provider credentials, account binding, and auth health."""
        return ConnectionCheckResult(
            connected=True,
            auth_status="connected",
            provider=self.provider_name,
            message=f"{self.provider_name} provider ready.",
        )

    def poll_status(self, external_job_id: str) -> PublicationStatusResult:
        """Poll an asynchronous external publication job by its persistent external job ID."""
        return PublicationStatusResult(
            state="UNCERTAIN",
            detail=f"{self.provider_name} does not expose independent status polling for job {external_job_id}.",
        )

    def generate_reconnect_url(self, *, redirect_url: Optional[str] = None) -> Optional[str]:
        """Return a provider-supported OAuth connect/reconnect URL when available."""
        return None


def create_publishing_adapter(
    settings: Settings,
    *,
    provider_override: Optional[str] = None,
    credentials: Optional[dict[str, Any]] = None,
    proxy_url: Optional[str] = None,
) -> PublishingAdapter:
    """Instantiate the active publishing adapter with runtime credentials and optional proxy."""
    from app.adapters.publishing.manual_approval import ManualApprovalPublishingAdapter
    from app.adapters.publishing.mock_adapter import MockPublishingAdapter
    from app.adapters.publishing.official_api import OfficialInstagramAPIAdapter
    from app.adapters.publishing.upload_post import UploadPostPublishingAdapter
    from app.adapters.publishing.webhook_adapter import WebhookPublishingAdapter

    provider = (provider_override or settings.publishing_provider).strip()
    creds = credentials or {}

    if provider == "official_api":
        return OfficialInstagramAPIAdapter(settings, credentials=creds, proxy_url=proxy_url)
    if provider == "upload_post":
        return UploadPostPublishingAdapter(settings, credentials=creds, proxy_url=proxy_url)
    if provider == "webhook":
        return WebhookPublishingAdapter(settings, credentials=creds, proxy_url=proxy_url)
    if provider == "manual":
        return ManualApprovalPublishingAdapter(settings)
    if provider == "mock":
        return MockPublishingAdapter()
    raise ValueError(f"Unsupported publishing provider: {provider}")


def build_provider_catalog(
    settings: Settings,
    *,
    active_provider: str,
    stored_credentials: Optional[dict[str, Any]] = None,
    destination_account_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return an honest, live matrix of every publishing method and its readiness status."""
    creds = stored_credentials or {}

    official_token = bool(creds.get("access_token") or settings.instagram_access_token)
    official_acct = bool(
        creds.get("account_identifier")
        or destination_account_id
        or settings.destination_instagram_account_id
    )
    official_missing = []
    if not official_acct:
        official_missing.append("Destination IG Business Account ID")
    if not official_token:
        official_missing.append("Instagram Graph API Access Token")

    up_key = bool(creds.get("api_key") or settings.upload_post_api_key)
    up_profile = bool(
        creds.get("profile_username")
        or creds.get("account_identifier")
        or settings.upload_post_profile_username
    )
    up_missing = []
    if not up_key:
        up_missing.append("Upload-Post API Key")
    if not up_profile:
        up_missing.append("Upload-Post Profile Username")

    wh_url = bool(creds.get("webhook_url") or settings.publishing_webhook_url)
    wh_secret = bool(creds.get("webhook_secret") or settings.publishing_webhook_secret)
    wh_missing = []
    if not wh_url:
        wh_missing.append("HTTPS Webhook Endpoint URL")
    if not wh_secret:
        wh_missing.append("HMAC Webhook Signing Secret")

    return [
        {
            "id": "upload_post",
            "name": "Upload-Post (Third-Party Authorized API)",
            "category": "Third-Party Authorized Publishing",
            "automated": True,
            "requires_own_meta_app": False,
            "supports_personal_account": False,
            "external_service_required": True,
            "pricing_note": "Free tier: 10 uploads/month (no card); paid plans from ~$16/mo for faster migration",
            "supported": True,
            "configured": up_key and up_profile,
            "is_active": active_provider == "upload_post",
            "missing_config": up_missing,
            "supports_mobile_oauth": True,
            "summary": (
                "Automated Instagram Reels publishing without registering your own Meta Developer App. "
                "Uses Upload-Post's Meta-approved OAuth flow (connect/reconnect from iPhone), "
                "direct VPS video upload, and independent status verification. Requires an Instagram Business or Creator account."
            ),
        },
        {
            "id": "official_api",
            "name": "Official Instagram Content Publishing API",
            "category": "Official Supported Publishing",
            "automated": True,
            "requires_own_meta_app": True,
            "supports_personal_account": False,
            "external_service_required": False,
            "pricing_note": "Free (Meta Graph API has no API fee)",
            "supported": True,
            "configured": official_token and official_acct,
            "is_active": active_provider == "official_api",
            "missing_config": official_missing,
            "supports_mobile_oauth": False,
            "summary": (
                "Direct VPS streaming resumable upload to Meta (rupload.facebook.com) with independent permalink "
                "verification. Requires your own free Meta Developer App and a Business/Creator Instagram account."
            ),
        },
        {
            "id": "webhook",
            "name": "Verified HTTPS Webhook Bridge",
            "category": "Third-Party Authorized Publishing",
            "automated": True,
            "requires_own_meta_app": False,
            "supports_personal_account": False,
            "external_service_required": True,
            "pricing_note": "Depends on external bridge (Make, Zapier, Buffer/Metricool bridge, or custom service)",
            "supported": True,
            "configured": wh_url and wh_secret,
            "is_active": active_provider == "webhook",
            "missing_config": wh_missing,
            "supports_mobile_oauth": False,
            "summary": (
                "Streams video + SHA-256 digest with HMAC-SHA256 signature and idempotency key to your HTTPS bridge. "
                "Requires either a status-polling URL or signed callback to confirm publication."
            ),
        },
        {
            "id": "manual",
            "name": "Manual Publishing & Approval (Fallback)",
            "category": "Manual Publishing (Semi-Automated)",
            "automated": False,
            "requires_own_meta_app": False,
            "supports_personal_account": True,
            "external_service_required": False,
            "pricing_note": "Free forever (zero external dependencies)",
            "supported": True,
            "configured": True,
            "is_active": active_provider == "manual",
            "missing_config": [],
            "supports_mobile_oauth": False,
            "summary": (
                "Works with Personal, Creator, and Business accounts without Meta Developer registration. "
                "Prepares one video per schedule slot, alerts Telegram with a direct mobile link, "
                "and marks published once you post natively and tap Approve."
            ),
        },
        {
            "id": "mock",
            "name": "Mock Publisher (Development / Dry Verification)",
            "category": "Testing Only",
            "automated": True,
            "requires_own_meta_app": False,
            "supports_personal_account": True,
            "external_service_required": False,
            "pricing_note": "Free (local simulation only — never publishes to Instagram)",
            "supported": True,
            "configured": True,
            "is_active": active_provider == "mock",
            "missing_config": [],
            "supports_mobile_oauth": False,
            "summary": "Simulates publishing and verification locally for integration testing without touching Instagram.",
        },
        {
            "id": "unofficial_private_api",
            "name": "Unofficial Private API (instagrapi / aiograpi)",
            "category": "Unofficial Private API Publishing",
            "automated": False,
            "requires_own_meta_app": False,
            "supports_personal_account": True,
            "external_service_required": False,
            "pricing_note": "Not supported — high account suspension risk on VPS IPs",
            "supported": False,
            "configured": False,
            "is_active": False,
            "missing_config": [
                "Intentionally unsupported: violates Instagram ToS and triggers VPS IP checkpoints/bans"
            ],
            "supports_mobile_oauth": False,
            "summary": (
                "Audited (instagrapi 3.2.26) and intentionally NOT enabled. Violates Meta Terms of Use, "
                "triggers frequent checkpoints/CAPTCHAs on Netcup VPS datacenter IPs, and risks banning "
                "the new destination account. Use Upload-Post, Official API, or Manual Approval instead."
            ),
        },
    ]
