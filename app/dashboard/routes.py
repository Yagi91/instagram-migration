"""Dashboard HTML routes protected by rate-limited login, CSRF tokens, and revocable cookies."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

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
from app.services.migration_engine import MigrationEngine

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(include_in_schema=False)


def _client_ip(request: Request, settings: Settings) -> str:
    if settings.dashboard_trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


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


@router.get("/", response_class=HTMLResponse)
def dashboard_home(
    request: Request,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    stats = engine.get_statistics()
    total_records, records = engine.list_records(
        status=status_filter or None,
        search=search or None,
        limit=100,
        offset=0,
    )
    _, logs = engine.get_logs(limit=40)

    if stats["is_paused"]:
        worker_status = "paused"
    elif stats["active_migration_id"] is not None:
        worker_status = "running"
    else:
        worker_status = "idle"

    available_imports: list[str] = []
    if settings.imports_dir.is_dir():
        available_imports = sorted(
            p.name for p in settings.imports_dir.iterdir() if not p.name.startswith(".")
        )

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "user": session.username,
            "csrf_token": session.csrf_token,
            "stats": stats,
            "worker_status": worker_status,
            "records": records,
            "total_records": total_records,
            "logs": logs,
            "status_filter": status_filter or "",
            "search": search or "",
            "all_statuses": [s.value for s in MigrationStatus],
            "available_imports": available_imports,
            "source_username": settings.source_instagram_username,
            "destination_username": settings.destination_instagram_username,
            "instaloader_enabled": settings.instaloader_enabled,
        },
    )
