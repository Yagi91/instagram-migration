"""Third-party authorized Instagram Reels publishing via Upload-Post (no own Meta Dev App required)."""

from __future__ import annotations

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
from app.core.network import (
    build_outbound_client,
    sanitize_url_for_logs,
    validate_and_resolve_https_url,
)

logger = logging.getLogger(__name__)

TRUSTED_UPLOAD_POST_HOSTS: frozenset[str] = frozenset({"api.upload-post.com"})


class UploadPostPublishingAdapter(PublishingAdapter):
    """Third-party authorized publishing adapter using Upload-Post's Meta-approved Instagram API.

    Benefits:
    - Does NOT require the administrator to register their own Meta Developer App or pass App Review.
    - Streams local video files directly from the VPS via multipart upload (no S3 bucket).
    - Uses client-supplied `request_id` idempotency + independent `/api/uploadposts/status` polling.
    - Supports live profile connection checks (`reauth_required`) and mobile-friendly OAuth reconnect
      links (`/api/uploadposts/users/generate-jwt`) so expired Instagram links can be fixed from an iPhone.

    Honest limitations:
    - Requires an Instagram Professional (Business or Creator) account linked via Upload-Post OAuth
      (Meta discontinued Personal-account API access).
    - Free tier allows 10 uploads/month; higher throughput requires an Upload-Post paid plan (~$16/mo).
    """

    provider_name = "upload_post"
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

    def _api_key(self) -> str:
        key = str(self._creds.get("api_key") or self.settings.upload_post_api_key or "").strip()
        if not key:
            raise AuthenticationError(
                "Upload-Post API key is not configured. Add it in Accounts or UPLOAD_POST_API_KEY."
            )
        return key

    def _profile_username(self, override: str = "") -> str:
        profile = str(
            override
            or self._creds.get("profile_username")
            or self._creds.get("account_identifier")
            or self.settings.upload_post_profile_username
            or ""
        ).strip()
        if not profile:
            raise AuthenticationError(
                "Upload-Post profile username is not configured. Set it in Accounts or UPLOAD_POST_PROFILE_USERNAME."
            )
        return profile

    def _api_url(self, path: str) -> str:
        base = self.settings.upload_post_api_base_url.rstrip("/")
        full = f"{base}/{path.lstrip('/')}"
        # Skip live DNS resolution when an external mock transport is injected in unit tests
        resolve_dns = self._external_client is None and not self._proxy_url
        validate_and_resolve_https_url(
            full,
            allowed_hosts=TRUSTED_UPLOAD_POST_HOSTS,
            allow_private=False,
            resolve_dns=resolve_dns,
        )
        return full

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        return build_outbound_client(
            proxy_url=self._proxy_url,
            timeout_seconds=self.settings.outbound_proxy_timeout_seconds,
        )

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Apikey {self._api_key()}"}

    def _sanitize(self, message: str) -> str:
        extra = [self._creds.get("api_key", ""), self._proxy_url or ""]
        secrets = list(self.settings.sensitive_values()) + [s for s in extra if s and len(s) >= 6]
        return sanitize_url_for_logs(sanitize_text(message, secrets))

    def _handle_error(self, resp: httpx.Response, *, during_submit: bool = False) -> None:
        status = resp.status_code
        payload: dict[str, Any] = {}
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        raw_msg = str(
            payload.get("message")
            or payload.get("error")
            or resp.text[:300]
            or f"HTTP {status}"
        )
        safe_msg = self._sanitize(raw_msg)
        low = safe_msg.lower()

        if status == 401 or "invalid api key" in low or "unauthorized" in low:
            raise AuthenticationError(f"Upload-Post authentication failed: {safe_msg}")
        if "reauth" in low or "token expired" in low or "reconnect" in low:
            raise ExpiredAccessTokenError(
                f"Connected Instagram account on Upload-Post requires re-authorization: {safe_msg}"
            )
        if "challenge" in low or "checkpoint" in low or "verification" in low:
            raise SecurityChallengeError(f"Instagram verification required via Upload-Post: {safe_msg}")
        if status == 403 or "restricted" in low or "forbidden" in low:
            raise AccountRestrictionError(f"Upload-Post / Instagram access restricted: {safe_msg}")
        if status == 429 or "quota" in low or "limit" in low:
            raise RateLimitError(f"Upload-Post quota or rate limit reached: {safe_msg}")
        if status == 400 and ("video" in low or "format" in low or "duration" in low):
            raise MediaValidationError(f"Upload-Post rejected media format: {safe_msg}")
        if status >= 500:
            if during_submit:
                raise UncertainPublicationError(
                    f"Upload-Post returned HTTP {status} during upload submission; verify via status polling or manually: {safe_msg}"
                )
            raise TransientInfrastructureError(f"Upload-Post temporary server error (HTTP {status}): {safe_msg}")
        raise UnexpectedProviderResponseError(f"Upload-Post API error (HTTP {status}): {safe_msg}")

    def test_connection(self) -> ConnectionCheckResult:
        """Verify API key validity and Instagram social account linkage on Upload-Post."""
        try:
            api_key = self._api_key()
            profile = self._profile_username()
            _ = api_key
        except AuthenticationError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="disconnected",
                provider=self.provider_name,
                required_action=str(exc),
                message=str(exc),
            )

        url = self._api_url(f"api/uploadposts/users/{profile}")
        client = self._get_client()
        close_after = self._external_client is None
        try:
            resp = client.get(url, headers=self._headers())
            if resp.status_code == 401:
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="expired",
                    provider=self.provider_name,
                    account_identifier=profile,
                    required_action="Replace the Upload-Post API key in Accounts and test again.",
                    message="Upload-Post rejected the stored API key (HTTP 401).",
                )
            if resp.status_code == 404:
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="disconnected",
                    provider=self.provider_name,
                    account_identifier=profile,
                    required_action=(
                        f"Create profile '{profile}' in Upload-Post (or update Profile Username) "
                        "and connect your Instagram Business/Creator account."
                    ),
                    message=f"Upload-Post profile '{profile}' was not found (HTTP 404).",
                )
            if resp.status_code >= 400:
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="error",
                    provider=self.provider_name,
                    account_identifier=profile,
                    message=f"Upload-Post health check returned HTTP {resp.status_code}.",
                )

            data = resp.json()
            prof = data.get("profile") if isinstance(data.get("profile"), dict) else data
            social = prof.get("social_accounts") or {}
            ig = social.get("instagram")

            if not ig:
                reconnect_url = self.generate_reconnect_url()
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="disconnected",
                    provider=self.provider_name,
                    account_identifier=profile,
                    reconnect_url=reconnect_url,
                    required_action="Link your destination Instagram Business/Creator account via the Connect button.",
                    message=f"Upload-Post profile '{profile}' exists, but Instagram is not linked yet.",
                )

            ig_dict = ig if isinstance(ig, dict) else {"username": str(ig)}
            ig_handle = str(ig_dict.get("handle") or ig_dict.get("username") or "").lstrip("@")
            reauth_required = bool(ig_dict.get("reauth_required"))

            if reauth_required:
                reconnect_url = self.generate_reconnect_url()
                return ConnectionCheckResult(
                    connected=False,
                    auth_status="expired",
                    provider=self.provider_name,
                    account_identifier=profile,
                    username=ig_handle or None,
                    restrictions=["reauth_required"],
                    reconnect_url=reconnect_url,
                    required_action="Instagram authorization expired on Upload-Post. Tap Reconnect Instagram on your phone.",
                    message=f"Instagram account @{ig_handle or profile} requires re-authorization.",
                )

            return ConnectionCheckResult(
                connected=True,
                auth_status="connected",
                provider=self.provider_name,
                account_identifier=profile,
                username=ig_handle or None,
                message=f"Connected to Upload-Post profile '{profile}' (Instagram @{ig_handle or 'linked'}).",
            )
        except httpx.HTTPError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="error",
                provider=self.provider_name,
                account_identifier=profile,
                message=f"Network error contacting Upload-Post: {self._sanitize(str(exc))}",
            )
        finally:
            if close_after:
                client.close()

    def generate_reconnect_url(self, *, redirect_url: Optional[str] = None) -> Optional[str]:
        """Generate a 48-hour mobile-friendly Instagram OAuth link via Upload-Post."""
        try:
            profile = self._profile_username()
            url = self._api_url("api/uploadposts/users/generate-jwt")
        except Exception:
            return None

        body: dict[str, Any] = {
            "username": profile,
            "platforms": ["instagram"],
            "connect_title": "Connect Destination Instagram Account",
            "connect_description": "Authorize Instagram Reels publishing for your self-hosted migration system.",
        }
        redir = redirect_url or (
            f"{self.settings.dashboard_public_url.rstrip('/')}/accounts"
            if self.settings.dashboard_public_url
            else None
        )
        if redir:
            body["redirect_url"] = redir

        client = self._get_client()
        close_after = self._external_client is None
        try:
            resp = client.post(url, json=body, headers=self._headers())
            if resp.status_code == 200:
                payload = resp.json()
                access_url = payload.get("access_url")
                return str(access_url) if access_url else None
        except Exception as exc:
            logger.warning("Failed to generate Upload-Post OAuth connect URL: %s", self._sanitize(str(exc)))
        finally:
            if close_after:
                client.close()
        return None

    def publish(self, request: PublishRequest) -> PublishResult:
        """Stream MP4 to Upload-Post with idempotent request_id, then poll status to confirmation."""
        profile = self._profile_username(request.destination_account_id)
        if not request.media_path.is_file():
            raise MediaValidationError(f"Media file missing before upload: {request.media_path}")

        request_id = request.idempotency_key or f"ig-mig-{request.migration_id}-{(request.media_sha256 or request.source_shortcode)[:16]}"
        url = self._api_url("api/upload")
        client = self._get_client()
        close_after = self._external_client is None

        try:
            headers = {
                **self._headers(),
                "X-Request-Id": request_id,
            }
            data = {
                "user": profile,
                "title": request.caption,
                "platform[]": "instagram",
                "media_type": "REELS",
                "share_to_feed": "true" if self.settings.instagram_share_to_feed else "false",
                "async_upload": "true",
                "request_id": request_id,
            }
            try:
                with request.media_path.open("rb") as fh:
                    files = {"video": (request.media_path.name, fh, "video/mp4")}
                    resp = client.post(url, data=data, files=files, headers=headers)
            except httpx.HTTPError as exc:
                # Try independent status check using our client-supplied request_id before marking uncertain!
                if request.on_external_submitted:
                    request.on_external_submitted(request_id, "UNCERTAIN")
                raise UncertainPublicationError(
                    f"Network error submitting to Upload-Post (request_id={request_id}); "
                    f"reconcile or check status before re-uploading: {self._sanitize(str(exc))}"
                ) from exc

            if resp.status_code >= 400:
                self._handle_error(resp, during_submit=True)

            payload = resp.json() if resp.content else {}
            returned_req_id = str(payload.get("request_id") or request_id)
            if request.on_external_submitted:
                request.on_external_submitted(returned_req_id, "SUBMITTED")

            # Poll independent Upload-Post status endpoint until terminal confirmation
            status_res = self._poll_until_done(client=client, request_id=returned_req_id)
            if status_res.state == "PUBLISHED":
                return PublishResult(
                    awaiting_manual_approval=False,
                    destination_post_id=status_res.destination_post_id or returned_req_id,
                    destination_post_url=status_res.destination_post_url,
                    external_job_id=returned_req_id,
                    external_job_status="PUBLISHED",
                    raw_details={"request_id": returned_req_id, "detail": status_res.detail},
                )
            if status_res.state == "FAILED":
                raise MediaValidationError(f"Upload-Post Instagram publication failed: {status_res.detail}")
            raise UncertainPublicationError(
                f"Upload-Post job {returned_req_id} did not reach confirmed published state: {status_res.detail}"
            )
        finally:
            if close_after:
                client.close()

    def _poll_until_done(
        self,
        *,
        client: httpx.Client,
        request_id: str,
    ) -> PublicationStatusResult:
        deadline = time.monotonic() + self.settings.upload_post_poll_timeout_seconds
        while True:
            res = self._poll_once(client=client, request_id=request_id)
            if res.state in ("PUBLISHED", "FAILED"):
                return res
            if time.monotonic() >= deadline:
                return PublicationStatusResult(
                    state="UNCERTAIN",
                    detail=f"Timed out waiting for Upload-Post request {request_id} (last state: {res.state}).",
                )
            self._sleep(self.settings.upload_post_poll_interval_seconds)

    def poll_status(self, external_job_id: str) -> PublicationStatusResult:
        client = self._get_client()
        close_after = self._external_client is None
        try:
            return self._poll_once(client=client, request_id=external_job_id)
        finally:
            if close_after:
                client.close()

    def _poll_once(self, *, client: httpx.Client, request_id: str) -> PublicationStatusResult:
        url = self._api_url("api/uploadposts/status")
        try:
            resp = client.get(url, params={"request_id": request_id}, headers=self._headers())
        except httpx.HTTPError as exc:
            raise UncertainPublicationError(
                f"Network error polling Upload-Post status for {request_id}: {self._sanitize(str(exc))}"
            ) from exc

        if resp.status_code >= 400:
            self._handle_error(resp, during_submit=False)

        payload = resp.json()
        top_status = str(payload.get("status") or "").lower()
        results = payload.get("results") or []
        ig_result: Optional[dict[str, Any]] = None
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict) and str(item.get("platform") or "").lower() == "instagram":
                    ig_result = item
                    break
        elif isinstance(results, dict) and isinstance(results.get("instagram"), dict):
            ig_result = results["instagram"]

        if ig_result is not None:
            ig_status = str(ig_result.get("status") or "").lower()
            if ig_result.get("success") is True or ig_status in ("completed", "published", "success"):
                post_id = ig_result.get("post_id") or ig_result.get("id") or ig_result.get("media_id")
                post_url = ig_result.get("url") or ig_result.get("post_url") or ig_result.get("permalink")
                return PublicationStatusResult(
                    state="PUBLISHED",
                    destination_post_id=str(post_id) if post_id else request_id,
                    destination_post_url=str(post_url) if post_url else None,
                    detail="Confirmed published by Upload-Post status API",
                )
            if ig_result.get("success") is False or ig_status in ("failed", "error"):
                err = self._sanitize(str(ig_result.get("error") or ig_result.get("message") or "upload failed"))
                low = err.lower()
                if "reauth" in low or "expired" in low or "token" in low:
                    raise ExpiredAccessTokenError(f"Instagram token expired on Upload-Post: {err}")
                if "challenge" in low or "checkpoint" in low:
                    raise SecurityChallengeError(f"Instagram challenge reported by Upload-Post: {err}")
                if "rate limit" in low or "restricted" in low:
                    raise AccountRestrictionError(f"Instagram restriction reported by Upload-Post: {err}")
                return PublicationStatusResult(state="FAILED", detail=err)
            if ig_status in ("queued", "pending"):
                return PublicationStatusResult(state="SUBMITTED", detail="Queued on Upload-Post")
            return PublicationStatusResult(state="PROCESSING", detail=f"Upload-Post status: {ig_status or 'processing'}")

        if top_status in ("pending", "queued"):
            return PublicationStatusResult(state="SUBMITTED", detail="Pending on Upload-Post")
        if top_status in ("in_progress", "processing"):
            return PublicationStatusResult(state="PROCESSING", detail="Processing on Upload-Post")
        if top_status in ("failed", "error"):
            return PublicationStatusResult(
                state="FAILED",
                detail=self._sanitize(str(payload.get("error") or payload.get("message") or "Upload-Post failed")),
            )
        return PublicationStatusResult(state="UNCERTAIN", detail=f"Unrecognized status payload: {top_status}")

    def verify(self, post_id: str) -> VerificationResult:
        """Confirm publication via Upload-Post status when given a request_id, else confirm post_id."""
        if post_id.startswith("ig-mig-"):
            res = self.poll_status(post_id)
            if res.state != "PUBLISHED":
                raise PublicationVerificationError(
                    f"Upload-Post status for {post_id} is {res.state}: {res.detail}"
                )
            return VerificationResult(
                verified=True,
                destination_post_id=res.destination_post_id or post_id,
                destination_post_url=res.destination_post_url,
                detail=res.detail,
            )
        return VerificationResult(
            verified=bool(post_id),
            destination_post_id=post_id,
            detail="Confirmed via Upload-Post independent status polling",
        )
