"""Method B: Authorized public source discovery & lazy on-demand video download via Instaloader."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import logging
from pathlib import Path
import re
import time
from typing import Optional
from urllib.parse import urlparse

import httpx

from app.adapters.acquisition.base import AcquiredVideo, AcquisitionAdapter, AcquisitionResult
from app.adapters.acquisition.export_adapter import sha256_file
from app.core.config import Settings
from app.core.exceptions import (
    AccountRestrictionError,
    AuthenticationError,
    NetworkFailureError,
    RateLimitError,
    SecurityChallengeError,
)
from app.core.network import build_outbound_client, sanitize_url_for_logs

logger = logging.getLogger(__name__)

_IG_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def normalize_instagram_source(raw: str) -> tuple[str, str]:
    """Parse an Instagram username (`@handle`, `handle`) or profile URL into `(username, profile_url)`."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Instagram source username or profile URL is required.")

    if "://" in cleaned or cleaned.lower().startswith(("instagram.com/", "www.instagram.com/")):
        url_str = cleaned if "://" in cleaned else f"https://{cleaned}"
        parsed = urlparse(url_str)
        host = (parsed.hostname or "").lower()
        if host not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
            raise ValueError(f"Expected an instagram.com profile URL, got host '{host}'.")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments or segments[0].lower() in ("p", "reel", "reels", "tv", "stories", "explore"):
            raise ValueError("Provide an Instagram profile URL (e.g., https://www.instagram.com/username/).")
        handle = segments[0].lstrip("@")
    else:
        handle = cleaned.lstrip("@").strip("/")

    if not _IG_USERNAME_RE.match(handle):
        raise ValueError(f"Invalid Instagram username format: '{handle}'.")

    return handle, f"https://www.instagram.com/{handle}/"


@dataclass(slots=True)
class ProfileAccessResult:
    """Result of checking accessibility of an authorized source Instagram profile."""

    accessible: bool
    username: str
    profile_url: str
    is_private: Optional[bool] = None
    post_count: Optional[int] = None
    full_name: Optional[str] = None
    message: str = ""
    error_code: Optional[str] = None


class InstaloaderAcquisitionAdapter(AcquisitionAdapter):
    """Read-only discovery & lazy download adapter using Instaloader for authorized content.

    - Accepts either a username or profile URL.
    - Supports inventory-only discovery (`download_media=False`) so videos are downloaded
      lazily only when a migration job actually needs them.
    - Strictly read-only: never deletes, modifies, likes, or interacts with the source account.
    - If Instagram restricts access or rate-limits requests, immediately raises a typed
      intervention exception so discovery pauses and notifies the administrator. Never
      attempts to circumvent CAPTCHAs, rate limits, or access controls.
    """

    name = "instaloader"

    def __init__(self, settings: Settings, *, proxy_url: Optional[str] = None) -> None:
        self.settings = settings
        self.proxy_url = proxy_url

    def _build_loader(self, source_account: str):
        try:
            import instaloader  # type: ignore
        except ImportError as exc:
            raise RuntimeError("instaloader package is not installed") from exc

        loader = instaloader.Instaloader(
            download_pictures=False,
            download_videos=True,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            quiet=True,
            max_connection_attempts=1,  # Never hammer Instagram on 429/restrictions
        )

        # Standard optional outbound proxy (no rotation or anti-detection)
        if self.proxy_url:
            loader.context._session.proxies = {
                "http": self.proxy_url,
                "https": self.proxy_url,
            }

        if self.settings.instaloader_session_file:
            session_path = Path(self.settings.instaloader_session_file)
            if not session_path.is_absolute():
                session_path = self.settings.credentials_dir / session_path
            if session_path.is_file():
                try:
                    loader.load_session_from_file(source_account, filename=str(session_path))
                except Exception as exc:
                    raise AuthenticationError(
                        f"Failed to load Instaloader session file: {exc}"
                    ) from exc

        return instaloader, loader

    def check_profile_access(self, raw_source: str) -> ProfileAccessResult:
        """Verify whether the authorized source Instagram profile is accessible right now."""
        username, profile_url = normalize_instagram_source(raw_source)
        instaloader, loader = self._build_loader(username)
        try:
            profile = instaloader.Profile.from_username(loader.context, username)
            if profile.is_private and not loader.context.is_logged_in:
                return ProfileAccessResult(
                    accessible=False,
                    username=username,
                    profile_url=profile_url,
                    is_private=True,
                    post_count=getattr(profile, "mediacount", None),
                    full_name=getattr(profile, "full_name", None),
                    message=(
                        f"@{username} is private. Automated discovery requires public access "
                        "or an official Instagram Data Export ZIP."
                    ),
                    error_code="SOURCE_PRIVATE",
                )
            return ProfileAccessResult(
                accessible=True,
                username=username,
                profile_url=profile_url,
                is_private=bool(profile.is_private),
                post_count=getattr(profile, "mediacount", None),
                full_name=getattr(profile, "full_name", None),
                message=f"Connected to @{username} ({getattr(profile, 'mediacount', 0)} total posts visible).",
            )
        except Exception as exc:
            try:
                self._classify_and_raise(exc)
            except Exception as typed:
                return ProfileAccessResult(
                    accessible=False,
                    username=username,
                    profile_url=profile_url,
                    message=sanitize_url_for_logs(str(typed)),
                    error_code=getattr(typed, "code", "SOURCE_INACCESSIBLE"),
                )

    def acquire(
        self,
        *,
        source_account: str,
        staging_dir: Path,
        source_path: Optional[Path] = None,
        max_items: Optional[int] = None,
        download_media: bool = False,
        existing_shortcodes: Optional[set[str]] = None,
        force_enabled: bool = False,
    ) -> AcquisitionResult:
        """Discover authorized video/Reel posts (and optionally stage media locally)."""
        if not self.settings.instaloader_enabled and not force_enabled:
            raise AccountRestrictionError(
                "Instaloader acquisition is disabled by configuration (INSTALOADER_ENABLED=false). "
                "Use Instagram Export Import or enable authorized source discovery."
            )

        username, _ = normalize_instagram_source(source_account)
        instaloader, loader = self._build_loader(username)
        staging_dir.mkdir(parents=True, exist_ok=True)
        result = AcquisitionResult()
        known = existing_shortcodes or set()

        try:
            profile = instaloader.Profile.from_username(loader.context, username)
            if profile.is_private and not loader.context.is_logged_in:
                raise AuthenticationError(
                    f"Source account @{username} is private. Use an official Instagram data export "
                    "instead of unauthenticated scraping."
                )

            discovered_count = 0
            for post in profile.get_posts():
                if not post.is_video:
                    continue
                if max_items is not None and discovered_count >= max_items:
                    break

                shortcode = post.shortcode
                source_url = f"https://www.instagram.com/p/{shortcode}/"
                caption = post.caption or ""
                published_at = post.date_utc.replace(tzinfo=timezone.utc)
                video_url = post.video_url
                duration = getattr(post, "video_duration", None)

                local_path: Optional[Path] = None
                file_hash: Optional[str] = None
                file_size: Optional[int] = None

                # Incremental efficiency: skip downloading media for already-known shortcodes
                if download_media and shortcode not in known:
                    if not video_url:
                        result.errors.append(f"No video URL available for post {shortcode}")
                        continue
                    target_file = staging_dir / f"{shortcode}.mp4"
                    if not target_file.exists():
                        self._download_video_url(video_url, target_file)
                    local_path = target_file
                    file_hash = sha256_file(target_file)
                    file_size = target_file.stat().st_size

                result.videos.append(
                    AcquiredVideo(
                        source_account=username,
                        source_shortcode=shortcode,
                        source_url=source_url,
                        original_caption=caption,
                        original_published_at=published_at,
                        local_media_path=local_path,
                        media_sha256=file_hash,
                        media_size=file_size,
                        video_duration=duration,
                        remote_media_url=video_url,
                        metadata={
                            "import_method": "instaloader",
                            "typename": getattr(post, "typename", None),
                            "is_video": True,
                            "video_view_count": getattr(post, "video_view_count", None),
                            "lazy_download": not download_media,
                        },
                    )
                )
                discovered_count += 1

                if self.settings.instaloader_request_delay_seconds > 0:
                    time.sleep(self.settings.instaloader_request_delay_seconds)

        except (
            AccountRestrictionError,
            AuthenticationError,
            RateLimitError,
            SecurityChallengeError,
            NetworkFailureError,
        ):
            raise
        except Exception as exc:
            self._classify_and_raise(exc)

        return result

    def download_single_video(
        self,
        *,
        source_account: str,
        shortcode: str,
        staging_dir: Path,
        remote_media_url: Optional[str] = None,
    ) -> tuple[Path, str, int]:
        """Lazily download one video on demand right before validation/publishing.

        Tries `remote_media_url` first if provided; if expired (403/410) or absent,
        refreshes the fresh video URL via Instaloader `Post.from_shortcode`.
        """
        staging_dir.mkdir(parents=True, exist_ok=True)
        target_file = staging_dir / f"{shortcode}.mp4"

        if remote_media_url:
            try:
                self._download_video_url(remote_media_url, target_file)
                return target_file, sha256_file(target_file), target_file.stat().st_size
            except (httpx.HTTPError, NetworkFailureError) as exc:
                logger.info(
                    "Stored remote_media_url for %s expired or failed (%s); refreshing via shortcode.",
                    shortcode,
                    sanitize_url_for_logs(str(exc)),
                )

        username, _ = normalize_instagram_source(source_account)
        instaloader, loader = self._build_loader(username)
        try:
            post = instaloader.Post.from_shortcode(loader.context, shortcode)
            if not post.is_video or not post.video_url:
                raise AccountRestrictionError(
                    f"Source post {shortcode} is no longer accessible as a video."
                )
            self._download_video_url(post.video_url, target_file)
            return target_file, sha256_file(target_file), target_file.stat().st_size
        except (
            AccountRestrictionError,
            AuthenticationError,
            RateLimitError,
            SecurityChallengeError,
            NetworkFailureError,
        ):
            raise
        except Exception as exc:
            self._classify_and_raise(exc)
            raise  # unreachable

    def _download_video_url(self, url: str, target_file: Path) -> None:
        """Stream-download a video URL to disk in chunks (never loads full video in RAM)."""
        client = build_outbound_client(
            proxy_url=self.proxy_url,
            timeout_seconds=self.settings.outbound_proxy_timeout_seconds,
        )
        tmp_path = target_file.with_suffix(".mp4.part")
        try:
            with client.stream("GET", url, follow_redirects=True) as resp:
                if resp.status_code == 429:
                    raise RateLimitError(
                        "Instagram CDN rate-limited video download (HTTP 429)."
                    )
                if resp.status_code in (401, 403):
                    raise NetworkFailureError(
                        f"Video media URL rejected or expired (HTTP {resp.status_code})."
                    )
                if resp.status_code >= 400:
                    raise NetworkFailureError(
                        f"Failed downloading video media (HTTP {resp.status_code})."
                    )
                with tmp_path.open("wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        if chunk:
                            out.write(chunk)
            tmp_path.replace(target_file)
        except httpx.HTTPError as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise NetworkFailureError(
                f"Network error downloading video media: {sanitize_url_for_logs(str(exc))}"
            ) from exc
        finally:
            client.close()

    @staticmethod
    def _classify_and_raise(exc: Exception) -> None:
        """Map Instaloader errors into structured restriction/auth/network exceptions."""
        name = type(exc).__name__
        msg = sanitize_url_for_logs(str(exc))
        low = msg.lower()

        if "TooManyRequests" in name or "429" in low or "rate limit" in low or "please wait" in low:
            raise RateLimitError(
                "Instagram rate-limited content acquisition. Discovery paused; "
                "use an official Instagram data export or wait before retrying."
            ) from exc
        if "Checkpoint" in name or "challenge" in low or "checkpoint" in low:
            raise SecurityChallengeError(
                "Instagram requested a security checkpoint during acquisition. "
                "Discovery paused for manual administrator review."
            ) from exc
        if (
            "LoginRequired" in name
            or "BadCredentials" in name
            or "TwoFactorAuth" in name
            or "401" in low
            or "403" in low
            or "login" in low
        ):
            raise AuthenticationError(
                "Instagram restricted unauthenticated/session access during discovery. "
                "Discovery paused; prefer official Instagram data export."
            ) from exc
        if "ProfileNotExists" in name or "404" in low or "not found" in low:
            raise AccountRestrictionError(
                f"Instagram profile does not exist or is inaccessible: {msg}"
            ) from exc
        if "ConnectionException" in name or "timeout" in low or "connection" in low or "proxy" in low:
            raise NetworkFailureError(f"Transient network failure during acquisition: {msg}") from exc
        raise AccountRestrictionError(f"Instagram acquisition blocked ({name}): {msg}") from exc
