"""Structured exception hierarchy distinguishing transient vs restriction errors."""

from __future__ import annotations


class MigrationError(Exception):
    """Base exception for the migration worker."""

    code: str = "MIGRATION_ERROR"
    retryable: bool = False
    requires_pause: bool = False
    marks_needs_review: bool = False

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


# --- Account, Authentication, Security & Rate-Limit Errors (MUST PAUSE, NEVER RETRY) ---


class AccountInterventionRequiredError(MigrationError):
    """Base error requiring immediate pause and manual administrator intervention."""

    code = "ACCOUNT_INTERVENTION_REQUIRED"
    retryable = False
    requires_pause = True


class AuthenticationError(AccountInterventionRequiredError):
    code = "AUTHENTICATION_FAILED"


class ExpiredAccessTokenError(AccountInterventionRequiredError):
    code = "EXPIRED_ACCESS_TOKEN"


class SecurityChallengeError(AccountInterventionRequiredError):
    code = "SECURITY_CHALLENGE"


class CaptchaRequiredError(AccountInterventionRequiredError):
    code = "CAPTCHA_REQUIRED"


class AccountRestrictionError(AccountInterventionRequiredError):
    code = "ACCOUNT_RESTRICTION"


class RateLimitError(AccountInterventionRequiredError):
    code = "RATE_LIMITED"


class UntrustedEndpointError(AccountInterventionRequiredError):
    """Raised when an upload or API destination URL fails trusted host/HTTPS validation."""

    code = "UNTRUSTED_ENDPOINT"


# --- Transient Infrastructure Errors (BOUNDED RETRIES WITH EXPONENTIAL BACKOFF) ---


class TransientInfrastructureError(MigrationError):
    """Transient network, timeout, or upstream 5xx errors eligible for bounded retry."""

    code = "TRANSIENT_INFRASTRUCTURE_ERROR"
    retryable = True
    requires_pause = False


class NetworkFailureError(TransientInfrastructureError):
    code = "NETWORK_FAILURE"


class UnexpectedProviderResponseError(TransientInfrastructureError):
    code = "UNEXPECTED_PROVIDER_RESPONSE"


# --- Uncertain Publication / Verification Errors (MARK NEEDS_REVIEW, DO NOT RE-UPLOAD) ---


class UncertainPublicationError(MigrationError):
    """Publication outcome is uncertain; must be manually reconciled before re-uploading."""

    code = "UNCERTAIN_PUBLICATION"
    retryable = False
    requires_pause = False
    marks_needs_review = True


class PublicationVerificationError(UncertainPublicationError):
    code = "PUBLICATION_VERIFICATION_FAILED"


# --- Media, Storage, Database & Concurrency Errors ---


class MediaValidationError(MigrationError):
    code = "INVALID_MEDIA"
    retryable = False


class InsufficientDiskSpaceError(MigrationError):
    code = "INSUFFICIENT_DISK_SPACE"
    retryable = False
    requires_pause = True


class DatabaseOperationError(MigrationError):
    code = "DATABASE_ERROR"
    retryable = False


class ConcurrentExecutionError(MigrationError):
    code = "CONCURRENT_EXECUTION"
    retryable = False


class MigrationPausedError(MigrationError):
    code = "MIGRATION_PAUSED"
    retryable = False
