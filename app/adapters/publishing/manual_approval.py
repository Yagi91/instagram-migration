"""Manual publishing and administrator approval adapter."""

from __future__ import annotations

from app.adapters.publishing.base import (
    PublishingAdapter,
    PublishRequest,
    PublishResult,
    VerificationResult,
)
from app.core.config import Settings


class ManualApprovalPublishingAdapter(PublishingAdapter):
    """Prepares validated video + caption and awaits manual administrator publication/approval.

    Ideal for personal Instagram accounts not eligible for the official Content
    Publishing API or during initial staged rollout.
    """

    provider_name = "manual"
    requires_manual_approval = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def publish(self, request: PublishRequest) -> PublishResult:
        return PublishResult(
            awaiting_manual_approval=True,
            raw_details={
                "mode": "manual_approval",
                "media_path": str(request.media_path),
                "caption_length": len(request.caption),
            },
        )

    def verify(self, post_id: str) -> VerificationResult:
        return VerificationResult(
            verified=True,
            destination_post_id=post_id or None,
            detail="Confirmed manually by administrator",
        )
