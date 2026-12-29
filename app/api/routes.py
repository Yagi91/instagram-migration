"""Documented FastAPI HTTP endpoints for n8n orchestration and dashboard operations."""

from __future__ import annotations

import hmac
import json
from pathlib import Path
from typing import Any, Optional, Union

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, StreamingResponse

from app.api.deps import get_app_settings, get_engine, require_api_auth
from app.core.config import Settings
from app.core.exceptions import AccountInterventionRequiredError, InsufficientDiskSpaceError
from app.models.migration import ActivityLog, MigrationRecord, WorkerTask
from app.schemas.migration import (
    ActivityLogListResponse,
    ActivityLogOut,
    ApproveRequest,
    BackupResponse,
    CaptionUpdateRequest,
    CleanupResponse,
    HealthResponse,
    ImportRequest,
    ImportResponse,
    MigrationListResponse,
    MigrationRecordOut,
    OrderUpdateRequest,
    PauseRequest,
    ReconcileRequest,
    RunNextRequest,
    RunNextResponse,
    ScheduleDueResponse,
    ScheduleUpdateRequest,
    StatisticsResponse,
    StatusResponse,
    WorkerTaskOut,
)
from app.services.media_processor import MediaProcessor
from app.services.migration_engine import MigrationEngine

router = APIRouter()


def _serialize_record(rec: MigrationRecord) -> MigrationRecordOut:
    meta: Optional[dict[str, Any]] = None
    if rec.media_metadata_json:
        try:
            meta = json.loads(rec.media_metadata_json)
        except json.JSONDecodeError:
            meta = None
    return MigrationRecordOut(
        id=rec.id,
        source_account=rec.source_account,
        source_shortcode=rec.source_shortcode,
        source_url=rec.source_url,
        original_caption=rec.original_caption,
        destination_caption=rec.destination_caption,
        effective_caption=rec.effective_caption,
        original_published_at=rec.original_published_at,
        local_media_path=rec.local_media_path,
        processed_media_path=rec.processed_media_path,
        media_sha256=rec.media_sha256,
        media_size=rec.media_size,
        video_duration=rec.video_duration,
        media_metadata=meta,
        status=rec.status,
        destination_post_id=rec.destination_post_id,
        destination_post_url=rec.destination_post_url,
        destination_container_id=rec.destination_container_id,
        attempts=rec.attempts,
        manual_order=rec.manual_order,
        last_error=rec.last_error,
        last_error_code=rec.last_error_code,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
        published_at=rec.published_at,
    )


def _serialize_log(entry: ActivityLog) -> ActivityLogOut:
    details: Optional[dict[str, Any]] = None
    if entry.details_json:
        try:
            details = json.loads(entry.details_json)
        except json.JSONDecodeError:
            details = None
    return ActivityLogOut(
        id=entry.id,
        level=entry.level,
        event_type=entry.event_type,
        migration_id=entry.migration_id,
        message=entry.message,
        details=details,
        created_at=entry.created_at,
    )


def _serialize_task(task: WorkerTask) -> WorkerTaskOut:
    result: Optional[dict[str, Any]] = None
    if task.result_json:
        try:
            result = json.loads(task.result_json)
        except json.JSONDecodeError:
            result = None
    return WorkerTaskOut(
        id=task.id,
        task_type=task.task_type,
        status=task.status,
        migration_id=task.migration_id,
        result=result,
        error=task.error,
        created_at=task.created_at,
        updated_at=task.updated_at,
        completed_at=task.completed_at,
    )


# --- Health Check (Unauthenticated, Secret-Free, Used by Docker & n8n Monitor) ---


@router.get("/health", response_model=HealthResponse, tags=["Health"])
def health(engine: MigrationEngine = Depends(get_engine)) -> HealthResponse:
    db_ok = engine.db.check_health()
    journal_mode = engine.db.get_journal_mode() if db_ok else "unavailable"
    ffmpeg_ok = MediaProcessor.is_ffmpeg_available()
    ffprobe_ok = MediaProcessor.is_ffprobe_available()
    disk = engine.storage.get_disk_usage()
    stats = engine.get_statistics() if db_ok else {"is_paused": False, "active_migration_id": None}
    overall = "ok" if (db_ok and ffmpeg_ok and ffprobe_ok and not disk.is_low) else "degraded"
    return HealthResponse(
        status=overall,
        database_ok=db_ok,
        database_journal_mode=journal_mode,
        ffmpeg_ok=ffmpeg_ok,
        ffprobe_ok=ffprobe_ok,
        disk_ok=not disk.is_low,
        free_disk_mb=disk.free_mb,
        worker_paused=bool(stats["is_paused"]),
        active_migration_id=stats["active_migration_id"],
    )


# --- Protected Internal Worker API ---


@router.get("/api/status", response_model=StatusResponse, tags=["Status"])
def get_status(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> StatusResponse:
    stats = engine.get_statistics()
    if stats["is_paused"]:
        worker_status = "paused"
    elif stats["active_migration_id"] is not None:
        worker_status = "running"
    else:
        worker_status = "idle"
    return StatusResponse(
        worker_status=worker_status,
        is_paused=stats["is_paused"],
        pause_reason=stats["pause_reason"],
        active_migration_id=stats["active_migration_id"],
        publishing_provider=stats["publishing_provider"],
        auto_publish_enabled=stats["auto_publish_enabled"],
        statistics=StatisticsResponse(**stats),
    )


@router.get("/api/statistics", response_model=StatisticsResponse, tags=["Status"])
def get_statistics(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> StatisticsResponse:
    return StatisticsResponse(**engine.get_statistics())


@router.get("/api/schedule/due", response_model=ScheduleDueResponse, tags=["Control"])
def get_schedule_due(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> ScheduleDueResponse:
    return ScheduleDueResponse(**engine.get_schedule_due())


@router.get("/api/migrations", response_model=MigrationListResponse, tags=["Migrations"])
def list_migrations(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationListResponse:
    total, items = engine.list_records(
        status=status_filter, search=search, limit=limit, offset=offset
    )
    return MigrationListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[_serialize_record(r) for r in items],
    )


@router.get("/api/migrations/{migration_id}", response_model=MigrationRecordOut, tags=["Migrations"])
def get_migration(
    migration_id: int,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    rec = engine.get_record(migration_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Migration record not found")
    return _serialize_record(rec)


@router.post(
    "/api/import",
    response_model=Union[ImportResponse, WorkerTaskOut],
    tags=["Import"],
)
def import_content(
    payload: ImportRequest,
    background_tasks: BackgroundTasks,
    async_mode: bool = Query(default=False),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> Union[ImportResponse, WorkerTaskOut]:
    if async_mode:
        task = engine.create_worker_task("import")
        background_tasks.add_task(
            engine.execute_worker_task,
            task.id,
            lambda: engine.import_content(
                method=payload.method,
                source_path=payload.source_path,
                source_account=payload.source_account,
                max_items=payload.max_items,
            ),
        )
        return _serialize_task(task)

    try:
        res = engine.import_content(
            method=payload.method,
            source_path=payload.source_path,
            source_account=payload.source_account,
            max_items=payload.max_items,
        )
        return ImportResponse(**res)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InsufficientDiskSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except AccountInterventionRequiredError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/import/upload", response_model=ImportResponse, tags=["Import"])
async def upload_and_import_archive(
    file: UploadFile = File(...),
    source_account: Optional[str] = Form(default=None),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
) -> ImportResponse:
    """Upload an official Instagram export ZIP archive via dashboard and import it."""
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip Instagram export archives are supported.")

    try:
        engine.storage.assert_sufficient_disk_space()
    except InsufficientDiskSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc

    safe_name = Path(file.filename).name
    dest = settings.imports_dir / safe_name
    settings.imports_dir.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)

    res = engine.import_content(
        method="export",
        source_path=str(dest),
        source_account=source_account,
    )
    return ImportResponse(**res)


@router.post(
    "/api/migrations/next",
    response_model=Union[RunNextResponse, WorkerTaskOut],
    tags=["Migrations"],
)
def run_next_migration(
    background_tasks: BackgroundTasks,
    payload: Optional[RunNextRequest] = None,
    async_mode: bool = Query(default=False),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> Union[RunNextResponse, WorkerTaskOut]:
    req = payload or RunNextRequest()
    if async_mode:
        task = engine.create_worker_task("run_next", migration_id=req.migration_id)
        background_tasks.add_task(
            engine.execute_worker_task,
            task.id,
            lambda: engine.run_next(
                force_publish=req.force_publish,
                migration_id=req.migration_id,
            ),
        )
        return _serialize_task(task)

    res = engine.run_next(
        force_publish=req.force_publish,
        migration_id=req.migration_id,
    )
    return RunNextResponse(
        outcome=res["outcome"],
        message=res["message"],
        migration=_serialize_record(res["migration"]) if res.get("migration") else None,
    )


@router.get("/api/jobs/{task_id}", response_model=WorkerTaskOut, tags=["Jobs"])
def get_worker_job(
    task_id: str,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> WorkerTaskOut:
    task = engine.get_worker_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Background task not found")
    return _serialize_task(task)


@router.post(
    "/api/migrations/{migration_id}/approve",
    response_model=RunNextResponse,
    tags=["Migrations"],
)
def approve_migration(
    migration_id: int,
    payload: Optional[ApproveRequest] = None,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> RunNextResponse:
    req = payload or ApproveRequest()
    try:
        res = engine.approve_migration(
            migration_id,
            destination_post_id=req.destination_post_id,
            destination_post_url=req.destination_post_url,
            publish_now=req.publish_now,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return RunNextResponse(
        outcome=res["outcome"],
        message=res["message"],
        migration=_serialize_record(res["migration"]) if res.get("migration") else None,
    )


@router.post(
    "/api/migrations/{migration_id}/retry",
    response_model=MigrationRecordOut,
    tags=["Migrations"],
)
def retry_migration(
    migration_id: int,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    try:
        rec = engine.retry_migration(migration_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_record(rec)


@router.post(
    "/api/migrations/{migration_id}/skip",
    response_model=MigrationRecordOut,
    tags=["Migrations"],
)
def skip_migration(
    migration_id: int,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    try:
        rec = engine.skip_migration(migration_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_record(rec)


@router.post(
    "/api/migrations/{migration_id}/reconcile",
    response_model=MigrationRecordOut,
    tags=["Migrations"],
)
def reconcile_migration(
    migration_id: int,
    payload: ReconcileRequest,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    try:
        rec = engine.reconcile_migration(
            migration_id,
            resolution=payload.resolution,
            destination_post_id=payload.destination_post_id,
            destination_post_url=payload.destination_post_url,
            note=payload.note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_record(rec)


@router.patch(
    "/api/migrations/{migration_id}/caption",
    response_model=MigrationRecordOut,
    tags=["Migrations"],
)
def update_caption(
    migration_id: int,
    payload: CaptionUpdateRequest,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    try:
        rec = engine.update_caption(migration_id, payload.destination_caption)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _serialize_record(rec)


@router.patch(
    "/api/migrations/{migration_id}/order",
    response_model=MigrationRecordOut,
    tags=["Migrations"],
)
def update_manual_order(
    migration_id: int,
    payload: OrderUpdateRequest,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> MigrationRecordOut:
    try:
        rec = engine.update_manual_order(migration_id, payload.manual_order)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _serialize_record(rec)


@router.post("/api/migration/pause", tags=["Control"])
def pause_migration(
    payload: Optional[PauseRequest] = None,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> dict[str, Any]:
    req = payload or PauseRequest()
    return engine.pause(reason=req.reason)


@router.post("/api/migration/resume", tags=["Control"])
def resume_migration(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> dict[str, Any]:
    return engine.resume()


@router.post("/api/migration/dry-run", response_model=RunNextResponse, tags=["Control"])
def dry_run_migration(
    migration_id: Optional[int] = Query(default=None),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> RunNextResponse:
    res = engine.dry_run_next(migration_id=migration_id)
    return RunNextResponse(
        outcome=res["outcome"],
        message=res["message"],
        migration=_serialize_record(res["migration"]) if res.get("migration") else None,
    )


@router.patch("/api/settings/schedule", response_model=StatisticsResponse, tags=["Control"])
def update_schedule(
    payload: ScheduleUpdateRequest,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> StatisticsResponse:
    stats = engine.update_schedule(
        publishing_interval_hours=payload.publishing_interval_hours,
        preferred_publish_time=payload.preferred_publish_time,
        timezone_name=payload.timezone,
        migration_ordering=payload.migration_ordering,
        auto_publish_enabled=payload.auto_publish_enabled,
    )
    return StatisticsResponse(**stats)


@router.get("/api/logs", response_model=ActivityLogListResponse, tags=["Logs"])
def get_logs(
    limit: int = Query(default=100, ge=1, le=500),
    level: Optional[str] = Query(default=None),
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> ActivityLogListResponse:
    total, items = engine.get_logs(limit=limit, level=level)
    return ActivityLogListResponse(
        total=total,
        items=[_serialize_log(item) for item in items],
    )


@router.get("/api/export", tags=["Export"])
def export_history_csv(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> StreamingResponse:
    csv_data = engine.export_csv()
    return StreamingResponse(
        iter([csv_data]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="instagram_migration_history.csv"'},
    )


@router.get("/api/media/{migration_id}", tags=["Media"])
def preview_media(
    migration_id: int,
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    rec = engine.get_record(migration_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Migration record not found")
    path_str = rec.processed_media_path or rec.local_media_path
    if not path_str:
        raise HTTPException(status_code=404, detail="No staged media available for preview")
    media_path = Path(path_str).resolve()
    if not media_path.is_file():
        raise HTTPException(status_code=404, detail="Media file no longer exists on disk")
    # Ensure path stays within DATA_DIR
    if not str(media_path).startswith(str(settings.data_dir.resolve())):
        raise HTTPException(status_code=403, detail="Access denied")
    return FileResponse(path=str(media_path), media_type="video/mp4", filename=media_path.name)


@router.post("/api/maintenance/cleanup", response_model=CleanupResponse, tags=["Maintenance"])
def trigger_cleanup(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> CleanupResponse:
    summary = engine.run_cleanup()
    return CleanupResponse(
        media_files_removed=summary.media_files_removed,
        bytes_freed=summary.bytes_freed,
        log_files_removed=summary.log_files_removed,
        backup_files_removed=summary.backup_files_removed,
    )


@router.post("/api/maintenance/backup", response_model=BackupResponse, tags=["Maintenance"])
def trigger_backup(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> BackupResponse:
    info = engine.run_backup()
    return BackupResponse(
        backup_path=str(info.backup_path),
        size_bytes=info.size_bytes,
        sha256=info.sha256,
        integrity_ok=info.integrity_ok,
    )


@router.post("/api/reports/daily", tags=["Reports"])
def trigger_daily_report(
    _auth: str = Depends(require_api_auth),
    engine: MigrationEngine = Depends(get_engine),
) -> dict[str, Any]:
    return engine.send_daily_report()


@router.post("/api/telegram/webhook", tags=["Telegram"])
def telegram_webhook(
    update: dict[str, Any],
    secret_header: Optional[str] = Header(default=None, alias="X-Telegram-Bot-Api-Secret-Token"),
    settings: Settings = Depends(get_app_settings),
    engine: MigrationEngine = Depends(get_engine),
) -> dict[str, Any]:
    if settings.telegram_webhook_secret:
        if not secret_header or not hmac.compare_digest(
            secret_header, settings.telegram_webhook_secret
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid webhook secret")
    return engine.handle_telegram_update(update)
