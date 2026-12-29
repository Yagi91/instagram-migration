"""Tests for queue ordering, SQLite WAL persistence, concurrency lock, and crash recovery."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.exceptions import ConcurrentExecutionError
from app.database.session import DatabaseManager
from app.models.migration import MigrationRecord, MigrationStatus
from app.services.migration_engine import MigrationEngine


def _seed_three_records(engine: MigrationEngine, sample_video_factory) -> list[int]:
    ids: list[int] = []
    specs = [
        ("OLDEST_1", datetime(2023, 1, 10, tzinfo=timezone.utc), "blue", 400),
        ("MIDDLE_2", datetime(2024, 6, 15, tzinfo=timezone.utc), "green", 500),
        ("NEWEST_3", datetime(2025, 12, 20, tzinfo=timezone.utc), "red", 600),
    ]
    with engine.db.session_scope() as session:
        for code, dt, color, freq in specs:
            vp = sample_video_factory(f"{code}.mp4", color=color, freq=freq)
            rec, created = engine.queue.add_record_if_unique(
                session,
                source_account="old_creator",
                source_shortcode=code,
                source_url=f"https://www.instagram.com/reel/{code}/",
                original_caption=f"Caption for {code}",
                original_published_at=dt,
                local_media_path=str(vp),
                media_sha256=f"hash_{code}".ljust(64, "0"),
                media_size=vp.stat().st_size,
            )
            assert created and rec is not None
            ids.append(rec.id)
    return ids


def test_queue_ordering_oldest_newest_and_manual(engine: MigrationEngine, sample_video_factory):
    ids = _seed_three_records(engine, sample_video_factory)

    # Default: oldest_first
    with engine.db.session_scope() as session:
        nxt = engine.queue.select_next_eligible(session)
        assert nxt is not None and nxt.source_shortcode == "OLDEST_1"

    # Switch to newest_first
    engine.update_schedule(migration_ordering="newest_first")
    with engine.db.session_scope() as session:
        nxt = engine.queue.select_next_eligible(session)
        assert nxt is not None and nxt.source_shortcode == "NEWEST_3"

    # Switch to manual ordering and prioritize MIDDLE_2 as #1
    engine.update_schedule(migration_ordering="manual")
    engine.update_manual_order(ids[1], 1)
    engine.update_manual_order(ids[2], 2)
    engine.update_manual_order(ids[0], 3)
    with engine.db.session_scope() as session:
        nxt = engine.queue.select_next_eligible(session)
        assert nxt is not None and nxt.source_shortcode == "MIDDLE_2"


def test_sqlite_wal_mode_and_persistence_across_restarts(
    test_settings: Settings,
    sample_video_factory,
):
    db1 = DatabaseManager(test_settings.database_path)
    db1.create_all()
    assert db1.get_journal_mode() == "wal"

    eng1 = MigrationEngine(settings=test_settings, db=db1)
    eng1.initialize()
    ids = _seed_three_records(eng1, sample_video_factory)
    db1.dispose()

    # Simulate container restart with fresh DatabaseManager & MigrationEngine
    db2 = DatabaseManager(test_settings.database_path)
    eng2 = MigrationEngine(settings=test_settings, db=db2)
    eng2.initialize()
    total, recs = eng2.list_records()
    assert total == 3
    assert {r.id for r in recs} == set(ids)
    db2.dispose()


def test_concurrent_execution_prevention(engine: MigrationEngine, sample_video_factory):
    _seed_three_records(engine, sample_video_factory)

    first_id = engine.queue.acquire_job_lock()
    assert first_id is not None

    # Second concurrent caller MUST be blocked with ConcurrentExecutionError
    with pytest.raises(ConcurrentExecutionError):
        engine.queue.acquire_job_lock()

    # Engine.run_next reports "busy" gracefully rather than overlapping
    res = engine.run_next()
    assert res["outcome"] == "busy"

    engine.queue.release_job_lock(first_id)
    # After releasing lock, another claim succeeds
    next_id = engine.queue.acquire_job_lock()
    assert next_id is not None
    engine.queue.release_job_lock(next_id)


def test_crash_recovery_marks_uploading_and_verifying_as_needs_review(
    engine: MigrationEngine,
    sample_video_factory,
):
    ids = _seed_three_records(engine, sample_video_factory)
    # Simulate worker crashing mid-UPLOADING, mid-VERIFYING, and mid-VALIDATING
    engine.queue.transition_status(ids[0], MigrationStatus.UPLOADING)
    engine.queue.transition_status(ids[1], MigrationStatus.VERIFYING)
    engine.queue.transition_status(ids[2], MigrationStatus.VALIDATING)
    with engine.db.session_scope() as session:
        state = engine.queue.ensure_system_state(session)
        state.active_migration_id = ids[0]

    recovery = engine.queue.recover_after_crash()
    assert recovery["needs_review"] == 2
    assert recovery["requeued"] == 1

    r0 = engine.get_record(ids[0])
    r1 = engine.get_record(ids[1])
    r2 = engine.get_record(ids[2])
    assert r0 is not None and r0.status == MigrationStatus.NEEDS_REVIEW.value
    assert r1 is not None and r1.status == MigrationStatus.NEEDS_REVIEW.value
    assert r2 is not None and r2.status == MigrationStatus.DOWNLOADED.value

    # Stale active lock must be cleared
    stats = engine.get_statistics()
    assert stats["active_migration_id"] is None
