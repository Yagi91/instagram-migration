"""Tests for Method A Instagram export import (ZIP & folders), caption fidelity, and deduplication."""

from __future__ import annotations

import json
from pathlib import Path
import zipfile

from app.adapters.acquisition.export_adapter import decode_meta_string
from app.services.migration_engine import MigrationEngine


def _encode_meta_mojibake(text: str) -> str:
    """Simulate Meta's JSON export Latin-1-encoded UTF-8 string representation."""
    return text.encode("utf-8").decode("latin-1")


def test_decode_meta_mojibake_preserves_emojis_and_accents():
    original = "Bonjour Douala! Nouvelle vidéo 🎬🔥 #Cameroun"
    mojibake = _encode_meta_mojibake(original)
    assert mojibake != original
    assert decode_meta_string(mojibake) == original


def test_import_zip_export_preserves_captions_and_prevents_duplicates(
    engine: MigrationEngine,
    tmp_path: Path,
    sample_video_factory,
):
    vid1 = sample_video_factory("clip1.mp4", color="blue", freq=440)
    vid2 = sample_video_factory("clip2.mp4", color="red", freq=660)

    caption1 = "First reel from Douala 🎥✨ #vibes"
    caption2 = "Second reel — café & sunset 🌅"

    posts_json = [
        {
            "media": [
                {
                    "uri": "media/reels/clip1.mp4",
                    "creation_timestamp": 1700000000,
                    "title": _encode_meta_mojibake(caption1),
                    "permalink": "https://www.instagram.com/reel/CODE_ONE_111/",
                }
            ]
        },
        {
            "media": [
                {
                    "uri": "media/reels/clip2.mp4",
                    "creation_timestamp": 1710000000,
                    "title": _encode_meta_mojibake(caption2),
                    "permalink": "https://www.instagram.com/reel/CODE_TWO_222/",
                }
            ]
        },
        {
            # Photo entry must be ignored (videos only)
            "media": [
                {
                    "uri": "media/posts/photo1.jpg",
                    "creation_timestamp": 1715000000,
                    "title": "A photo",
                }
            ]
        },
    ]

    zip_path = tmp_path / "instagram_export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("your_instagram_activity/media/posts_1.json", json.dumps(posts_json))
        zf.write(vid1, "media/reels/clip1.mp4")
        zf.write(vid2, "media/reels/clip2.mp4")
        zf.writestr("media/posts/photo1.jpg", b"fake-jpeg-bytes")

    # First import adds both videos
    res1 = engine.import_content(method="export", source_path=str(zip_path))
    assert res1["discovered"] == 2
    assert res1["added"] == 2
    assert res1["duplicates_skipped"] == 0

    total, records = engine.list_records()
    assert total == 2
    by_code = {r.source_shortcode: r for r in records}
    assert "CODE_ONE_111" in by_code
    assert "CODE_TWO_222" in by_code
    assert by_code["CODE_ONE_111"].original_caption == caption1
    assert by_code["CODE_TWO_222"].original_caption == caption2
    assert by_code["CODE_ONE_111"].media_sha256 is not None
    assert by_code["CODE_ONE_111"].source_url == "https://www.instagram.com/reel/CODE_ONE_111/"

    # Re-importing the same ZIP skips all duplicates cleanly
    res2 = engine.import_content(method="export", source_path=str(zip_path))
    assert res2["discovered"] == 2
    assert res2["added"] == 0
    assert res2["duplicates_skipped"] == 2

    # Importing a different shortcode with IDENTICAL binary bytes also deduplicates via SHA-256
    dup_folder = tmp_path / "dup_folder"
    dup_folder.mkdir()
    (dup_folder / "same_bytes.mp4").write_bytes(vid1.read_bytes())
    res3 = engine.import_content(method="export", source_path=str(dup_folder))
    assert res3["added"] == 0
    assert res3["duplicates_skipped"] == 1


def test_import_extracted_folder_with_reels_json_and_sidecar_txt(
    engine: MigrationEngine,
    tmp_path: Path,
    sample_video_factory,
):
    export_dir = tmp_path / "extracted_export"
    reels_dir = export_dir / "media" / "reels"
    reels_dir.mkdir(parents=True)
    meta_dir = export_dir / "your_instagram_activity" / "media"
    meta_dir.mkdir(parents=True)

    v1 = sample_video_factory("r1.mp4", color="green", freq=500)
    v2 = sample_video_factory("r2.mp4", color="yellow", freq=700)
    (reels_dir / "r1.mp4").write_bytes(v1.read_bytes())
    (reels_dir / "r2.mp4").write_bytes(v2.read_bytes())
    (reels_dir / "r2.txt").write_text("Sidecar caption for unindexed video", encoding="utf-8")

    reels_json = {
        "ig_reels_media": [
            {
                "media": [
                    {
                        "uri": "media/reels/r1.mp4",
                        "creation_timestamp": 1720000000,
                        "title": "Indexed Reel Caption",
                        "shortcode": "REEL_IDX_001",
                    }
                ]
            }
        ]
    }
    (meta_dir / "reels.json").write_text(json.dumps(reels_json), encoding="utf-8")

    res = engine.import_content(method="export", source_path=str(export_dir))
    assert res["added"] == 2
    _, records = engine.list_records()
    captions = {r.original_caption for r in records}
    assert "Indexed Reel Caption" in captions
    assert "Sidecar caption for unindexed video" in captions
