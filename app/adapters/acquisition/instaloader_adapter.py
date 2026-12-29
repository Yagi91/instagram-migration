"""Method B: Optional Instaloader adapter for authorized public video/Reel acquisition."""

from __future__ import annotations

from datetime import timezone
import logging
from pathlib import Path
import time
from typing import Optional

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

logger = logging.getLogger(__name__)


class InstaloaderAcquisitionAdapter(AcquisitionAdapter):
    """Read-only acquisition adapter using Instaloader for authorized public content.

    Strictly acquires video posts and Reels without modifying or interacting with
    the source account. If Instagram restricts access, raises a structured restriction
    or rate-limit error so the worker suspends acquisition and notifies the admin
    rather than attempting to bypass restrictions.
    """

    name = "instaloader"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def acquire(
        self,
        *,
        source_account: str,
        staging_dir: Path,
        source_path: Optional[Path] = None,
        max_items: Optional[int] = None,
    ) -> AcquisitionResult:
        if not self.settings.instaloader_enabled:
            raise AccountRestrictionError(
                "Instaloader acquisition is disabled by configuration (INSTALOADER_ENABLED=false). "
                "Use Instagram Export Import or enable INSTALOADER_ENABLED for authorized content."
            )

        if not source_account:
            raise ValueError("source_account username is required for Instaloader acquisition.")

        try:
            import instaloader  # type: ignore
        except ImportError as exc:
            raise RuntimeError("instaloader package is not installed") from exc

        staging_dir.mkdir(parents=True, exist_ok=True)
        result = AcquisitionResult()

        loader = instaloader.Instaloader(
            download_pictures=False,
            download_videos=True,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            quiet=True,
            max_connection_attempts=1,  # Never hammer Instagram on restriction/429
        )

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

        try:
            profile = instaloader.Profile.from_username(loader.context, source_account)
            if profile.is_private and not loader.context.is_logged_in:
                raise AuthenticationError(
                    f"Source account @{source_account} is private. Use an Instagram data export "
                    "instead of unauthenticated scraping."
                )

            count = 0
            for post in profile.get_posts():
                if not post.is_video:
                    continue
                if max_items is not None and count >= max_items:
                    break

                shortcode = post.shortcode
                source_url = f"https://www.instagram.com/p/{shortcode}/"
                caption = post.caption or ""
                published_at = post.date_utc.replace(tzinfo=timezone.utc)
                target_file = staging_dir / f"{shortcode}.mp4"

                if not target_file.exists():
                    video_url = post.video_url
                    if not video_url:
                        result.errors.append(f"No video URL available for post {shortcode}")
                        continue
                    downloaded = loader.download_pic(
                        filename=str(staging_dir / shortcode),
                        url=video_url,
                        mtime=published_at,
                    )
                    if not downloaded and not target_file.exists():
                        # Instaloader may append .mp4 automatically; verify presence
                        candidates = list(staging_dir.glob(f"{shortcode}.*"))
                        mp4_candidates = [c for c in candidates if c.suffix.lower() == ".mp4"]
                        if mp4_candidates:
                            target_file = mp4_candidates[0]
                        else:
                            result.errors.append(f"Failed to download video for {shortcode}")
                            continue

                file_hash = sha256_file(target_file)
                file_size = target_file.stat().st_size
                result.videos.append(
                    AcquiredVideo(
                        source_account=source_account,
                        source_shortcode=shortcode,
                        source_url=source_url,
                        original_caption=caption,
                        original_published_at=published_at,
                        local_media_path=target_file,
                        media_sha256=file_hash,
                        media_size=file_size,
                        video_duration=getattr(post, "video_duration", None),
                        metadata={
                            "import_method": "instaloader",
                            "typename": getattr(post, "typename", None),
                            "is_video": True,
                            "video_view_count": getattr(post, "video_view_count", None),
                        },
                    )
                )
                count += 1

                if self.settings.instaloader_request_delay_seconds > 0:
                    time.sleep(self.settings.instaloader_request_delay_seconds)

        except (
            AccountRestrictionError,
            AuthenticationError,
            RateLimitError,
            SecurityChallengeError,
        ):
            raise
        except Exception as exc:
            self._classify_and_raise(exc)

        return result

    @staticmethod
    def _classify_and_raise(exc: Exception) -> None:
        """Map Instaloader errors into structured restriction/auth/network exceptions."""
        name = type(exc).__name__
        msg = str(exc)
        low = msg.lower()

        if "TooManyRequests" in name or "429" in low or "rate limit" in low or "please wait" in low:
            raise RateLimitError(
                "Instagram rate-limited content acquisition. Acquisition suspended; "
                "use an official Instagram data export or wait before retrying."
            ) from exc
        if "Checkpoint" in name or "challenge" in low or "checkpoint" in low:
            raise SecurityChallengeError(
                "Instagram requested a security checkpoint during acquisition. "
                "Acquisition suspended for manual administrator review."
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
                "Instagram restricted unauthenticated/session access during acquisition. "
                "Acquisition suspended; prefer official Instagram data export."
            ) from exc
        if "ConnectionException" in name or "timeout" in low or "connection" in low:
            raise NetworkFailureError(f"Transient network failure during acquisition: {msg}") from exc
        raise AccountRestrictionError(f"Instagram acquisition blocked ({name}): {msg}") from exc
