"""Dashboard HTML routes protected by signed HttpOnly administrator session cookies."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.api.deps import get_app_settings, get_authenticated_dashboard_user, get_engine
from app.core.config import Settings
from app.core.security import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    create_session_token,
    verify_dashboard_credentials,
)
from app.models.migration import MigrationStatus
from app.services.migration_engine import MigrationEngine

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(include_in_schema=False)


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    error: Optional[str] = Query(default=None),
    user: Optional[str] = Depends(get_authenticated_dashboard_user),
):
    if user:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error},
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    settings: Settings = Depends(get_app_settings),
):
    if not verify_dashboard_credentials(username, password, settings):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Invalid administrator username or password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    token = create_session_token(username, settings)
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.dashboard_cookie_secure,
    )
    return response


@router.post("/logout")
def logout_submit():
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=SESSION_COOKIE_NAME)
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard_home(
    request: Request,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None),
    user: Optional[str] = Depends(get_authenticated_dashboard_user),
    engine: MigrationEngine = Depends(get_engine),
    settings: Settings = Depends(get_app_settings),
):
    if not user:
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
            "user": user,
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
