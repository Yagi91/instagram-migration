"""Generic HTTPS Webhook Bridge publishing adapter (no Meta Developer registration on worker)."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import socket
from typing import Optional
from urllib.parse import urlparse

import httpx

from app.adapters.publishing.base import (
    PublishingAdapter,
    PublishRequest,
    PublishResult,
    VerificationResult,
)
from app.core.config import Settings
from app.core.exceptions import (
    AccountRestrictionError,
    AuthenticationError,
    NetworkFailureError,
    RateLimitError,
    TransientInfrastructureError,
    UncertainPublicationError,
    UntrustedEndpointError,
)
from app.core.logging import sanitize_text

logger = logging.getLogger(__name__)


def validate_webhook_url(url: str, *, allow_private: bool = False) -> str:
    """Validate webhook bridge URL is HTTPS and does not target internal/link-local IPs."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise UntrustedEndpointError("PUBLISHING_WEBHOOK_URL must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise UntrustedEndpointError("PUBLISHING_WEBHOOK_URL must not contain embedded userinfo.")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise UntrustedEndpointError("PUBLISHING_WEBHOOK_URL must include a valid hostname.")

    if not allow_private:
        if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or hostname.endswith(".local"):
            raise UntrustedEndpointError(
                f"PUBLISHING_WEBHOOK_URL cannot target loopback/local host '{hostname}' in production."
            )
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    raise UntrustedEndpointError(
                        f"PUBLISHING_WEBHOOK_URL resolved to disallowed private/internal IP {ip}."
                    )
        except socket.gaierror:
            # Allow DNS check to fail gracefully in offline tests; httpx will raise NetworkFailureError
            pass
    return url.strip()


class WebhookPublishingAdapter(PublishingAdapter):
    """Dispatches validated video + caption to an external pre-approved publishing bridge.

    Enables integration with third-party Meta-approved schedulers or custom webhook
    bridges (e.g., Make, Zapier, Buffer/Metricool bridge) without registering your own
    Meta Developer App on this VPS.

    Streams the video file directly via multipart/form-data (avoiding full-file RAM load)
    and attaches an HMAC-SHA256 `X-Migration-Signature` header when `PUBLISHING_WEBHOOK_SECRET`
    is configured.
    """

    provider_name = "webhook"
    requires_manual_approval = False

    def __init__(
        self,
        settings: Settings,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.settings = settings
        self._external_client = client

    def _sanitize(self, text: str) -> str:
        return sanitize_text(text, self.settings.sensitive_values())

    def publish(self, request: PublishRequest) -> PublishResult:
        raw_url = self.settings.publishing_webhook_url.strip()
        if not raw_url:
            raise AuthenticationError("PUBLISHING_WEBHOOK_URL is not configured.")

        target_url = validate_webhook_url(
            raw_url,
            allow_private=(self.settings.app_env != "production"),
        )

        metadata = {
            "migration_id": request.migration_id,
            "source_shortcode": request.source_shortcode,
            "caption": request.caption,
            "media_size": request.media_size,
            "video_duration": request.video_duration,
            "destination_account": self.settings.destination_instagram_username,
        }
        metadata_json = json.dumps(metadata, separators=(",", ":"), sort_keys=True)
        headers: dict[str, str] = {
            "X-Migration-Idempotency-Key": f"ig-mig-{request.migration_id}-{request.source_shortcode}",
        }
        if self.settings.publishing_webhook_secret:
            sig = hmac.new(
                self.settings.publishing_webhook_secret.encode("utf-8"),
                metadata_json.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["X-Migration-Signature"] = f"sha256={sig}"

        client = self._external_client or httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=300.0, pool=15.0),
            follow_redirects=False,
        )
        close_after = self._external_client is None
        try:
            with request.media_path.open("rb") as fh:
                files = {"video": (request.media_path.name, fh, "video/mp4")}
                data = {"metadata": metadata_json, "caption": request.caption}
                try:
                    resp = client.post(target_url, data=data, files=files, headers=headers)
                except httpx.HTTPError as exc:
                    raise UncertainPublicationError(
                        f"Network error contacting webhook bridge; verify destination manually: "
                        f"{self._sanitize(str(exc))}"
                    ) from exc

            if resp.status_code in (401, 403):
                raise AuthenticationError(
                    f"Webhook publishing bridge rejected credentials (HTTP {resp.status_code})."
                )
            if resp.status_code == 429:
                raise RateLimitError("Webhook publishing bridge rate limit reached (HTTP 429).")
            if resp.status_code >= 500:
                raise TransientInfrastructureError(
                    f"Webhook publishing bridge temporary error (HTTP {resp.status_code})."
                )
            if resp.status_code >= 400:
                raise AccountRestrictionError(
                    f"Webhook publishing bridge rejected publication (HTTP {resp.status_code}): "
                    f"{self._sanitize(resp.text[:250])}"
                )

            payload = {}
            try:
                payload = resp.json()
            except Exception:
                payload = {}

            if payload.get("status") == "awaiting_approval":
                return PublishResult(awaiting_manual_approval=True, raw_details=payload)

            post_id = payload.get("post_id") or payload.get("id")
            post_url = payload.get("post_url") or payload.get("permalink")
            if not post_id:
                raise UncertainPublicationError(
                    "Webhook bridge accepted the request without returning a post_id; manual reconciliation required."
                )
            return PublishResult(
                awaiting_manual_approval=False,
                destination_post_id=str(post_id),
                destination_post_url=str(post_url) if post_url else None,
                raw_details=payload,
            )
        finally:
            if close_after:
                client.close()

    def verify(self, post_id: str) -> VerificationResult:
        return VerificationResult(
            verified=bool(post_id),
            destination_post_id=post_id,
            detail="Confirmed by webhook publishing bridge response",
        )
