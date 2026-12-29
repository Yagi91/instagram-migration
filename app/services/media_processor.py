"""FFprobe video inspection, conditional FFmpeg conversion, and optional caption formatting."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Optional

from app.core.config import Settings
from app.core.exceptions import MediaValidationError

logger = logging.getLogger(__name__)

# Instagram Reels / Content Publishing API video specification limits
MAX_FILE_SIZE_BYTES = 1024 * 1024 * 1024  # 1 GB
MIN_DURATION_SECONDS = 3.0
MAX_DURATION_SECONDS = 900.0  # 15 minutes
MAX_FRAME_RATE = 60.0
COMPATIBLE_CONTAINERS = {"mp4", "mov", "quicktime"}
COMPATIBLE_VIDEO_CODECS = {"h264", "hevc"}
COMPATIBLE_AUDIO_CODECS = {"aac"}
HASHTAG_RE = re.compile(r"(?<!\w)#[\w]+")


@dataclass(slots=True)
class VideoProbeInfo:
    """Detailed media inspection result produced by FFprobe."""

    format_name: str
    container_compatible: bool
    file_size: int
    duration: float
    width: int
    height: int
    aspect_ratio: float
    video_codec: str
    pixel_format: Optional[str]
    frame_rate: float
    has_audio: bool
    audio_codec: Optional[str]
    audio_sample_rate: Optional[int]
    audio_channels: Optional[int]
    compatible_for_publishing: bool
    incompatibility_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_fps(raw_rate: Optional[str]) -> float:
    if not raw_rate or raw_rate in ("0/0", "N/A"):
        return 0.0
    if "/" in raw_rate:
        num, den = raw_rate.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(raw_rate), 3)
    except ValueError:
        return 0.0


class MediaProcessor:
    """Validates videos via FFprobe and conditionally converts only when incompatible."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @staticmethod
    def is_ffmpeg_available() -> bool:
        return shutil.which("ffmpeg") is not None

    @staticmethod
    def is_ffprobe_available() -> bool:
        return shutil.which("ffprobe") is not None

    def probe(self, video_path: Path, publishing_provider: Optional[str] = None) -> VideoProbeInfo:
        """Inspect a video file with FFprobe and evaluate publishing compatibility."""
        if not video_path.is_file():
            raise MediaValidationError(f"Video file does not exist: {video_path}")

        file_size = video_path.stat().st_size
        if file_size == 0:
            raise MediaValidationError(f"Video file is empty (0 bytes): {video_path.name}")

        if not self.is_ffprobe_available():
            raise MediaValidationError("ffprobe binary is not available on PATH.")

        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired as exc:
            raise MediaValidationError(f"ffprobe timed out inspecting {video_path.name}") from exc

        if proc.returncode != 0:
            raise MediaValidationError(
                f"Corrupt or unreadable video file ({video_path.name}): {proc.stderr.strip()[:300]}"
            )

        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise MediaValidationError(f"Invalid ffprobe JSON output for {video_path.name}") from exc

        fmt = data.get("format") or {}
        streams = data.get("streams") or []

        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

        if video_stream is None:
            raise MediaValidationError(f"No video stream found in file: {video_path.name}")

        width = int(video_stream.get("width") or 0)
        height = int(video_stream.get("height") or 0)
        if width <= 0 or height <= 0:
            raise MediaValidationError(f"Invalid video dimensions ({width}x{height}) in {video_path.name}")

        duration_raw = fmt.get("duration") or video_stream.get("duration") or 0
        try:
            duration = round(float(duration_raw), 3)
        except (TypeError, ValueError):
            duration = 0.0

        if duration <= 0:
            raise MediaValidationError(f"Invalid or zero duration for {video_path.name}")

        format_name = str(fmt.get("format_name") or "").lower()
        format_tokens = {t.strip() for t in format_name.split(",") if t.strip()}
        container_ok = bool(format_tokens & COMPATIBLE_CONTAINERS) and video_path.suffix.lower() in {
            ".mp4",
            ".mov",
        }

        video_codec = str(video_stream.get("codec_name") or "").lower()
        pixel_format = video_stream.get("pix_fmt")
        frame_rate = _parse_fps(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate"))
        aspect_ratio = round(width / height, 4)

        has_audio = audio_stream is not None
        audio_codec = str(audio_stream.get("codec_name") or "").lower() if audio_stream else None
        audio_sample_rate = (
            int(audio_stream["sample_rate"])
            if audio_stream and str(audio_stream.get("sample_rate", "")).isdigit()
            else None
        )
        audio_channels = (
            int(audio_stream["channels"])
            if audio_stream and audio_stream.get("channels") is not None
            else None
        )

        reasons: list[str] = []
        if file_size > MAX_FILE_SIZE_BYTES:
            reasons.append(f"file_size_exceeds_limit ({file_size} > {MAX_FILE_SIZE_BYTES})")
        if duration < MIN_DURATION_SECONDS:
            reasons.append(f"duration_too_short ({duration:.2f}s < {MIN_DURATION_SECONDS}s)")
        if duration > MAX_DURATION_SECONDS:
            reasons.append(f"duration_too_long ({duration:.2f}s > {MAX_DURATION_SECONDS}s)")
        if not container_ok:
            reasons.append(f"incompatible_container ({format_name}, ext={video_path.suffix})")
        if video_codec not in COMPATIBLE_VIDEO_CODECS:
            reasons.append(f"incompatible_video_codec ({video_codec})")
        if pixel_format and pixel_format not in ("yuv420p", "yuvj420p"):
            reasons.append(f"incompatible_pixel_format ({pixel_format})")
        if frame_rate > MAX_FRAME_RATE:
            reasons.append(f"frame_rate_exceeds_60fps ({frame_rate})")
        if has_audio and audio_codec not in COMPATIBLE_AUDIO_CODECS:
            reasons.append(f"incompatible_audio_codec ({audio_codec})")
        if has_audio and audio_sample_rate and audio_sample_rate > 48000:
            reasons.append(f"audio_sample_rate_exceeds_48khz ({audio_sample_rate})")
        if has_audio and audio_channels and audio_channels > 2:
            reasons.append(f"audio_channels_exceed_stereo ({audio_channels})")

        # Provider-specific note: manual provider is lenient about minor metadata
        # but we still enforce hard Instagram playback limits (duration & file size).
        provider = publishing_provider or self.settings.publishing_provider
        _ = provider  # Kept explicit for future provider-specific profiles

        return VideoProbeInfo(
            format_name=format_name,
            container_compatible=container_ok,
            file_size=file_size,
            duration=duration,
            width=width,
            height=height,
            aspect_ratio=aspect_ratio,
            video_codec=video_codec,
            pixel_format=pixel_format,
            frame_rate=frame_rate,
            has_audio=has_audio,
            audio_codec=audio_codec,
            audio_sample_rate=audio_sample_rate,
            audio_channels=audio_channels,
            compatible_for_publishing=len(reasons) == 0,
            incompatibility_reasons=reasons,
        )

    def validate_and_prepare(
        self,
        video_path: Path,
        *,
        publishing_provider: Optional[str] = None,
    ) -> tuple[Path, VideoProbeInfo, bool]:
        """Inspect video and convert ONLY if incompatible (preserving original quality).

        Returns:
            (ready_media_path, probe_info, was_converted)
        """
        info = self.probe(video_path, publishing_provider=publishing_provider)

        # Hard unrecoverable constraints that conversion cannot fix without altering content
        if info.duration < MIN_DURATION_SECONDS:
            raise MediaValidationError(
                f"Video duration ({info.duration:.2f}s) is below Instagram's {MIN_DURATION_SECONDS}s minimum."
            )
        if info.duration > MAX_DURATION_SECONDS:
            raise MediaValidationError(
                f"Video duration ({info.duration:.2f}s) exceeds Instagram's {MAX_DURATION_SECONDS}s maximum."
            )
        if info.file_size > MAX_FILE_SIZE_BYTES:
            raise MediaValidationError(
                f"Video size ({info.file_size} bytes) exceeds Instagram's 1 GB limit."
            )

        if info.compatible_for_publishing:
            # Already compatible: NEVER unnecessarily re-encode, crop, or watermark
            return video_path, info, False

        # Needs container/codec conversion to compatible MP4 (H.264 + AAC, original dimensions)
        converted = self._convert_to_compatible_mp4(video_path, info)
        new_info = self.probe(converted, publishing_provider=publishing_provider)
        if not new_info.compatible_for_publishing:
            raise MediaValidationError(
                f"Video remained incompatible after conversion: {', '.join(new_info.incompatibility_reasons)}"
            )
        return converted, new_info, True

    def _convert_to_compatible_mp4(self, source_path: Path, info: VideoProbeInfo) -> Path:
        """Convert incompatible container/codecs to H.264/AAC MP4 preserving original quality."""
        if not self.is_ffmpeg_available():
            raise MediaValidationError("ffmpeg binary is not available for required video conversion.")

        self.settings.media_processed_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.settings.media_processed_dir / f"{source_path.stem}_compat.mp4"

        needs_video_reencode = (
            info.video_codec not in COMPATIBLE_VIDEO_CODECS
            or (info.pixel_format not in ("yuv420p", "yuvj420p", None))
            or info.frame_rate > MAX_FRAME_RATE
        )
        needs_audio_reencode = info.has_audio and (
            info.audio_codec not in COMPATIBLE_AUDIO_CODECS
            or (info.audio_sample_rate is not None and info.audio_sample_rate > 48000)
            or (info.audio_channels is not None and info.audio_channels > 2)
        )

        cmd = ["ffmpeg", "-y", "-i", str(source_path)]
        if needs_video_reencode:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
            if info.frame_rate > MAX_FRAME_RATE:
                cmd.extend(["-r", "60"])
        else:
            cmd.extend(["-c:v", "copy"])

        if info.has_audio:
            if needs_audio_reencode:
                cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
            else:
                cmd.extend(["-c:a", "copy"])
        else:
            cmd.append("-an")

        cmd.extend(["-movflags", "+faststart", str(out_path)])

        logger.info("Converting incompatible video %s -> %s", source_path.name, out_path.name)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        except subprocess.TimeoutExpired as exc:
            raise MediaValidationError(f"ffmpeg timed out converting {source_path.name}") from exc

        if proc.returncode != 0 or not out_path.is_file():
            raise MediaValidationError(
                f"ffmpeg conversion failed for {source_path.name}: {proc.stderr.strip()[-300:]}"
            )
        return out_path

    def generate_thumbnail(self, video_path: Path, output_name: str) -> Optional[Path]:
        """Extract a lightweight 320px JPEG thumbnail for mobile dashboard cards."""
        if not video_path.is_file() or not self.is_ffmpeg_available():
            return None
        self.settings.media_thumbnails_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.settings.media_thumbnails_dir / f"{Path(output_name).stem}.jpg"
        if out_path.is_file() and out_path.stat().st_size > 0:
            return out_path

        for seek in ("00:00:01", "00:00:00"):
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                seek,
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=320:-2",
                "-q:v",
                "5",
                str(out_path),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                    return out_path
            except subprocess.TimeoutExpired:
                continue
        return None

    def format_caption(self, caption: str) -> str:
        """Keep caption completely unchanged by default; apply optional transforms only if enabled."""
        if not self.settings.caption_transform_enabled:
            return caption

        result = caption
        if self.settings.caption_strip_hashtags:
            result = HASHTAG_RE.sub("", result)
            result = re.sub(r"[ \t]{2,}", " ", result).strip()
        if self.settings.caption_prefix:
            result = f"{self.settings.caption_prefix}{result}"
        if self.settings.caption_suffix:
            result = f"{result}{self.settings.caption_suffix}"
        if len(result) > self.settings.caption_max_length:
            result = result[: self.settings.caption_max_length]
        return result
