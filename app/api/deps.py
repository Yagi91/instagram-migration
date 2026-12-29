"""FastAPI dependencies for engine access and authentication."""

from __future__ import annotations

from typing import Optional

from fastapi import Cookie, Depends, Header, HTTPException, Request, status

from app.core.config import Settings
from app.core.security import (
    SESSION_COOKIE_NAME,
    verify_internal_token,
    verify_session_token,
)
from app.services.migration_engine import MigrationEngine


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_engine(request: Request) -> MigrationEngine:
    return request.app.state.engine


def require_api_auth(
    x_api_token: Optional[str] = Header(default=None, alias="X-API-Token"),
    authorization: Optional[str] = Header(default=None),
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    settings: Settings = Depends(get_app_settings),
) -> str:
    """Authenticate internal API callers via X-API-Token, Bearer token, or admin session cookie."""
    token = x_api_token
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if verify_internal_token(token, settings):
        return "internal_api"

    admin_user = verify_session_token(session_cookie, settings)
    if admin_user:
        return f"dashboard:{admin_user}"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid authentication credentials.",
    )


def get_authenticated_dashboard_user(
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    settings: Settings = Depends(get_app_settings),
) -> Optional[str]:
    """Return authenticated dashboard username or None."""
    return verify_session_token(session_cookie, settings)
