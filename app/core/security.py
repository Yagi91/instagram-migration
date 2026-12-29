"""Authentication, CSRF protection, login rate limiting, and revocable session management."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import secrets
import threading
import time
from typing import Optional

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.core.config import Settings

SESSION_COOKIE_NAME = "ig_migration_session"
LOGIN_CSRF_COOKIE_NAME = "ig_migration_login_csrf"
LOGIN_CSRF_MAX_AGE_SECONDS = 1800  # 30 minutes


@dataclass(frozen=True, slots=True)
class SessionData:
    """Verified administrator dashboard session."""

    username: str
    session_id: str
    csrf_token: str


def verify_internal_token(provided: Optional[str], settings: Settings) -> bool:
    """Constant-time verification of the internal API token."""
    if not provided or not settings.internal_api_token:
        return False
    return hmac.compare_digest(provided.strip(), settings.internal_api_token)


def hash_password_scrypt(password: str, *, salt_hex: Optional[str] = None) -> str:
    """Generate a portable scrypt password hash (`scrypt$<salt_hex>$<digest_hex>`)."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${derived.hex()}"


def verify_dashboard_credentials(username: str, password: str, settings: Settings) -> bool:
    """Constant-time verification of administrator credentials (plain or scrypt$ hash)."""
    user_ok = hmac.compare_digest(username, settings.dashboard_admin_username)
    stored = settings.dashboard_admin_password
    if stored.startswith("scrypt$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        _, salt_hex, expected_hex = parts
        try:
            computed = hash_password_scrypt(password, salt_hex=salt_hex).split("$")[2]
        except ValueError:
            return False
        pass_ok = hmac.compare_digest(computed, expected_hex)
    else:
        pass_ok = hmac.compare_digest(password, stored)
    return user_ok and pass_ok


def verify_csrf_token(expected: Optional[str], provided: Optional[str]) -> bool:
    """Constant-time CSRF token validation."""
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected, provided.strip())


class SessionManager:
    """Issues signed sessions with bound CSRF tokens and tracks server-side revocation."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        # Maps revoked session_id -> expiry timestamp (monotonic)
        self._revoked: dict[str, float] = {}

    def _session_serializer(self) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(
            self.settings.dashboard_session_secret,
            salt="dashboard-auth-v2",
        )

    def _login_csrf_serializer(self) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(
            self.settings.dashboard_session_secret,
            salt="dashboard-login-csrf-v1",
        )

    def create_login_csrf_token(self) -> str:
        """Create a signed pre-login CSRF token bound to a matching cookie."""
        return self._login_csrf_serializer().dumps({"n": secrets.token_urlsafe(24)})

    def verify_login_csrf_token(self, cookie_token: Optional[str], form_token: Optional[str]) -> bool:
        """Verify double-submitted signed pre-login CSRF token."""
        if not cookie_token or not form_token:
            return False
        if not hmac.compare_digest(cookie_token, form_token):
            return False
        try:
            payload = self._login_csrf_serializer().loads(
                cookie_token,
                max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
            )
            return isinstance(payload, dict) and isinstance(payload.get("n"), str)
        except (BadSignature, SignatureExpired):
            return False

    def create_session(self, username: str) -> tuple[str, SessionData]:
        """Issue a fresh signed session cookie token with unique session ID and CSRF token."""
        data = SessionData(
            username=username,
            session_id=secrets.token_urlsafe(24),
            csrf_token=secrets.token_urlsafe(32),
        )
        token = self._session_serializer().dumps(
            {"u": data.username, "sid": data.session_id, "csrf": data.csrf_token}
        )
        return token, data

    def verify_session(self, token: Optional[str]) -> Optional[SessionData]:
        """Validate signature, expiration, username, and non-revoked status."""
        if not token:
            return None
        try:
            payload = self._session_serializer().loads(
                token,
                max_age=self.settings.dashboard_session_max_age_seconds,
            )
        except (BadSignature, SignatureExpired):
            return None
        if not isinstance(payload, dict):
            return None

        username = payload.get("u")
        sid = payload.get("sid")
        csrf = payload.get("csrf")
        if not (isinstance(username, str) and isinstance(sid, str) and isinstance(csrf, str)):
            return None
        if not hmac.compare_digest(username, self.settings.dashboard_admin_username):
            return None
        if self.is_revoked(sid):
            return None
        return SessionData(username=username, session_id=sid, csrf_token=csrf)

    def revoke(self, session_id: str) -> None:
        """Revoke a session server-side until its maximum cookie lifetime expires."""
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._revoked[session_id] = now + self.settings.dashboard_session_max_age_seconds + 60

    def is_revoked(self, session_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return session_id in self._revoked

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, exp in self._revoked.items() if exp <= now]
        for sid in expired:
            del self._revoked[sid]


class LoginRateLimiter:
    """Sliding-window brute-force limiter for administrator dashboard login."""

    def __init__(self, *, max_attempts: int = 5, window_seconds: int = 900) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def check_allowed(self, key: str, *, now: Optional[float] = None) -> tuple[bool, int]:
        """Return (is_allowed, retry_after_seconds)."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._failures.get(key)
            if not bucket:
                return True, 0
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_attempts:
                retry_after = max(1, int(bucket[0] + self.window_seconds - ts) + 1)
                return False, retry_after
            return True, 0

    def record_failure(self, key: str, *, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._failures.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(ts)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


# Backwards-compatible functional helpers used by existing callers/tests
def create_session_token(username: str, settings: Settings) -> str:
    token, _ = SessionManager(settings).create_session(username)
    return token


def verify_session_token(token: Optional[str], settings: Settings) -> Optional[str]:
    data = SessionManager(settings).verify_session(token)
    return data.username if data else None
