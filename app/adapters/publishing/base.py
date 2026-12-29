"""Provider-independent publishing interface and adapter factory."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from app.core.config import Settings


@dataclass(slots=True)
class PublishRequest:
    """Normalized publication payload passed to any PublishingAdapter."""

    migration_id: int
    source_shortcode: str
    media_path: Path
    caption: str
    media_size: int
    video_duration: Optional[float] = None
    destination_account_id: str = ""
    on_container_created: Optional[Callable[[str], None]] = None


@dataclass(slots=True)
class PublishResult:
    """Outcome returned by PublishingAdapter.publish()."""

    awaiting_manual_approval: bool = False
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    destination_container_id: Optional[str] = None
    raw_details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class VerificationResult:
    """Outcome returned by PublishingAdapter.verify()."""

    verified: bool
    destination_post_id: Optional[str] = None
    destination_post_url: Optional[str] = None
    detail: str = ""


class PublishingAdapter(ABC):
    """Provider-independent contract for publishing videos to destination Instagram."""

    provider_name: str = "base"
    requires_manual_approval: bool = False

    @abstractmethod
    def publish(self, request: PublishRequest) -> PublishResult:
        """Upload and publish (or stage for manual approval) a single video."""

    @abstractmethod
    def verify(self, post_id: str) -> VerificationResult:
        """Confirm that a published post exists on the destination account."""


def create_publishing_adapter(settings: Settings) -> PublishingAdapter:
    """Instantiate the configured publishing adapter without coupling core services."""
    from app.adapters.publishing.manual_approval import ManualApprovalPublishingAdapter
    from app.adapters.publishing.mock_adapter import MockPublishingAdapter
    from app.adapters.publishing.official_api import OfficialInstagramAPIAdapter
    from app.adapters.publishing.webhook_adapter import WebhookPublishingAdapter

    provider = settings.publishing_provider
    if provider == "official_api":
        return OfficialInstagramAPIAdapter(settings)
    if provider == "manual":
        return ManualApprovalPublishingAdapter(settings)
    if provider == "webhook":
        return WebhookPublishingAdapter(settings)
    if provider == "mock":
        return MockPublishingAdapter()
    raise ValueError(f"Unsupported publishing provider: {provider}")
