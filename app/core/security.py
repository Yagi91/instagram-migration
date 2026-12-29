"""Authentication helpers for internal API tokens and dashboard admin sessions."""

from __future__ import annotations

import hmac
from typing import Optional

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.core.config import Settings

SESSION_COOKIE_NAME = "ig_migration_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 7  # 7 days


def verify_internal_token(provided: Optional[str], settings: Settings) -> bool:
    """Constant-time verification of the internal API token."""
    if not provided or not settings.internal_api_token:
        return False
    return hmac.compare_digest(provided.strip(), settings.internal_api_token)


def verify_dashboard_credentials(username: str, password: str, settings: Settings) -> bool:
    """Constant-time verification of administrator dashboard credentials."""
    user_ok = hmac.compare_digest(username, settings.dashboard_admin_username)
    pass_ok = hmac.compare_digest(password, settings.dashboard_admin_password)
    return user_ok and pass_ok


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.dashboard_session_secret, salt="dashboard-auth-v1")


def create_session_token(username: str, settings: Settings) -> str:
    """Create a signed session cookie token."""
    return _serializer(settings).dumps({"u": username})


def verify_session_token(token: Optional[str], settings: Settings) -> Optional[str]:
    """Validate signed session cookie token and return username if valid."""
    if not token:
        return None
    try:
        payload = _serializer(settings).loads(token, max_age=SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None
    username = payload.get("u")
    if isinstance(username, str) and hmac.compare_digest(
        username, settings.dashboard_admin_username
    ):
        return username
    return None
