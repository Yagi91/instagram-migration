"""Hardened HTTPS Webhook Bridge publishing adapter with independent verification, signed callbacks, and DNS-rebinding defense."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional

import httpx

from app.adapters.publishing.base import (
    ConnectionCheckResult,
    PublicationStatusResult,
    PublishingAdapter,
    PublishRequest,
    PublishResult,
    VerificationResult,
)
from app.core.config import Settings
from app.core.exceptions import (
    AccountRestrictionError,
    AuthenticationError,
    MediaValidationError,
    PublicationVerificationError,
    RateLimitError,
    TransientInfrastructureError,
    UncertainPublicationError,
    UntrustedEndpointError,
)
from app.core.logging import sanitize_text
from app.core.network import (
    build_outbound_client,
    build_pinned_request_target,
    sanitize_url_for_logs,
    validate_and_resolve_https_url,
)

logger = logging.getLogger(__name__)


def validate_webhook_url(
    url: str,
    *,
    allow_private: bool = False,
    resolve_dns: bool = True,
) -> str:
    """Validate webhook URL against HTTPS, userinfo spoofing, SSRF, and DNS rebinding."""
    endpoint = validate_and_resolve_https_url(
        url,
        allow_private=allow_private,
        resolve_dns=resolve_dns,
    )
    return endpoint.original_url


def compute_webhook_signature(secret: str, timestamp: str, payload_bytes: bytes) -> str:
    """Compute HMAC-SHA256 signature over `<timestamp>.<payload>`."""
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(timestamp.encode("utf-8"))
    mac.update(b".")
    mac.update(payload_bytes)
    return f"sha256={mac.hexdigest()}"


def verify_webhook_callback_signature(
    *,
    secret: str,
    timestamp: str,
    signature_header: str,
    raw_body: bytes,
    now_ts: Optional[int] = None,
    max_age_seconds: int = 300,
) -> bool:
    """Verify HMAC-SHA256 signature and timestamp freshness on an incoming webhook callback."""
    if not secret or not timestamp or not signature_header:
        return False
    if not timestamp.isdigit():
        return False
    ts_int = int(timestamp)
    current = int(now_ts if now_ts is not None else time.time())
    if abs(current - ts_int) > max_age_seconds:
        return False
    expected = compute_webhook_signature(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature_header.strip())


class WebhookPublishingAdapter(PublishingAdapter):
    """Dispatches validated video + SHA-256 digest to a signed external HTTPS publishing bridge.

    Reliability & Security Guarantees:
    - DNS-rebinding & SSRF defense: validates HTTPS + resolves DNS to public IPs and pins
      the outbound socket connection to the validated IP (preserving TLS SNI & Host header).
    - Includes `media_sha256` content digest and stable `idempotency_key` inside HMAC-signed metadata.
    - NEVER treats an immediate `post_id` in the submission response as independently verified:
      * If `PUBLISHING_WEBHOOK_STATUS_URL` is configured, polls it until `PUBLISHED` or `FAILED`
        (handling distinct `SUBMITTED`, `PROCESSING`, `PUBLISHED`, `FAILED` states and timeouts).
      * Otherwise returns `awaiting_callback=True` (record stays in `VERIFYING`) until a signed,
        timestamp-validated, replay-protected callback arrives at `POST /api/webhooks/publishing/callback`.
    - Treats HTTP 500 after submitting a publication request as `UncertainPublicationError` (`NEEDS_REVIEW`)
      unless `PUBLISHING_WEBHOOK_IDEMPOTENT=true` AND status polling explicitly proves non-publication.
    """

    provider_name = "webhook"
    provider_category = "third_party_authorized"
    requires_manual_approval = False

    def __init__(
        self,
        settings: Settings,
        *,
        credentials: Optional[dict[str, Any]] = None,
        proxy_url: Optional[str] = None,
        client: Optional[httpx.Client] = None,
        sleep_fn=time.sleep,
    ) -> None:
        self.settings = settings
        self._creds = credentials or {}
        self._proxy_url = proxy_url
        self._external_client = client
        self._sleep = sleep_fn

    def _webhook_url(self) -> str:
        return str(self._creds.get("webhook_url") or self.settings.publishing_webhook_url or "").strip()

    def _status_url_template(self) -> str:
        return str(
            self._creds.get("webhook_status_url") or self.settings.publishing_webhook_status_url or ""
        ).strip()

    def _webhook_secret(self) -> str:
        return str(
            self._creds.get("webhook_secret") or self.settings.publishing_webhook_secret or ""
        ).strip()

    def _is_idempotent(self) -> bool:
        if "webhook_idempotent" in self._creds:
            return bool(self._creds["webhook_idempotent"])
        return bool(self.settings.publishing_webhook_idempotent)

    def _sanitize(self, text: str) -> str:
        extra = [self._webhook_secret(), self._proxy_url or ""]
        secrets = list(self.settings.sensitive_values()) + [s for s in extra if s and len(s) >= 6]
        return sanitize_url_for_logs(sanitize_text(text, secrets))

    def _prepare_target(self, raw_url: str) -> tuple[str, dict[str, str], dict[str, object]]:
        allow_private = self.settings.app_env != "production"
        resolve_dns = self._external_client is None and not self._proxy_url
        endpoint = validate_and_resolve_https_url(
            raw_url,
            allow_private=allow_private,
            resolve_dns=resolve_dns,
        )
        if resolve_dns and endpoint.pinned_ip:
            return build_pinned_request_target(endpoint)
        return endpoint.original_url, {}, {}

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        return build_outbound_client(
            proxy_url=self._proxy_url,
            timeout_seconds=self.settings.outbound_proxy_timeout_seconds,
        )

    def test_connection(self) -> ConnectionCheckResult:
        raw_url = self._webhook_url()
        if not raw_url:
            return ConnectionCheckResult(
                connected=False,
                auth_status="disconnected",
                provider=self.provider_name,
                required_action="Configure HTTPS Webhook URL and HMAC Secret in Accounts.",
                message="Webhook URL is not configured.",
            )
        try:
            target_url, pin_headers, extensions = self._prepare_target(raw_url)
        except UntrustedEndpointError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="error",
                provider=self.provider_name,
                required_action="Use a valid public HTTPS webhook URL.",
                message=str(exc),
            )

        client = self._get_client()
        close_after = self._external_client is None
        try:
            resp = client.head(target_url, headers=pin_headers, extensions=extensions)
            # Many webhook endpoints return 405 Method Not Allowed to HEAD (still reachable)
            if resp.status_code in (200, 204, 405):
                return ConnectionCheckResult(
                    connected=True,
                    auth_status="connected",
                    provider=self.provider_name,
                    account_identifier=sanitize_url_for_logs(raw_url),
                    message=f"Webhook bridge reachable (HTTP {resp.status_code}).",
                )
            if resp.status_code in (401, 403):
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="expired",
                    provider=self.provider_name,
                    required_action="Verify webhook credentials/secret.",
                    message=f"Webhook bridge rejected authentication (HTTP {resp.status_code}).",
                )
            return ConnectionCheckResult(
                connected=False,
                auth_status="error",
                provider=self.provider_name,
                message=f"Webhook bridge health check returned HTTP {resp.status_code}.",
            )
        except httpx.HTTPError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="error",
                provider=self.provider_name,
                message=f"Could not reach webhook bridge: {self._sanitize(str(exc))}",
            )
        finally:
            if close_after:
                client.close()

    def publish(self, request: PublishRequest) -> PublishResult:
        raw_url = self._webhook_url()
        if not raw_url:
            raise AuthenticationError("PUBLISHING_WEBHOOK_URL is not configured.")

        target_url, pin_headers, extensions = self._prepare_target(raw_url)
        idempotency_key = request.idempotency_key or (
            f"ig-mig-{request.migration_id}-{(request.media_sha256 or request.source_shortcode)[:16]}"
        )
        timestamp = str(int(time.time()))

        metadata = {
            "migration_id": request.migration_id,
            "source_shortcode": request.source_shortcode,
            "idempotency_key": idempotency_key,
            "media_sha256": request.media_sha256 or "",
            "caption": request.caption,
            "media_size": request.media_size,
            "video_duration": request.video_duration,
            "destination_account": self.settings.destination_instagram_username,
        }
        metadata_json = json.dumps(metadata, separators=(",", ":"), sort_keys=True)
        headers: dict[str, str] = {
            **pin_headers,
            "X-Migration-Idempotency-Key": idempotency_key,
            "X-Migration-Timestamp": timestamp,
            "X-Migration-Media-SHA256": request.media_sha256 or "",
        }
        secret = self._webhook_secret()
        if secret:
            headers["X-Migration-Signature"] = compute_webhook_signature(
                secret, timestamp, metadata_json.encode("utf-8")
            )

        client = self._get_client()
        close_after = self._external_client is None
        try:
            with request.media_path.open("rb") as fh:
                files = {"video": (request.media_path.name, fh, "video/mp4")}
                data = {"metadata": metadata_json, "caption": request.caption}
                try:
                    resp = client.post(
                        target_url,
                        data=data,
                        files=files,
                        headers=headers,
                        extensions=extensions,
                    )
                except httpx.HTTPError as exc:
                    if request.on_external_submitted:
                        request.on_external_submitted(idempotency_key, "UNCERTAIN")
                    raise UncertainPublicationError(
                        f"Network error contacting webhook bridge after submission (key={idempotency_key}); "
                        f"reconcile before re-submitting: {self._sanitize(str(exc))}"
                    ) from exc

            if resp.status_code in (401, 403):
                raise AuthenticationError(
                    f"Webhook publishing bridge rejected credentials (HTTP {resp.status_code})."
                )
            if resp.status_code == 429:
                raise RateLimitError("Webhook publishing bridge rate limit reached (HTTP 429).")

            if resp.status_code >= 500:
                # CRITICAL RELIABILITY RULE:
                # HTTP 500 after submitting a publication request MUST be treated as potentially
                # uncertain UNLESS the provider explicitly guarantees idempotent execution!
                if self._is_idempotent():
                    raise TransientInfrastructureError(
                        f"Idempotent webhook bridge returned temporary HTTP {resp.status_code}; eligible for bounded retry."
                    )
                if request.on_external_submitted:
                    request.on_external_submitted(idempotency_key, "UNCERTAIN")
                raise UncertainPublicationError(
                    f"Webhook bridge returned HTTP {resp.status_code} after receiving the upload. "
                    "Because idempotency is not guaranteed, publication outcome is uncertain and requires manual reconciliation."
                )

            if resp.status_code >= 400:
                raise AccountRestrictionError(
                    f"Webhook publishing bridge rejected publication (HTTP {resp.status_code}): "
                    f"{self._sanitize(resp.text[:250])}"
                )

            payload: dict[str, Any] = {}
            try:
                payload = resp.json()
            except Exception:
                payload = {}

            if str(payload.get("status") or "").lower() == "awaiting_approval":
                return PublishResult(
                    awaiting_manual_approval=True,
                    external_job_status="SUBMITTED",
                    raw_details=payload,
                )

            external_job_id = str(
                payload.get("job_id")
                or payload.get("request_id")
                or payload.get("external_job_id")
                or idempotency_key
            )
            if request.on_external_submitted:
                request.on_external_submitted(external_job_id, "SUBMITTED")

            # NEVER treat a returned post_id alone as independently verified!
            status_template = self._status_url_template()
            if status_template:
                polled = self._poll_until_terminal(
                    client=client,
                    external_job_id=external_job_id,
                    status_template=status_template,
                )
                if polled.state == "PUBLISHED":
                    return PublishResult(
                        awaiting_manual_approval=False,
                        awaiting_callback=False,
                        destination_post_id=polled.destination_post_id or payload.get("post_id"),
                        destination_post_url=polled.destination_post_url or payload.get("post_url"),
                        external_job_id=external_job_id,
                        external_job_status="PUBLISHED",
                        raw_details={"submission": payload, "verification": polled.detail},
                    )
                if polled.state == "FAILED":
                    raise MediaValidationError(f"Webhook external publication failed: {polled.detail}")
                raise UncertainPublicationError(
                    f"Webhook job {external_job_id} timed out or remained uncertain: {polled.detail}"
                )

            # No polling URL configured -> wait for authenticated signed callback on
            # POST /api/webhooks/publishing/callback (or manual administrator reconciliation)
            return PublishResult(
                awaiting_manual_approval=False,
                awaiting_callback=True,
                destination_post_id=str(payload.get("post_id")) if payload.get("post_id") else None,
                destination_post_url=str(payload.get("post_url")) if payload.get("post_url") else None,
                external_job_id=external_job_id,
                external_job_status="SUBMITTED",
                raw_details=payload,
            )
        finally:
            if close_after:
                client.close()

    def _poll_until_terminal(
        self,
        *,
        client: httpx.Client,
        external_job_id: str,
        status_template: str,
    ) -> PublicationStatusResult:
        deadline = time.monotonic() + self.settings.publishing_webhook_poll_timeout_seconds
        while True:
            res = self._poll_once(
                client=client,
                external_job_id=external_job_id,
                status_template=status_template,
            )
            if res.state in ("PUBLISHED", "FAILED"):
                return res
            if time.monotonic() >= deadline:
                return PublicationStatusResult(
                    state="UNCERTAIN",
                    detail=f"Publication status polling timed out for job {external_job_id} (last state={res.state}).",
                )
            self._sleep(self.settings.publishing_webhook_poll_interval_seconds)

    def poll_status(self, external_job_id: str) -> PublicationStatusResult:
        template = self._status_url_template()
        if not template:
            return PublicationStatusResult(
                state="SUBMITTED",
                detail="Awaiting signed webhook callback (no status polling URL configured).",
            )
        client = self._get_client()
        close_after = self._external_client is None
        try:
            return self._poll_once(
                client=client,
                external_job_id=external_job_id,
                status_template=template,
            )
        finally:
            if close_after:
                client.close()

    def _poll_once(
        self,
        *,
        client: httpx.Client,
        external_job_id: str,
        status_template: str,
    ) -> PublicationStatusResult:
        raw_status_url = (
            status_template.format(job_id=external_job_id)
            if "{job_id}" in status_template
            else f"{status_template.rstrip('/')}/{external_job_id}"
        )
        target_url, pin_headers, extensions = self._prepare_target(raw_status_url)
        headers = dict(pin_headers)
        secret = self._webhook_secret()
        if secret:
            ts = str(int(time.time()))
            headers["X-Migration-Timestamp"] = ts
            headers["X-Migration-Signature"] = compute_webhook_signature(
                secret, ts, external_job_id.encode("utf-8")
            )
        try:
            resp = client.get(target_url, headers=headers, extensions=extensions)
        except httpx.HTTPError as exc:
            raise UncertainPublicationError(
                f"Network error polling webhook status for {external_job_id}: {self._sanitize(str(exc))}"
            ) from exc

        if resp.status_code in (401, 403):
            raise AuthenticationError(
                f"Webhook status endpoint rejected credentials (HTTP {resp.status_code})."
            )
        if resp.status_code >= 500:
            return PublicationStatusResult(
                state="UNCERTAIN",
                detail=f"Webhook status endpoint returned HTTP {resp.status_code}.",
            )
        if resp.status_code >= 400:
            return PublicationStatusResult(
                state="UNCERTAIN",
                detail=f"Webhook status endpoint returned HTTP {resp.status_code}.",
            )

        data = resp.json()
        st = str(data.get("status") or "").lower()
        if st in ("published", "completed", "verified"):
            post_id = data.get("post_id") or data.get("destination_post_id")
            post_url = data.get("post_url") or data.get("destination_post_url") or data.get("permalink")
            if not post_id and not post_url:
                return PublicationStatusResult(
                    state="UNCERTAIN",
                    detail="Webhook status reported published without a post_id or post_url.",
                )
            return PublicationStatusResult(
                state="PUBLISHED",
                destination_post_id=str(post_id) if post_id else external_job_id,
                destination_post_url=str(post_url) if post_url else None,
                detail="Independently confirmed published via webhook status endpoint.",
            )
        if st in ("failed", "error", "rejected"):
            return PublicationStatusResult(
                state="FAILED",
                detail=self._sanitize(str(data.get("error") or data.get("message") or "failed")),
            )
        if st in ("processing", "in_progress", "uploading"):
            return PublicationStatusResult(state="PROCESSING", detail="External bridge processing video.")
        if st in ("submitted", "queued", "pending"):
            return PublicationStatusResult(state="SUBMITTED", detail="Submitted to external bridge.")
        return PublicationStatusResult(state="UNCERTAIN", detail=f"Unknown external status: {st!r}")

    def verify(self, post_id: str) -> VerificationResult:
        """Independently confirm via status endpoint if configured; never blindly trust raw post_id."""
        if not self._status_url_template():
            raise PublicationVerificationError(
                "Webhook bridge requires either PUBLISHING_WEBHOOK_STATUS_URL or an authenticated "
                "signed callback to independently confirm publication."
            )
        status = self.poll_status(post_id)
        if status.state != "PUBLISHED":
            raise PublicationVerificationError(
                f"Webhook status endpoint did not confirm published (state={status.state}): {status.detail}"
            )
        return VerificationResult(
            verified=True,
            destination_post_id=status.destination_post_id or post_id,
            destination_post_url=status.destination_post_url,
            detail=status.detail,
        )
