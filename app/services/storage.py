"""Local storage layout, disk monitoring, retention cleanup, and SQLite backup/restore."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import shutil
import sqlite3
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.acquisition.export_adapter import sha256_file
from app.core.config import Settings
from app.core.exceptions import InsufficientDiskSpaceError
from app.models.migration import MigrationRecord, MigrationStatus, utcnow

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DiskUsageInfo:
    total_mb: float
    used_mb: float
    free_mb: float
    threshold_mb: int
    is_low: bool


@dataclass(slots=True)
class CleanupSummary:
    media_files_removed: int = 0
    bytes_freed: int = 0
    log_files_removed: int = 0
    backup_files_removed: int = 0


@dataclass(slots=True)
class BackupInfo:
    backup_path: Path
    size_bytes: int
    sha256: str
    integrity_ok: bool


class StorageService:
    """Manages local /data directories, disk guards, retention policies, and DB backups."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def ensure_directories(self) -> None:
        """Create the required persistent volume directory hierarchy."""
        for directory in (
            self.settings.database_dir,
            self.settings.imports_dir,
            self.settings.media_pending_dir,
            self.settings.media_processed_dir,
            self.settings.media_failed_dir,
            self.settings.media_thumbnails_dir,
            self.settings.credentials_dir,
            self.settings.logs_dir,
            self.settings.backups_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def get_disk_usage(self) -> DiskUsageInfo:
        """Check available disk space on the persistent data volume."""
        self.ensure_directories()
        usage = shutil.disk_usage(self.settings.data_dir)
        total_mb = round(usage.total / (1024 * 1024), 2)
        used_mb = round(usage.used / (1024 * 1024), 2)
        free_mb = round(usage.free / (1024 * 1024), 2)
        is_low = free_mb < self.settings.min_free_disk_space_mb
        return DiskUsageInfo(
            total_mb=total_mb,
            used_mb=used_mb,
            free_mb=free_mb,
            threshold_mb=self.settings.min_free_disk_space_mb,
            is_low=is_low,
        )

    def assert_sufficient_disk_space(self) -> DiskUsageInfo:
        """Raise InsufficientDiskSpaceError if available space is below threshold."""
        info = self.get_disk_usage()
        if info.is_low:
            raise InsufficientDiskSpaceError(
                f"Available disk space ({info.free_mb:.1f} MB) is below minimum threshold "
                f"({info.threshold_mb} MB). Downloading and importing suspended."
            )
        return info

    def move_to_failed(self, media_path: Optional[str]) -> Optional[str]:
        """Move staged media for a permanently failed record into /data/media/failed."""
        if not media_path:
            return None
        src = Path(media_path)
        if not src.is_file():
            return media_path
        self.settings.media_failed_dir.mkdir(parents=True, exist_ok=True)
        dest = self.settings.media_failed_dir / src.name
        if src.resolve() == dest.resolve():
            return str(dest)
        shutil.move(str(src), str(dest))
        return str(dest)

    def run_retention_cleanup(self, session: Session) -> CleanupSummary:
        """Apply retention policies safely.

        Rules enforced:
        - NEVER delete a media file unless record.status == PUBLISHED and published_at
          is older than PUBLISHED_MEDIA_RETENTION_DAYS.
        - Failed migration media is retained until resolved.
        - Original imported archives under /data/imports are retained.
        - Logs older than LOG_RETENTION_DAYS and backups older than BACKUP_RETENTION_DAYS
          are pruned.
        """
        summary = CleanupSummary()
        now = utcnow()
        media_cutoff = now - timedelta(days=self.settings.published_media_retention_days)

        stmt = select(MigrationRecord).where(
            MigrationRecord.status == MigrationStatus.PUBLISHED.value,
            MigrationRecord.published_at.is_not(None),
            MigrationRecord.media_cleaned_at.is_(None),
        )
        records = list(session.scalars(stmt))

        for record in records:
            pub_at = record.published_at
            if pub_at is None:
                continue
            if pub_at.tzinfo is None:
                pub_at = pub_at.replace(tzinfo=timezone.utc)
            if pub_at > media_cutoff:
                continue

            removed_any = False
            for path_str in (record.local_media_path, record.processed_media_path):
                if not path_str:
                    continue
                path = Path(path_str)
                # Safety: only delete files located within managed media_dir, never /data/imports
                try:
                    resolved = path.resolve()
                    managed_root = self.settings.media_dir.resolve()
                    if not str(resolved).startswith(str(managed_root)):
                        continue
                except OSError:
                    continue
                if path.is_file():
                    size = path.stat().st_size
                    path.unlink()
                    summary.media_files_removed += 1
                    summary.bytes_freed += size
                    removed_any = True

            if removed_any or (not record.local_media_path and not record.processed_media_path):
                record.media_cleaned_at = now

        # Prune old rotated log files (never active worker.log)
        log_cutoff = now - timedelta(days=self.settings.log_retention_days)
        if self.settings.logs_dir.is_dir():
            for log_file in self.settings.logs_dir.iterdir():
                if not log_file.is_file() or log_file.name == "worker.log":
                    continue
                mtime = datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc)
                if mtime < log_cutoff:
                    summary.bytes_freed += log_file.stat().st_size
                    log_file.unlink()
                    summary.log_files_removed += 1

        # Prune old backups
        backup_cutoff = now - timedelta(days=self.settings.backup_retention_days)
        if self.settings.backups_dir.is_dir():
            for bk in self.settings.backups_dir.glob("migration_backup_*.sqlite"):
                if not bk.is_file():
                    continue
                mtime = datetime.fromtimestamp(bk.stat().st_mtime, tz=timezone.utc)
                if mtime < backup_cutoff:
                    summary.bytes_freed += bk.stat().st_size
                    bk.unlink()
                    summary.backup_files_removed += 1

        return summary

    def create_sqlite_backup(self, tag: Optional[str] = None) -> BackupInfo:
        """Create a consistent online SQLite backup using SQLite's native backup API."""
        self.ensure_directories()
        src_db = self.settings.database_path
        if not src_db.is_file():
            raise FileNotFoundError(f"SQLite database not found at {src_db}")

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        suffix = f"_{tag}" if tag else ""
        dest_path = self.settings.backups_dir / f"migration_backup_{stamp}{suffix}.sqlite"

        src_conn = sqlite3.connect(str(src_db), timeout=30.0)
        dest_conn = sqlite3.connect(str(dest_path))
        try:
            src_conn.backup(dest_conn)
            dest_conn.commit()
            row = dest_conn.execute("PRAGMA integrity_check;").fetchone()
            integrity_ok = bool(row and str(row[0]).lower() == "ok")
        finally:
            dest_conn.close()
            src_conn.close()

        return BackupInfo(
            backup_path=dest_path,
            size_bytes=dest_path.stat().st_size,
            sha256=sha256_file(dest_path),
            integrity_ok=integrity_ok,
        )

    def restore_sqlite_backup(self, backup_path: Path) -> bool:
        """Safely restore a verified SQLite backup with a pre-restore safety snapshot."""
        if not backup_path.is_file():
            raise FileNotFoundError(f"Backup file does not exist: {backup_path}")

        # Verify integrity of backup before overwriting active database
        check_conn = sqlite3.connect(str(backup_path))
        try:
            row = check_conn.execute("PRAGMA integrity_check;").fetchone()
            if not row or str(row[0]).lower() != "ok":
                raise ValueError(f"Backup failed SQLite integrity_check: {row}")
        finally:
            check_conn.close()

        # Take pre-restore snapshot if current database exists
        if self.settings.database_path.is_file():
            self.create_sqlite_backup(tag="pre_restore")

        # Restore using SQLite backup API into the live path (WAL-safe)
        src_conn = sqlite3.connect(str(backup_path))
        dst_conn = sqlite3.connect(str(self.settings.database_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            row = dst_conn.execute("PRAGMA integrity_check;").fetchone()
            return bool(row and str(row[0]).lower() == "ok")
        finally:
            dst_conn.close()
            src_conn.close()
