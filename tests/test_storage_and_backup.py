"""Tests for media retention cleanup, disk space guards, and SQLite backup & restoration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess

import pytest

from app.core.exceptions import InsufficientDiskSpaceError
from app.models.migration import MigrationStatus
from app.services.migration_engine import MigrationEngine


def test_storage_cleanup_respects_retention_and_never_deletes_unpublished(
    engine: MigrationEngine,
    sample_video_factory,
):
    now = datetime.now(timezone.utc)
    engine.storage.ensure_directories()

    # 1. Old PUBLISHED record (10 days ago > 7 day retention) -> media SHOULD be deleted
    old_pub_file = engine.settings.media_pending_dir / "old_pub.mp4"
    old_pub_file.write_bytes(sample_video_factory("s1.mp4").read_bytes())

    # 2. Recent PUBLISHED record (2 days ago < 7 day retention) -> media MUST be retained
    recent_pub_file = engine.settings.media_pending_dir / "recent_pub.mp4"
    recent_pub_file.write_bytes(sample_video_factory("s2.mp4").read_bytes())

    # 3. FAILED record (20 days old) -> media MUST be retained until resolved
    failed_file = engine.settings.media_failed_dir / "failed_vid.mp4"
    failed_file.write_bytes(sample_video_factory("s3.mp4").read_bytes())

    # 4. DOWNLOADED / unpublished record -> media MUST NEVER be deleted
    pending_file = engine.settings.media_pending_dir / "pending_vid.mp4"
    pending_file.write_bytes(sample_video_factory("s4.mp4").read_bytes())

    # 5. Original import archive in /data/imports -> MUST NEVER be deleted
    orig_archive = engine.settings.imports_dir / "original_export.zip"
    orig_archive.write_bytes(b"zip-archive-bytes")

    with engine.db.session_scope() as session:
        r_old, _ = engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="OLD_PUB",
            source_url=None,
            original_caption="",
            original_published_at=now - timedelta(days=30),
            local_media_path=str(old_pub_file),
            media_sha256="1" * 64,
            media_size=old_pub_file.stat().st_size,
            initial_status=MigrationStatus.PUBLISHED,
        )
        r_old.published_at = now - timedelta(days=10)

        r_recent, _ = engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="RECENT_PUB",
            source_url=None,
            original_caption="",
            original_published_at=now - timedelta(days=5),
            local_media_path=str(recent_pub_file),
            media_sha256="2" * 64,
            media_size=recent_pub_file.stat().st_size,
            initial_status=MigrationStatus.PUBLISHED,
        )
        r_recent.published_at = now - timedelta(days=2)

        engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="FAILED_OLD",
            source_url=None,
            original_caption="",
            original_published_at=now - timedelta(days=20),
            local_media_path=str(failed_file),
            media_sha256="3" * 64,
            media_size=failed_file.stat().st_size,
            initial_status=MigrationStatus.FAILED,
        )

        engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="PENDING_KEEP",
            source_url=None,
            original_caption="",
            original_published_at=now - timedelta(days=1),
            local_media_path=str(pending_file),
            media_sha256="4" * 64,
            media_size=pending_file.stat().st_size,
            initial_status=MigrationStatus.DOWNLOADED,
        )

    summary = engine.run_cleanup()
    assert summary.media_files_removed == 1
    assert not old_pub_file.exists()
    assert recent_pub_file.exists()
    assert failed_file.exists()
    assert pending_file.exists()
    assert orig_archive.exists()


def test_low_disk_space_suspends_import_and_notifies_telegram(
    engine: MigrationEngine,
    monkeypatch,
    tmp_path: Path,
):
    # Simulate only 10 MB free when threshold is 64 MB
    fake_usage = shutil._ntuple_diskusage(
        total=10 * 1024 * 1024 * 1024,
        used=10 * 1024 * 1024 * 1024 - 10 * 1024 * 1024,
        free=10 * 1024 * 1024,
    )
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: fake_usage)

    with pytest.raises(InsufficientDiskSpaceError):
        engine.import_content(method="export", source_path=str(tmp_path))

    assert any("Low VPS Disk Space" in m["text"] for m in engine.notifier.messages)


def test_sqlite_backup_and_restore_roundtrip_and_scripts(
    engine: MigrationEngine,
    tmp_path: Path,
):
    # Insert initial record and create verified backup
    with engine.db.session_scope() as session:
        engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="BEFORE_BACKUP",
            source_url=None,
            original_caption="Preserved in backup",
            original_published_at=datetime.now(timezone.utc),
            local_media_path=None,
            media_sha256="a" * 64,
            media_size=1234,
        )

    bk = engine.run_backup()
    assert bk.integrity_ok is True
    assert bk.backup_path.is_file()
    assert bk.size_bytes > 0

    # Mutate database after backup
    with engine.db.session_scope() as session:
        engine.queue.add_record_if_unique(
            session,
            source_account="old_creator",
            source_shortcode="AFTER_BACKUP",
            source_url=None,
            original_caption="Should vanish after restore",
            original_published_at=datetime.now(timezone.utc),
            local_media_path=None,
            media_sha256="b" * 64,
            media_size=5678,
        )
    assert engine.list_records()[0] == 2

    # Restore backup and verify original state returns cleanly
    ok = engine.storage.restore_sqlite_backup(bk.backup_path)
    assert ok is True
    total, recs = engine.list_records()
    assert total == 1
    assert recs[0].source_shortcode == "BEFORE_BACKUP"

    # Corrupt backup must be rejected
    corrupt_bk = tmp_path / "corrupt.sqlite"
    corrupt_bk.write_bytes(b"corrupt-sqlite-content")
    with pytest.raises(Exception):
        engine.storage.restore_sqlite_backup(corrupt_bk)

    # Also test shell scripts backup_db.sh & restore_db.sh directly
    repo_root = Path(__file__).resolve().parent.parent
    env = {"DATA_DIR": str(engine.settings.data_dir), "PATH": "/usr/local/bin:/usr/bin:/bin"}
    p_bk = subprocess.run(
        ["sh", str(repo_root / "scripts" / "backup_db.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_bk.returncode == 0, p_bk.stderr
    assert "Backup created and verified:" in p_bk.stdout
