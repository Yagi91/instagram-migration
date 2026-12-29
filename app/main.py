"""FastAPI application factory, security headers middleware, and lifespan manager."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from app.adapters.publishing.base import PublishingAdapter
from app.api.routes import router as api_router
from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.core.security import LoginRateLimiter, SessionManager
from app.dashboard.routes import router as dashboard_router
from app.database.session import DatabaseManager
from app.models.migration import utcnow
from app.notifications.telegram import TelegramNotifier
from app.services.migration_engine import MigrationEngine

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Optional[Settings] = None,
    publisher: Optional[PublishingAdapter] = None,
    notifier: Optional[TelegramNotifier] = None,
    clock_fn=utcnow,
) -> FastAPI:
    """Create and wire the FastAPI worker + hardened lightweight dashboard application."""
    cfg = settings or get_settings()
    setup_logging(cfg)
    db = DatabaseManager(cfg.database_path)
    db.create_all()

    engine = MigrationEngine(
        settings=cfg,
        db=db,
        publisher=publisher,
        notifier=notifier,
        clock_fn=clock_fn,
    )
    session_manager = SessionManager(cfg)
    login_rate_limiter = LoginRateLimiter(
        max_attempts=cfg.dashboard_login_max_attempts,
        window_seconds=cfg.dashboard_login_window_seconds,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        recovery = engine.initialize()
        logger.info(
            "Instagram Migration Worker started (provider=%s, auto_publish=%s, tz=%s, recovery=%s)",
            cfg.publishing_provider,
            cfg.auto_publish_enabled,
            cfg.tz,
            recovery,
        )
        try:
            yield
        finally:
            db.dispose()

    app = FastAPI(
        title="Instagram Content Migration Worker",
        version="1.1.0",
        description=(
            "Self-hosted internal FastAPI worker and lightweight administrator dashboard "
            "for gradual, duplicate-safe Instagram video migration."
        ),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        # Keep CSP compatible with FastAPI OpenAPI /docs while strictly locking down dashboard
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "media-src 'self'; "
                "frame-ancestors 'none'; "
                "base-uri 'self'; "
                "form-action 'self'",
            )
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.state.settings = cfg
    app.state.db = db
    app.state.engine = engine
    app.state.session_manager = session_manager
    app.state.login_rate_limiter = login_rate_limiter

    static_dir = Path(__file__).parent / "dashboard" / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(api_router)
    app.include_router(dashboard_router)
    return app
