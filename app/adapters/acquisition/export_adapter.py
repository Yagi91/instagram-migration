"""Method A: Official Instagram account information export importer (ZIP & folders)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Optional
import zipfile

from app.adapters.acquisition.base import AcquiredVideo, AcquisitionAdapter, AcquisitionResult

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
METADATA_FILE_PATTERNS = (
    "posts_*.json",
    "reels.json",
    "reels_*.json",
    "igtv_videos.json",
    "media.json",
)
SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")


def decode_meta_string(value: str) -> str:
    """Fix Meta JSON export UTF-8 mojibake (UTF-8 bytes stored as Latin-1 code points)."""
    if not value:
        return ""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file using streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_timestamp(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and raw > 0:
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.isdigit():
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _extract_shortcode(item: dict[str, Any], rel_uri: str, file_hash: str) -> str:
    """Derive a stable shortcode/post identifier from export metadata or content hash."""
    for key in ("shortcode", "code", "post_id", "id"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:120]

    for url_key in ("permalink", "url", "source_url", "href"):
        url = item.get(url_key)
        if isinstance(url, str):
            match = SHORTCODE_RE.search(url)
            if match:
                return match.group(1)

    # Check nested media_metadata
    stem = Path(rel_uri).stem
    if stem and len(stem) >= 6:
        # Combine stem with short hash suffix to guarantee uniqueness across re-exports
        return f"exp_{re.sub(r'[^A-Za-z0-9_-]', '_', stem)[:40]}_{file_hash[:10]}"
    return f"exp_{file_hash[:16]}"


class InstagramExportAdapter(AcquisitionAdapter):
    """Imports eligible video posts & Reels from official Instagram account data exports.

    Supports both ZIP archives and extracted folders. Preserves the original archive
    without modifying or deleting it, and copies eligible videos into staging_dir.
    """

    name = "export"

    def acquire(
        self,
        *,
        source_account: str,
        staging_dir: Path,
        source_path: Optional[Path] = None,
        max_items: Optional[int] = None,
    ) -> AcquisitionResult:
        result = AcquisitionResult()
        if source_path is None or not source_path.exists():
            result.errors.append(f"Export source path does not exist: {source_path}")
            return result

        staging_dir.mkdir(parents=True, exist_ok=True)
        temp_extract_dir: Optional[tempfile.TemporaryDirectory[str]] = None

        try:
            if source_path.is_file() and source_path.suffix.lower() == ".zip":
                temp_extract_dir = tempfile.TemporaryDirectory(prefix="ig_export_")
                root_dir = Path(temp_extract_dir.name)
                self._safe_extract_zip(source_path, root_dir)
            elif source_path.is_dir():
                root_dir = source_path
            else:
                result.errors.append(
                    f"Unsupported export source (expected .zip archive or folder): {source_path}"
                )
                return result

            # 1. Discover metadata JSON entries from official Instagram export layout
            metadata_entries = self._collect_metadata_entries(root_dir)
            seen_files: set[Path] = set()

            for entry in metadata_entries:
                if max_items is not None and len(result.videos) >= max_items:
                    break
                uri = entry.get("uri", "")
                if not uri:
                    continue
                resolved = self._resolve_media_path(root_dir, uri)
                if resolved is None or not resolved.is_file():
                    result.errors.append(f"Referenced media file not found in export: {uri}")
                    continue
                if resolved.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if resolved in seen_files:
                    continue
                seen_files.add(resolved)

                acquired = self._stage_video(
                    source_file=resolved,
                    source_account=source_account,
                    staging_dir=staging_dir,
                    caption=entry.get("caption", ""),
                    published_at=entry.get("published_at"),
                    raw_item=entry.get("raw", {}),
                    rel_uri=uri,
                )
                result.videos.append(acquired)

            # 2. Fallback: scan unindexed video files (e.g., plain exported folder or partial archive)
            for candidate in sorted(root_dir.rglob("*")):
                if max_items is not None and len(result.videos) >= max_items:
                    break
                if not candidate.is_file():
                    continue
                if candidate.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if candidate in seen_files:
                    continue
                seen_files.add(candidate)

                # Look for optional sidecar .txt caption file next to video
                caption = ""
                sidecar_txt = candidate.with_suffix(".txt")
                if sidecar_txt.is_file():
                    try:
                        caption = sidecar_txt.read_text(encoding="utf-8").strip()
                    except OSError:
                        caption = ""

                mtime = datetime.fromtimestamp(candidate.stat().st_mtime, tz=timezone.utc)
                rel_uri = str(candidate.relative_to(root_dir))
                acquired = self._stage_video(
                    source_file=candidate,
                    source_account=source_account,
                    staging_dir=staging_dir,
                    caption=caption,
                    published_at=mtime,
                    raw_item={},
                    rel_uri=rel_uri,
                )
                result.videos.append(acquired)

        except zipfile.BadZipFile as exc:
            result.errors.append(f"Corrupt or invalid ZIP archive: {exc}")
        except Exception as exc:
            logger.exception("Error while importing Instagram export")
            result.errors.append(f"Import failed: {exc}")
        finally:
            if temp_extract_dir is not None:
                temp_extract_dir.cleanup()

        return result

    @staticmethod
    def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
        """Extract ZIP archive while preventing zip-slip path traversal."""
        dest_resolved = dest_dir.resolve()
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                target = (dest_dir / member.filename).resolve()
                if not str(target).startswith(str(dest_resolved)):
                    raise ValueError(f"Unsafe path in ZIP archive: {member.filename}")
                zf.extract(member, dest_dir)

    def _collect_metadata_entries(self, root_dir: Path) -> list[dict[str, Any]]:
        """Parse official Meta/Instagram JSON export files for videos, captions, and dates."""
        entries: list[dict[str, Any]] = []
        json_files: list[Path] = []
        for pattern in METADATA_FILE_PATTERNS:
            json_files.extend(sorted(root_dir.rglob(pattern)))

        # Deduplicate paths while keeping deterministic order
        unique_json_files = list(dict.fromkeys(json_files))
        for json_path in unique_json_files:
            try:
                raw = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Skipping unreadable export metadata file %s: %s", json_path, exc)
                continue
            entries.extend(self._extract_entries_from_json(raw))

        return entries

    def _extract_entries_from_json(self, data: Any) -> list[dict[str, Any]]:
        """Normalize multiple official Instagram export JSON structures into flat records."""
        parsed: list[dict[str, Any]] = []

        # Case 1: posts_1.json -> list of posts, each having {"media": [...], "title": ..., "creation_timestamp": ...}
        if isinstance(data, list):
            for post in data:
                if not isinstance(post, dict):
                    continue
                post_title = decode_meta_string(str(post.get("title") or ""))
                post_ts = _parse_timestamp(post.get("creation_timestamp"))
                media_list = post.get("media")
                if isinstance(media_list, list):
                    for media_item in media_list:
                        if not isinstance(media_item, dict):
                            continue
                        uri = str(media_item.get("uri") or "")
                        if not uri:
                            continue
                        item_title = decode_meta_string(str(media_item.get("title") or ""))
                        caption = item_title or post_title
                        ts = _parse_timestamp(media_item.get("creation_timestamp")) or post_ts
                        merged = {**post, **media_item}
                        parsed.append(
                            {"uri": uri, "caption": caption, "published_at": ts, "raw": merged}
                        )
                elif "uri" in post:
                    parsed.append(
                        {
                            "uri": str(post["uri"]),
                            "caption": post_title,
                            "published_at": post_ts,
                            "raw": post,
                        }
                    )
            return parsed

        # Case 2: reels.json / igtv_videos.json / media.json -> dict with top-level keys
        if isinstance(data, dict):
            # reels.json: {"ig_reels_media": [{"media": [{"uri": ..., "title": ..., "creation_timestamp": ...}]}]}
            for key in (
                "ig_reels_media",
                "ig_igtv_media",
                "ig_posts_media",
                "videos",
                "reels",
                "posts",
            ):
                section = data.get(key)
                if isinstance(section, list):
                    for item in section:
                        if not isinstance(item, dict):
                            continue
                        if isinstance(item.get("media"), list):
                            parsed.extend(self._extract_entries_from_json([item]))
                        elif "uri" in item or "path" in item:
                            uri = str(item.get("uri") or item.get("path") or "")
                            caption = decode_meta_string(
                                str(item.get("title") or item.get("caption") or "")
                            )
                            ts = _parse_timestamp(
                                item.get("creation_timestamp") or item.get("taken_at")
                            )
                            parsed.append(
                                {"uri": uri, "caption": caption, "published_at": ts, "raw": item}
                            )
        return parsed

    @staticmethod
    def _resolve_media_path(root_dir: Path, uri: str) -> Optional[Path]:
        """Resolve an export-relative media URI inside the extracted archive root."""
        clean = uri.lstrip("/").replace("\\", "/")
        direct = root_dir / clean
        if direct.is_file():
            return direct
        # Sometimes ZIP archives wrap contents inside a single top-level folder
        for child in root_dir.iterdir():
            if child.is_dir():
                nested = child / clean
                if nested.is_file():
                    return nested
        # Fallback match by basename if unique
        name = Path(clean).name
        matches = list(root_dir.rglob(name))
        if len(matches) == 1 and matches[0].is_file():
            return matches[0]
        return None

    @staticmethod
    def _stage_video(
        *,
        source_file: Path,
        source_account: str,
        staging_dir: Path,
        caption: str,
        published_at: Optional[datetime],
        raw_item: dict[str, Any],
        rel_uri: str,
    ) -> AcquiredVideo:
        file_hash = sha256_file(source_file)
        file_size = source_file.stat().st_size
        shortcode = _extract_shortcode(raw_item, rel_uri, file_hash)
        ext = source_file.suffix.lower() or ".mp4"
        dest_filename = f"{shortcode}_{file_hash[:12]}{ext}"
        dest_path = staging_dir / dest_filename
        if not dest_path.exists():
            shutil.copy2(source_file, dest_path)

        source_url = (
            raw_item.get("permalink")
            or raw_item.get("source_url")
            or (
                f"https://www.instagram.com/p/{shortcode}/"
                if not shortcode.startswith("exp_")
                else None
            )
        )
        return AcquiredVideo(
            source_account=source_account,
            source_shortcode=shortcode,
            source_url=source_url,
            original_caption=caption,
            original_published_at=published_at,
            local_media_path=dest_path,
            media_sha256=file_hash,
            media_size=file_size,
            metadata={"import_method": "export", "export_uri": rel_uri},
        )
