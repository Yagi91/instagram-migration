"""Official Instagram Content Publishing API adapter (Meta Graph API)."""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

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
    CaptchaRequiredError,
    ExpiredAccessTokenError,
    MediaValidationError,
    NetworkFailureError,
    PublicationVerificationError,
    RateLimitError,
    SecurityChallengeError,
    TransientInfrastructureError,
    UncertainPublicationError,
    UnexpectedProviderResponseError,
)
from app.core.logging import sanitize_text

logger = logging.getLogger(__name__)


class OfficialInstagramAPIAdapter(PublishingAdapter):
    """Publishes Reels via Meta's official Instagram Content Publishing API.

    Supports:
    - Resumable upload (`upload_type=resumable`) directly from local VPS files
      to `rupload.facebook.com`, requiring no external S3/GCS bucket.
    - Optional `video_url` fetch mode when `INSTAGRAM_UPLOAD_MODE=video_url`
      and `PUBLIC_MEDIA_BASE_URL` is configured.
    """

    provider_name = "official_api"
    requires_manual_approval = False

    def __init__(
        self,
        settings: Settings,
        client: Optional[httpx.Client] = None,
        sleep_fn=time.sleep,
    ) -> None:
        self.settings = settings
        self._external_client = client
        self._sleep = sleep_fn

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        return httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=300.0, pool=15.0)
        )

    def _require_credentials(self, destination_account_id: str) -> tuple[str, str]:
        account_id = destination_account_id or self.settings.destination_instagram_account_id
        token = self.settings.instagram_access_token
        if not account_id:
            raise AuthenticationError(
                "DESTINATION_INSTAGRAM_ACCOUNT_ID is not configured for official API publishing."
            )
        if not token:
            raise AuthenticationError(
                "INSTAGRAM_ACCESS_TOKEN is not configured for official API publishing."
            )
        return account_id, token

    def _graph_url(self, path: str) -> str:
        base = self.settings.instagram_graph_api_base_url.rstrip("/")
        version = self.settings.instagram_graph_api_version.strip("/")
        clean_path = path.lstrip("/")
        return f"{base}/{version}/{clean_path}"

    def _sanitize(self, message: str) -> str:
        return sanitize_text(message, self.settings.sensitive_values())

    def _handle_api_error(
        self,
        response: httpx.Response,
        *,
        during_publish: bool = False,
    ) -> None:
        """Inspect Graph API error payload and raise a typed MigrationError."""
        status = response.status_code
        payload: dict[str, Any] = {}
        try:
            payload = response.json()
        except Exception:
            payload = {}

        err = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(err, dict):
            err = {}

        code = err.get("code")
        subcode = err.get("error_subcode")
        err_type = str(err.get("type") or "")
        raw_msg = str(err.get("message") or response.text[:300] or f"HTTP {status}")
        safe_msg = self._sanitize(raw_msg)
        low = safe_msg.lower()

        # Authentication / Expired token
        if code == 190 or subcode in (463, 467) or "session has expired" in low or "token" in low and status == 401:
            raise ExpiredAccessTokenError(
                f"Instagram access token expired or invalid (code={code}): {safe_msg}"
            )
        if status == 401 or code in (102, 2500):
            raise AuthenticationError(f"Instagram authentication failed (code={code}): {safe_msg}")

        # CAPTCHA / Security challenge / Account restrictions (MUST pause, NEVER retry)
        if "captcha" in low:
            raise CaptchaRequiredError(f"Instagram requested CAPTCHA verification: {safe_msg}")
        if "checkpoint" in low or "challenge" in low or subcode in (2207051,):
            raise SecurityChallengeError(
                f"Instagram requires security verification or challenge resolution: {safe_msg}"
            )
        if code in (10, 200, 368) or "action is blocked" in low or "restricted" in low or status == 403:
            raise AccountRestrictionError(
                f"Instagram account or permission restriction (code={code}): {safe_msg}"
            )

        # Rate limiting
        if status == 429 or code in (4, 17, 32, 613) or "rate limit" in low or "publishing limit" in low:
            raise RateLimitError(f"Instagram API rate limit reached (code={code}): {safe_msg}")

        # Media validation errors from Meta
        if code in (352, 2207026, 2207027) or "unsupported video" in low or "invalid media" in low:
            raise MediaValidationError(f"Instagram rejected media format (code={code}): {safe_msg}")

        # Server-side 5xx errors
        if status >= 500:
            if during_publish:
                raise UncertainPublicationError(
                    f"Instagram returned HTTP {status} during publish; publication outcome is uncertain: {safe_msg}"
                )
            raise TransientInfrastructureError(
                f"Instagram Graph API temporary server error (HTTP {status}): {safe_msg}"
            )

        # Unknown 4xx errors
        if during_publish:
            raise UncertainPublicationError(
                f"Unexpected response during media_publish (HTTP {status}, code={code}, type={err_type}): {safe_msg}"
            )
        raise UnexpectedProviderResponseError(
            f"Unexpected Instagram API error (HTTP {status}, code={code}): {safe_msg}"
        )

    def publish(self, request: PublishRequest) -> PublishResult:
        account_id, token = self._require_credentials(request.destination_account_id)
        if not request.media_path.is_file():
            raise MediaValidationError(f"Media file missing before upload: {request.media_path}")

        client = self._get_client()
        close_after = self._external_client is None
        try:
            # Step 1: Create media container (resumable upload or hosted URL)
            container_id, upload_uri = self._create_container(
                client=client,
                account_id=account_id,
                token=token,
                request=request,
            )
            if request.on_container_created:
                request.on_container_created(container_id)

            # Step 2: Upload binary bytes directly to rupload if using resumable mode
            if self.settings.instagram_upload_mode == "resumable":
                self._upload_resumable_bytes(
                    client=client,
                    container_id=container_id,
                    upload_uri=upload_uri,
                    token=token,
                    request=request,
                )

            # Step 3: Poll container until Meta finishes processing the video
            self._wait_for_container(client=client, container_id=container_id, token=token)

            # Step 4: Publish the ready container
            post_id = self._publish_container(
                client=client,
                account_id=account_id,
                container_id=container_id,
                token=token,
            )

            return PublishResult(
                awaiting_manual_approval=False,
                destination_post_id=post_id,
                destination_post_url=None,
                destination_container_id=container_id,
                raw_details={"container_id": container_id, "post_id": post_id},
            )
        finally:
            if close_after:
                client.close()

    def _create_container(
        self,
        *,
        client: httpx.Client,
        account_id: str,
        token: str,
        request: PublishRequest,
    ) -> tuple[str, Optional[str]]:
        url = self._graph_url(f"{account_id}/media")
        data: dict[str, Any] = {
            "media_type": "REELS",
            "caption": request.caption,
            "share_to_feed": "true" if self.settings.instagram_share_to_feed else "false",
        }
        if self.settings.instagram_upload_mode == "resumable":
            data["upload_type"] = "resumable"
        else:
            base = self.settings.public_media_base_url.rstrip("/")
            data["video_url"] = f"{base}/{request.media_path.name}"

        headers = {"Authorization": f"Bearer {token}"}
        try:
            resp = client.post(url, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise NetworkFailureError(
                f"Network error creating Instagram container: {self._sanitize(str(exc))}"
            ) from exc

        if resp.status_code >= 400:
            self._handle_api_error(resp, during_publish=False)

        payload = resp.json()
        container_id = payload.get("id")
        if not container_id:
            raise UnexpectedProviderResponseError(
                "Instagram container creation succeeded without returning a container ID."
            )
        upload_uri = payload.get("uri")
        return str(container_id), str(upload_uri) if upload_uri else None

    def _upload_resumable_bytes(
        self,
        *,
        client: httpx.Client,
        container_id: str,
        upload_uri: Optional[str],
        token: str,
        request: PublishRequest,
    ) -> None:
        if upload_uri:
            target_url = upload_uri
        else:
            base = self.settings.instagram_upload_base_url.rstrip("/")
            version = self.settings.instagram_graph_api_version.strip("/")
            target_url = f"{base}/ig-api-upload/{version}/{container_id}"

        file_size = request.media_path.stat().st_size
        headers = {
            "Authorization": f"OAuth {token}",
            "offset": "0",
            "file_size": str(file_size),
            "Content-Type": "application/octet-stream",
        }

        try:
            with request.media_path.open("rb") as fh:
                resp = client.post(target_url, content=fh.read(), headers=headers)
        except httpx.HTTPError as exc:
            raise NetworkFailureError(
                f"Network error during resumable upload: {self._sanitize(str(exc))}"
            ) from exc

        if resp.status_code >= 400:
            self._handle_api_error(resp, during_publish=False)

    def _wait_for_container(
        self,
        *,
        client: httpx.Client,
        container_id: str,
        token: str,
    ) -> None:
        url = self._graph_url(container_id)
        headers = {"Authorization": f"Bearer {token}"}
        deadline = time.monotonic() + self.settings.instagram_container_poll_timeout_seconds

        while True:
            try:
                resp = client.get(url, params={"fields": "status_code,status"}, headers=headers)
            except httpx.HTTPError as exc:
                raise NetworkFailureError(
                    f"Network error polling Instagram container status: {self._sanitize(str(exc))}"
                ) from exc

            if resp.status_code >= 400:
                self._handle_api_error(resp, during_publish=False)

            payload = resp.json()
            status_code = str(payload.get("status_code") or "").upper()
            if status_code in ("FINISHED", "PUBLISHED"):
                return
            if status_code in ("ERROR", "EXPIRED"):
                status_detail = self._sanitize(str(payload.get("status") or status_code))
                raise MediaValidationError(
                    f"Instagram container processing failed ({status_code}): {status_detail}"
                )

            if time.monotonic() >= deadline:
                raise TransientInfrastructureError(
                    f"Timed out waiting for Instagram container {container_id} to finish processing."
                )
            self._sleep(self.settings.instagram_container_poll_interval_seconds)

    def _publish_container(
        self,
        *,
        client: httpx.Client,
        account_id: str,
        container_id: str,
        token: str,
    ) -> str:
        url = self._graph_url(f"{account_id}/media_publish")
        headers = {"Authorization": f"Bearer {token}"}
        try:
            resp = client.post(url, data={"creation_id": container_id}, headers=headers)
        except httpx.HTTPError as exc:
            # Crucial: network failure DURING media_publish means Instagram may have
            # already created the post. Never blindly retry!
            raise UncertainPublicationError(
                "Network error occurred during media_publish; post may have been published. "
                f"Manual verification required (container={container_id}): {self._sanitize(str(exc))}"
            ) from exc

        if resp.status_code >= 400:
            self._handle_api_error(resp, during_publish=True)

        payload = resp.json()
        post_id = payload.get("id")
        if not post_id:
            raise UncertainPublicationError(
                "Instagram media_publish returned HTTP 200 without a media ID; manual review required."
            )
        return str(post_id)

    def verify(self, post_id: str) -> VerificationResult:
        _, token = self._require_credentials(self.settings.destination_instagram_account_id)
        url = self._graph_url(post_id)
        headers = {"Authorization": f"Bearer {token}"}
        client = self._get_client()
        close_after = self._external_client is None
        try:
            try:
                resp = client.get(
                    url,
                    params={"fields": "id,permalink,media_type,timestamp"},
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise PublicationVerificationError(
                    f"Network error verifying published post {post_id}: {self._sanitize(str(exc))}"
                ) from exc

            if resp.status_code >= 400:
                raise PublicationVerificationError(
                    f"Could not verify published post {post_id} (HTTP {resp.status_code})."
                )

            payload = resp.json()
            verified_id = str(payload.get("id") or "")
            if not verified_id:
                raise PublicationVerificationError(
                    f"Verification response for post {post_id} did not contain a valid ID."
                )
            return VerificationResult(
                verified=True,
                destination_post_id=verified_id,
                destination_post_url=payload.get("permalink"),
                detail="Verified via Instagram Graph API",
            )
        finally:
            if close_after:
                client.close()
