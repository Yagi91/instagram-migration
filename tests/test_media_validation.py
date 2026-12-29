"""Tests for FFprobe inspection, conditional FFmpeg conversion, invalid media, and caption formatting."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from app.core.config import Settings
from app.core.exceptions import MediaValidationError
from app.services.media_processor import MediaProcessor


def test_compatible_mp4_passes_without_reencoding(test_settings: Settings, sample_video_factory):
    processor = MediaProcessor(test_settings)
    video = sample_video_factory("good.mp4", duration=5.0, vcodec="libx264", acodec="aac")

    ready_path, info, was_converted = processor.validate_and_prepare(video)
    assert was_converted is False
    assert ready_path == video
    assert info.compatible_for_publishing is True
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.has_audio is True
    assert info.duration >= 4.5
    assert info.width == 360 and info.height == 640


def test_incompatible_mkv_vp9_is_converted_preserving_dimensions(
    test_settings: Settings,
    tmp_path: Path,
):
    # Create an incompatible MKV video using MPEG-4 Part 2 + MP3 audio
    bad_video = tmp_path / "incompatible.mkv"
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=purple:s=360x640:d=4:r=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=4:sample_rate=44100",
        "-c:v",
        "mpeg4",
        "-c:a",
        "libmp3lame",
        "-shortest",
        str(bad_video),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

    processor = MediaProcessor(test_settings)
    pre_info = processor.probe(bad_video)
    assert pre_info.compatible_for_publishing is False

    ready_path, post_info, was_converted = processor.validate_and_prepare(bad_video)
    assert was_converted is True
    assert ready_path.suffix == ".mp4"
    assert ready_path.is_file()
    assert post_info.compatible_for_publishing is True
    assert post_info.video_codec == "h264"
    assert post_info.audio_codec == "aac"
    assert post_info.width == 360 and post_info.height == 640


def test_corrupt_and_too_short_videos_raise_media_validation_error(
    test_settings: Settings,
    tmp_path: Path,
    sample_video_factory,
):
    processor = MediaProcessor(test_settings)

    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"not-a-valid-video-file")
    with pytest.raises(MediaValidationError):
        processor.validate_and_prepare(corrupt)

    too_short = sample_video_factory("short.mp4", duration=1.0)
    with pytest.raises(MediaValidationError, match="minimum"):
        processor.validate_and_prepare(too_short)


def test_caption_unchanged_by_default_and_optional_transform(test_settings: Settings):
    processor = MediaProcessor(test_settings)
    raw = "Original caption with #tag1 and #tag2"
    assert processor.format_caption(raw) == raw

    custom_settings = test_settings.model_copy(
        update={
            "caption_transform_enabled": True,
            "caption_strip_hashtags": True,
            "caption_prefix": "[Archived] ",
            "caption_suffix": " — end",
        }
    )
    custom_proc = MediaProcessor(custom_settings)
    assert custom_proc.format_caption(raw) == "[Archived] Original caption with and — end"
