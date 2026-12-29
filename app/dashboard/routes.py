"""Dashboard HTML routes protected by rate-limited login, CSRF tokens, and revocable cookies."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.api.deps import (
    get_app_settings,
    get_authenticated_session,
    get_engine,
    get_login_rate_limiter,
    get_session_manager,
)
from app.core.config import Settings
from app.core.security import (
    LOGIN_CSRF_COOKIE_NAME,
    LOGIN_CSRF_MAX_AGE_SECONDS,
    SESSION_COOKIE_NAME,
    LoginRateLimiter,
    SessionData,
    SessionManager,
    verify_csrf_token,
    verify_dashboard_credentials,
)
from app.models.migration import MigrationStatus
from app.services.media_processor import MediaProcessor
from app.services.migration_engine import MigrationEngine

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(include_in_schema=False)


def _client_ip(request: Request, settings: Settings) -> str:
    if settings.dashboard_trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _worker_status_from_stats(stats: dict[str, Any]) -> str:
    if stats["is_paused"]:
        return "paused"
    if stats["active_migration_id"] is not None:
        return "running"
    return "idle"


def _available_imports(settings: Settings) -> list[str]:
    if not settings.imports_dir.is_dir():
        return []
    return sorted(p.name for p in settings.imports_dir.iterdir() if not p.name.startswith("."))


def _base_context(
    *,
    session: SessionData,
    engine: MigrationEngine,
    settings: Settings,
    active_nav: str,
) -> dict[str, Any]:
    stats = engine.get_statistics()
    return {
        "user": session.username,
        "csrf_token": session.csrf_token,
        "active_nav": active_nav,
        "stats": stats,
        "worker_status": _worker_status_from_stats(stats),
        "open_issues_count": stats.get("open_issues", 0),
        "available_imports": _available_imports(settings),
        "source_username": settings.source_instagram_username,
        "destination_username": settings.destination_instagram_username,
        "instaloader_enabled": settings.instaloader_enabled,
        "public_dashboard_url": settings.dashboard_public_url,
    }


def _record_view(rec) -> dict[str, Any]:
    has_media = bool(
        (rec.processed_media_path and Path(rec.processed_media_path).is_file())
        or (rec.local_media_path and Path(rec.local_media_path).is_file())
    )
    has_thumb = bool(rec.thumbnail_path and Path(rec.thumbnail_path).is_file()) or has_media
    return {
        "id": rec.id,
        "source_account": rec.source_account,
        "source_shortcode": rec.source_shortcode,
        "source_url": rec.source_url,
        "original_caption": rec.original_caption,
        "destination_caption": rec.destination_caption,
        "effective_caption": rec.effective_caption,
        "original_published_at": rec.original_published_at,
        "has_local_media": has_media,
        "has_thumbnail": has_thumb,
        "media_size": rec.media_size,
        "video_duration": rec.video_duration,
        "status": rec.status,
        "destination_post_id": rec.destination_post_id,
        "destination_post_url": rec.destination_post_url,
        "external_job_id": rec.external_job_id,
        "external_job_status": rec.external_job_status,
        "attempts": rec.attempts,
        "manual_order": rec.manual_order,
        "last_error": rec.last_error,
        "last_error_code": rec.last_error_code,
        "published_at": rec.published_at,
        "created_at": rec.created_at,
    }


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    error: Optional[str] = Query(default=None),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    session_manager: SessionManager = Depends(get_session_manager),
    settings: Settings = Depends(get_app_settings),
):
    if session:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    login_csrf = session_manager.create_login_csrf_token()
    response = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error, "login_csrf_token": login_csrf},
    )
    response.set_cookie(
        key=LOGIN_CSRF_COOKIE_NAME,
        value=login_csrf,
        max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.dashboard_cookie_secure,
        path="/",
    )
    return response


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(default=""),
    login_csrf_cookie: Optional[str] = Cookie(default=None, alias=LOGIN_CSRF_COOKIE_NAME),
    settings: Settings = Depends(get_app_settings),
    session_manager: SessionManager = Depends(get_session_manager),
    limiter: LoginRateLimiter = Depends(get_login_rate_limiter),
    engine: MigrationEngine = Depends(get_engine),
):
    client_ip = _client_ip(request, settings)
    ip_key = f"ip:{client_ip}"
    user_key = f"ip:{client_ip}:user:{username.strip().lower()}"

    allowed_ip, retry_ip = limiter.check_allowed(ip_key)
    allowed_user, retry_user = limiter.check_allowed(user_key)
    if not allowed_ip or not allowed_user:
        retry_after = max(retry_ip, retry_user)
        with engine.db.session_scope() as db_session:
            engine.queue.log_activity(
                db_session,
                level="WARNING",
                event_type="LOGIN_RATE_LIMITED",
                message=f"Blocked dashboard login from {client_ip} due to repeated failed attempts.",
            )
        new_csrf = session_manager.create_login_csrf_token()
        resp = templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": f"Too many failed login attempts. Try again in {retry_after} seconds.",
                "login_csrf_token": new_csrf,
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(retry_after)},
        )
        resp.set_cookie(
            key=LOGIN_CSRF_COOKIE_NAME,
            value=new_csrf,
            max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.dashboard_cookie_secure,
            path="/",
        )
        return resp

    if not session_manager.verify_login_csrf_token(login_csrf_cookie, csrf_token):
        new_csrf = session_manager.create_login_csrf_token()
        resp = templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Session verification expired. Please try signing in again.",
                "login_csrf_token": new_csrf,
            },
            status_code=status.HTTP_403_FORBIDDEN,
        )
        resp.set_cookie(
            key=LOGIN_CSRF_COOKIE_NAME,
            value=new_csrf,
            max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.dashboard_cookie_secure,
            path="/",
        )
        return resp

    if not verify_dashboard_credentials(username, password, settings):
        limiter.record_failure(ip_key)
        limiter.record_failure(user_key)
        with engine.db.session_scope() as db_session:
            engine.queue.log_activity(
                db_session,
                level="WARNING",
                event_type="LOGIN_FAILED",
                message=f"Failed dashboard login attempt from {client_ip}.",
            )
        new_csrf = session_manager.create_login_csrf_token()
        resp = templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Invalid administrator username or password.",
                "login_csrf_token": new_csrf,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
        resp.set_cookie(
            key=LOGIN_CSRF_COOKIE_NAME,
            value=new_csrf,
            max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.dashboard_cookie_secure,
            path="/",
        )
        return resp

    limiter.record_success(ip_key)
    limiter.record_success(user_key)
    token, _ = session_manager.create_session(username)
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=LOGIN_CSRF_COOKIE_NAME, path="/")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.dashboard_session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.dashboard_cookie_secure,
        path="/",
    )
    return response


@router.post("/logout")
def logout_submit(
    csrf_token: str = Form(default=""),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    session_manager: SessionManager = Depends(get_session_manager),
):
    if session is not None:
        if not verify_csrf_token(session.csrf_token, csrf_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing or invalid CSRF token for logout.",
            )
        session_manager.revoke(session.session_id)

    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response


# --- 1. Overview ---


@router.get("/", response_class=HTMLResponse)
def dashboard_overview(
    request: Request,
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="overview")
    accounts = engine.get_accounts_overview()
    open_issues = engine.list_issues(status="OPEN", limit=3)["items"]
    _, recent_records = engine.list_records(limit=5, offset=0)
    next_candidate = None
    for rec in recent_records:
        if rec.status in ("PENDING", "DOWNLOADED", "READY", "AWAITING_APPROVAL"):
            next_candidate = _record_view(rec)
            break

    active_provider_info = next(
        (p for p in accounts["providers"] if p["id"] == ctx["stats"]["publishing_provider"]),
        None,
    )
    ctx.update(
        {
            "accounts": accounts,
            "active_provider_info": active_provider_info,
            "open_issues": open_issues,
            "next_candidate": next_candidate,
        }
    )
    return templates.TemplateResponse(request=request, name="overview.html", context=ctx)


# --- 2. Accounts & Publishing Providers ---


@router.get("/accounts", response_class=HTMLResponse)
def dashboard_accounts(
    request: Request,
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="accounts")
    accounts = engine.get_accounts_overview()
    ctx.update(
        {
            "source_account": accounts["source"],
            "destination_account": accounts["destination"],
            "providers": accounts["providers"],
            "webhook_url_configured": bool(
                settings.publishing_webhook_url
                or accounts["destination"].get("provider") == "webhook"
            ),
        }
    )
    return templates.TemplateResponse(request=request, name="accounts.html", context=ctx)


# --- 3. Migration Queue ---


@router.get("/queue", response_class=HTMLResponse)
def dashboard_queue(
    request: Request,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="queue")
    total_records, records = engine.list_records(
        status=status_filter or None,
        search=search or None,
        limit=100,
        offset=0,
    )
    ctx.update(
        {
            "records": [_record_view(r) for r in records],
            "total_records": total_records,
            "status_filter": status_filter or "",
            "search": search or "",
            "all_statuses": [s.value for s in MigrationStatus],
            "quick_filters": [
                ("", "All"),
                ("PENDING", "Pending"),
                ("DOWNLOADED", "Downloaded"),
                ("AWAITING_APPROVAL", "Approval"),
                ("NEEDS_REVIEW", "Review"),
                ("FAILED", "Failed"),
                ("PUBLISHED", "Published"),
                ("SKIPPED", "Skipped"),
            ],
        }
    )
    return templates.TemplateResponse(request=request, name="queue.html", context=ctx)


# --- 4. Action Required (Manual Intervention Center) ---


@router.get("/action-required", response_class=HTMLResponse)
def dashboard_action_required(
    request: Request,
    show: str = Query(default="open"),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(
        session=session, engine=engine, settings=settings, active_nav="action_required"
    )
    filter_status = None if show == "all" else "OPEN"
    res = engine.list_issues(status=filter_status, limit=100)
    import json

    issues_view = []
    for item in res["items"]:
        opts: list[str] = []
        if item.action_options_json:
            try:
                parsed = json.loads(item.action_options_json)
                if isinstance(parsed, list):
                    opts = [str(o) for o in parsed]
            except json.JSONDecodeError:
                opts = []
        issues_view.append(
            {
                "id": item.id,
                "category": item.category,
                "status": item.status,
                "affected_account": item.affected_account,
                "migration_id": item.migration_id,
                "summary": item.summary,
                "detail": item.detail,
                "recommended_resolution": item.recommended_resolution,
                "action_options": opts,
                "created_at": item.created_at,
                "resolved_at": item.resolved_at,
                "resolved_by": item.resolved_by,
            }
        )
    ctx.update(
        {
            "issues": issues_view,
            "open_count": res["open_count"],
            "show": show,
        }
    )
    return templates.TemplateResponse(request=request, name="action_required.html", context=ctx)


# --- 5. Schedule ---


@router.get("/schedule", response_class=HTMLResponse)
def dashboard_schedule(
    request: Request,
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="schedule")
    ctx.update(
        {
            "schedule_due": engine.get_schedule_due(),
            "common_timezones": [
                "Africa/Douala",
                "UTC",
                "Europe/Berlin",
                "Europe/Paris",
                "Europe/London",
                "America/New_York",
                "America/Los_Angeles",
            ],
        }
    )
    return templates.TemplateResponse(request=request, name="schedule.html", context=ctx)


# --- 6. Activity & Diagnostics ---


@router.get("/activity", response_class=HTMLResponse)
def dashboard_activity(
    request: Request,
    level: Optional[str] = Query(default=None),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="activity")
    total_logs, logs = engine.get_logs(limit=100, level=level or None)
    db_ok = engine.db.check_health()
    ctx.update(
        {
            "logs": logs,
            "total_logs": total_logs,
            "level_filter": (level or "").upper(),
            "diagnostics": {
                "database_ok": db_ok,
                "journal_mode": engine.db.get_journal_mode() if db_ok else "unavailable",
                "ffmpeg_ok": MediaProcessor.is_ffmpeg_available(),
                "ffprobe_ok": MediaProcessor.is_ffprobe_available(),
                "retention_days": settings.published_media_retention_days,
                "log_retention_days": settings.log_retention_days,
                "min_free_disk_mb": settings.min_free_disk_space_mb,
            },
        }
    )
    return templates.TemplateResponse(request=request, name="activity.html", context=ctx)


# --- 7. Settings ---


@router.get("/settings", response_class=HTMLResponse)
def dashboard_settings(
    request: Request,
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="settings")
    ctx.update(
        {
            "proxy": engine.get_proxy_settings(),
            "telegram": engine.get_telegram_settings(),
            "env_summary": [
                {
                    "name": "Administrator Credentials & Session Secret",
                    "scope": "Docker .env / Coolify",
                    "value": f"Username: {settings.dashboard_admin_username} (password/secret never shown)",
                },
                {
                    "name": "Internal Worker API Token (n8n)",
                    "scope": "Docker .env / Coolify",
                    "value": "Configured (encrypted/hidden)",
                },
                {
                    "name": "At-Rest Credential Encryption Key",
                    "scope": "Docker .env / Coolify",
                    "value": "Custom Fernet key" if settings.credentials_encryption_key else "Derived from DASHBOARD_SESSION_SECRET",
                },
                {
                    "name": "Public Dashboard URL (Telegram deep links)",
                    "scope": "Docker .env / Coolify",
                    "value": settings.dashboard_public_url or "Not set (Telegram alerts omit clickable URL)",
                },
                {
                    "name": "Storage Retention & Free Disk Guard",
                    "scope": "Docker .env / Coolify",
                    "value": f"Media {settings.published_media_retention_days}d · Logs {settings.log_retention_days}d · Min Free {settings.min_free_disk_space_mb} MB",
                },
                {
                    "name": "Source / Destination Accounts, Provider Credentials, Schedule, Proxy, Telegram",
                    "scope": "Dashboard (SQLite + Encrypted /data/credentials)",
                    "value": "Editable live from phone or desktop — persists across container restarts & Coolify redeploys",
                },
            ],
        }
    )
    return templates.TemplateResponse(request=request, name="settings.html", context=ctx)


# --- 8. 9-Step First-Time Setup Wizard ---


@router.get("/setup", response_class=HTMLResponse)
def dashboard_setup_wizard(
    request: Request,
    step: Optional[int] = Query(default=None, ge=1, le=9),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    ctx = _base_context(session=session, engine=engine, settings=settings, active_nav="setup")
    setup_state = engine.get_setup_state()
    current_step = step if step is not None else setup_state["setup_step"]
    accounts = engine.get_accounts_overview()
    _, sample_records = engine.list_records(limit=1, offset=0)
    first_record = _record_view(sample_records[0]) if sample_records else None

    ctx.update(
        {
            "setup": setup_state,
            "current_step": current_step,
            "source_account": accounts["source"],
            "destination_account": accounts["destination"],
            "providers": accounts["providers"],
            "telegram": engine.get_telegram_settings(),
            "proxy": engine.get_proxy_settings(),
            "first_record": first_record,
        }
    )
    return templates.TemplateResponse(request=request, name="setup.html", context=ctx)
