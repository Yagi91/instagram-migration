"""FastAPI application factory and lifespan manager."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.adapters.publishing.base import PublishingAdapter
from app.api.routes import router as api_router
from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.dashboard.routes import router as dashboard_router
from app.database.session import DatabaseManager
from app.notifications.telegram import TelegramNotifier
from app.services.migration_engine import MigrationEngine

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Optional[Settings] = None,
    publisher: Optional[PublishingAdapter] = None,
    notifier: Optional[TelegramNotifier] = None,
) -> FastAPI:
    """Create and wire the FastAPI worker + lightweight dashboard application."""
    cfg = settings or get_settings()
    setup_logging(cfg)
    db = DatabaseManager(cfg.database_path)
    db.create_all()

    engine = MigrationEngine(
        settings=cfg,
        db=db,
        publisher=publisher,
        notifier=notifier,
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
        version="1.0.0",
        description=(
            "Self-hosted internal FastAPI worker and lightweight administrator dashboard "
            "for gradual, duplicate-safe Instagram video migration."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.db = db
    app.state.engine = engine

    static_dir = Path(__file__).parent / "dashboard" / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(api_router)
    app.include_router(dashboard_router)
    return app

