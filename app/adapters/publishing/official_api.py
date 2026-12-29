"""Official Instagram Content Publishing API adapter (Meta Graph API)."""

from __future__ import annotations

from collections.abc import Iterator
import logging
from pathlib import Path
import time
from typing import Any, Optional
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
    AccountInterventionRequiredError,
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
    UntrustedEndpointError,
)
from app.core.logging import sanitize_text

logger = logging.getLogger(__name__)

# Strict allowlists for transmitting OAuth/Bearer Instagram credentials
TRUSTED_META_GRAPH_HOSTS: frozenset[str] = frozenset(
    {
        "graph.facebook.com",
        "graph.instagram.com",
    }
)
TRUSTED_META_UPLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "rupload.facebook.com",
    }
)
UPLOAD_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming chunks


def validate_trusted_meta_url(url: str, *, allowed_hosts: frozenset[str]) -> str:
    """Strictly validate a destination URL before transmitting Instagram credentials.

    Enforces:
    - HTTPS scheme only
    - No embedded userinfo (prevents https://rupload.facebook.com@evil.com spoofing)
    - Standard HTTPS port only (None or 443)
    - Exact lowercase hostname membership in the trusted Meta allowlist
    """
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise UntrustedEndpointError(
            f"Refused to send Instagram credentials to non-HTTPS endpoint: scheme={parsed.scheme!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise UntrustedEndpointError(
            "Refused to send Instagram credentials to URL containing embedded userinfo."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise UntrustedEndpointError(f"Refused invalid port in Meta endpoint URL: {exc}") from exc
    if port not in (None, 443):
        raise UntrustedEndpointError(
            f"Refused to send Instagram credentials to non-standard port: {port}"
        )
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if hostname not in allowed_hosts:
        raise UntrustedEndpointError(
            f"Refused to send Instagram credentials to untrusted host '{hostname}'. "
            f"Allowed hosts: {', '.join(sorted(allowed_hosts))}."
        )
    return url.strip()


def _iter_file_chunks(path: Path, chunk_size: int = UPLOAD_STREAM_CHUNK_BYTES) -> Iterator[bytes]:
    """Stream file bytes off disk in fixed chunks so large videos never load into RAM."""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            yield chunk


class OfficialInstagramAPIAdapter(PublishingAdapter):
    """Publishes Reels via Meta's official Instagram Content Publishing API.

    Security & Memory Guarantees:
    - Validates every Graph API URL and Meta-returned resumable upload URI against
      trusted Meta HTTPS hosts before attaching OAuth/Bearer credentials.
    - Streams video bytes in 1 MiB chunks directly from disk with explicit Content-Length
      instead of reading the entire file into memory.
    """

    provider_name = "official_api"
    provider_category = "official"
    requires_manual_approval = False

    def __init__(
        self,
        settings: Settings,
        client: Optional[httpx.Client] = None,
        sleep_fn=time.sleep,
        chunk_size: int = UPLOAD_STREAM_CHUNK_BYTES,
        *,
        credentials: Optional[dict[str, Any]] = None,
        proxy_url: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self._external_client = client
        self._sleep = sleep_fn
        self._chunk_size = chunk_size
        self._creds = credentials or {}
        self._proxy_url = proxy_url

    def _get_client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        from app.core.network import build_outbound_client

        return build_outbound_client(
            proxy_url=self._proxy_url,
            timeout_seconds=self.settings.outbound_proxy_timeout_seconds,
        )

    def _require_credentials(self, destination_account_id: str) -> tuple[str, str]:
        account_id = (
            destination_account_id
            or str(self._creds.get("account_identifier") or "")
            or self.settings.destination_instagram_account_id
        ).strip()
        token = (
            str(self._creds.get("access_token") or "")
            or self.settings.instagram_access_token
        ).strip()
        if not account_id:
            raise AuthenticationError(
                "DESTINATION_INSTAGRAM_ACCOUNT_ID is not configured for official API publishing."
            )
        if not token:
            raise AuthenticationError(
                "INSTAGRAM_ACCESS_TOKEN is not configured for official API publishing."
            )
        return account_id, token

    def test_connection(self):
        """Check Graph API access token validity and destination Instagram account accessibility."""
        from app.adapters.publishing.base import ConnectionCheckResult

        try:
            account_id, token = self._require_credentials("")
        except AuthenticationError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="disconnected",
                provider=self.provider_name,
                required_action=str(exc),
                message=str(exc),
            )

        url = self._graph_url(account_id)
        client = self._get_client()
        close_after = self._external_client is None
        try:
            resp = client.get(
                url,
                params={"fields": "id,username,account_type"},
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code >= 400:
                try:
                    self._handle_api_error(resp)
                except ExpiredAccessTokenError as exc:
                    return ConnectionCheckResult(
                        connected=False,
                        auth_status="expired",
                        provider=self.provider_name,
                        account_identifier=account_id,
                        required_action="Generate a fresh long-lived Instagram access token and save it in Accounts.",
                        message=str(exc),
                    )
                except SecurityChallengeError as exc:
                    return ConnectionCheckResult(
                        connected=False,
                        auth_status="verification_required",
                        provider=self.provider_name,
                        account_identifier=account_id,
                        required_action="Resolve the Instagram verification prompt manually, then re-test connection.",
                        message=str(exc),
                    )
                except AccountRestrictionError as exc:
                    return ConnectionCheckResult(
                        connected=False,
                        auth_status="restricted",
                        provider=self.provider_name,
                        account_identifier=account_id,
                        restrictions=["account_or_permission_restricted"],
                        required_action="Check Meta App permissions and Instagram Business account status.",
                        message=str(exc),
                    )
                except Exception as exc:
                    return ConnectionCheckResult(
                        connected=False,
                        auth_status="error",
                        provider=self.provider_name,
                        account_identifier=account_id,
                        message=str(exc),
                    )

            data = resp.json()
            ig_user = str(data.get("username") or "")
            acct_type = str(data.get("account_type") or "")
            return ConnectionCheckResult(
                connected=True,
                auth_status="connected",
                provider=self.provider_name,
                account_identifier=str(data.get("id") or account_id),
                username=ig_user or None,
                message=f"Connected to Instagram Graph API account @{ig_user or account_id}"
                + (f" ({acct_type})" if acct_type else "")
                + ".",
            )
        except httpx.HTTPError as exc:
            return ConnectionCheckResult(
                connected=False,
                auth_status="error",
                provider=self.provider_name,
                account_identifier=account_id,
                message=f"Network error testing Meta Graph API: {self._sanitize(str(exc))}",
            )
        finally:
            if close_after:
                client.close()

    def _graph_url(self, path: str) -> str:
        base = self.settings.instagram_graph_api_base_url.rstrip("/")
        version = self.settings.instagram_graph_api_version.strip("/")
        clean_path = path.lstrip("/")
        full_url = f"{base}/{version}/{clean_path}"
        return validate_trusted_meta_url(full_url, allowed_hosts=TRUSTED_META_GRAPH_HOSTS)

    def _sanitize(self, message: str) -> str:
        from app.core.network import sanitize_url_for_logs

        extra = [str(self._creds.get("access_token") or ""), self._proxy_url or ""]
        secrets = list(self.settings.sensitive_values()) + [s for s in extra if s and len(s) >= 6]
        return sanitize_url_for_logs(sanitize_text(message, secrets))

    def _handle_api_error(
        self,
        response: httpx.Response,
        *,
        during_publish: bool = False,
        during_verify: bool = False,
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

        # Authentication / Expired token (MUST pause workflow even during verify!)
        if (
            code == 190
            or subcode in (463, 467)
            or "session has expired" in low
            or ("token" in low and status == 401)
        ):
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
        if (
            code in (10, 200, 368)
            or "action is blocked" in low
            or "restricted" in low
            or status == 403
        ):
            raise AccountRestrictionError(
                f"Instagram account or permission restriction (code={code}): {safe_msg}"
            )

        # Rate limiting
        if (
            status == 429
            or code in (4, 17, 32, 613)
            or "rate limit" in low
            or "publishing limit" in low
        ):
            raise RateLimitError(f"Instagram API rate limit reached (code={code}): {safe_msg}")

        if during_verify:
            raise PublicationVerificationError(
                f"Could not verify published post (HTTP {status}, code={code}): {safe_msg}"
            )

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

            # Step 2: Stream binary bytes directly to validated Meta rupload endpoint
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
            raw_target = upload_uri
        else:
            base = self.settings.instagram_upload_base_url.rstrip("/")
            version = self.settings.instagram_graph_api_version.strip("/")
            raw_target = f"{base}/ig-api-upload/{version}/{container_id}"

        # CRITICAL: Validate destination host & HTTPS scheme BEFORE attaching OAuth credentials
        target_url = validate_trusted_meta_url(
            raw_target,
            allowed_hosts=TRUSTED_META_UPLOAD_HOSTS,
        )

        file_size = request.media_path.stat().st_size
        headers = {
            "Authorization": f"OAuth {token}",
            "offset": "0",
            "file_size": str(file_size),
            "Content-Length": str(file_size),
            "Content-Type": "application/octet-stream",
        }

        try:
            resp = client.post(
                target_url,
                content=_iter_file_chunks(request.media_path, chunk_size=self._chunk_size),
                headers=headers,
            )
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
                self._handle_api_error(resp, during_verify=True)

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
