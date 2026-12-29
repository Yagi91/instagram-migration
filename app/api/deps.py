"""FastAPI dependencies for engine access, authentication, and CSRF enforcement."""

from __future__ import annotations

from typing import Optional

from fastapi import Cookie, Depends, Header, HTTPException, Request, status

from app.core.config import Settings
from app.core.security import (
    SESSION_COOKIE_NAME,
    LoginRateLimiter,
    SessionData,
    SessionManager,
    verify_csrf_token,
    verify_internal_token,
)
from app.services.migration_engine import MigrationEngine

MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_engine(request: Request) -> MigrationEngine:
    return request.app.state.engine


def get_session_manager(request: Request) -> SessionManager:
    return request.app.state.session_manager


def get_login_rate_limiter(request: Request) -> LoginRateLimiter:
    return request.app.state.login_rate_limiter


def get_authenticated_session(
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    session_manager: SessionManager = Depends(get_session_manager),
) -> Optional[SessionData]:
    """Return verified, non-revoked dashboard SessionData or None."""
    return session_manager.verify_session(session_cookie)


def get_authenticated_dashboard_user(
    session: Optional[SessionData] = Depends(get_authenticated_session),
) -> Optional[str]:
    """Return authenticated dashboard username or None."""
    return session.username if session else None


def require_api_auth(
    request: Request,
    x_api_token: Optional[str] = Header(default=None, alias="X-API-Token"),
    authorization: Optional[str] = Header(default=None),
    x_csrf_token: Optional[str] = Header(default=None, alias="X-CSRF-Token"),
    session: Optional[SessionData] = Depends(get_authenticated_session),
    settings: Settings = Depends(get_app_settings),
) -> str:
    """Authenticate internal API callers (X-API-Token/Bearer) or CSRF-verified dashboard sessions."""
    token = x_api_token
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if verify_internal_token(token, settings):
        return "internal_api"

    if session is not None:
        if request.method.upper() in MUTATING_HTTP_METHODS:
            if not verify_csrf_token(session.csrf_token, x_csrf_token):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Missing or invalid CSRF token.",
                )
        return f"dashboard:{session.username}"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid authentication credentials.",
    )
