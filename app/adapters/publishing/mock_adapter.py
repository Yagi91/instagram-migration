"""Mock publishing adapter for development and automated integration tests."""

from __future__ import annotations

from typing import Literal, Optional

from app.adapters.publishing.base import (
    PublishingAdapter,
    PublishRequest,
    PublishResult,
    VerificationResult,
)
from app.core.exceptions import (
    AccountRestrictionError,
    AuthenticationError,
    CaptchaRequiredError,
    ExpiredAccessTokenError,
    NetworkFailureError,
    PublicationVerificationError,
    RateLimitError,
    SecurityChallengeError,
    UncertainPublicationError,
)

MockBehavior = Literal[
    "succeed",
    "transient_fail_once",
    "transient_fail_always",
    "auth_fail",
    "expired_token",
    "security_challenge",
    "captcha",
    "account_restriction",
    "rate_limit",
    "uncertain",
    "verification_fail",
]


class MockPublishingAdapter(PublishingAdapter):
    """Deterministic mock adapter that never contacts external Instagram endpoints."""

    provider_name = "mock"
    requires_manual_approval = False

    def __init__(self, behavior: MockBehavior = "succeed") -> None:
        self.behavior: MockBehavior = behavior
        self.publish_calls: list[PublishRequest] = []
        self.verify_calls: list[str] = []
        self._attempt_counter: dict[int, int] = {}

    def publish(self, request: PublishRequest) -> PublishResult:
        self.publish_calls.append(request)
        attempts = self._attempt_counter.get(request.migration_id, 0) + 1
        self._attempt_counter[request.migration_id] = attempts

        if self.behavior == "transient_fail_once" and attempts == 1:
            raise NetworkFailureError("Simulated transient network error (attempt 1)")
        if self.behavior == "transient_fail_always":
            raise NetworkFailureError("Simulated persistent transient network error")
        if self.behavior == "auth_fail":
            raise AuthenticationError("Simulated authentication failure")
        if self.behavior == "expired_token":
            raise ExpiredAccessTokenError("Simulated expired Instagram access token")
        if self.behavior == "security_challenge":
            raise SecurityChallengeError("Simulated Instagram security challenge")
        if self.behavior == "captcha":
            raise CaptchaRequiredError("Simulated CAPTCHA requirement")
        if self.behavior == "account_restriction":
            raise AccountRestrictionError("Simulated Instagram account restriction")
        if self.behavior == "rate_limit":
            raise RateLimitError("Simulated Instagram rate limit")
        if self.behavior == "uncertain":
            if request.on_container_created:
                request.on_container_created(f"mock_container_{request.migration_id}")
            raise UncertainPublicationError(
                "Simulated timeout after media_publish; outcome uncertain"
            )

        container_id = f"mock_container_{request.migration_id}"
        if request.on_container_created:
            request.on_container_created(container_id)

        post_id = f"mock_post_{request.source_shortcode}_{request.migration_id}"
        post_url = f"https://www.instagram.com/reel/{post_id}/"
        return PublishResult(
            awaiting_manual_approval=False,
            destination_post_id=post_id,
            destination_post_url=post_url,
            destination_container_id=container_id,
            raw_details={"mock": True, "attempts": attempts},
        )

    def verify(self, post_id: str) -> VerificationResult:
        self.verify_calls.append(post_id)
        if self.behavior == "verification_fail":
            raise PublicationVerificationError(f"Simulated verification failure for {post_id}")
        return VerificationResult(
            verified=True,
            destination_post_id=post_id,
            destination_post_url=f"https://www.instagram.com/reel/{post_id}/",
            detail="Verified by MockPublishingAdapter",
        )
