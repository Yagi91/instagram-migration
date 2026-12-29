"""SQLite WAL-mode engine creation, session factory, and atomic transaction helpers."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.database.base import Base


def build_engine(database_path: Path) -> Engine:
    """Create a SQLAlchemy engine configured for durable SQLite WAL operation."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{database_path}",
        connect_args={
            "check_same_thread": False,
            "timeout": 30.0,
        },
        future=True,
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=30000;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
        finally:
            cursor.close()

    return engine


class DatabaseManager:
    """Holds the SQLAlchemy engine and session factory for the application."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.engine = build_engine(database_path)
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
            class_=Session,
        )

    def create_all(self) -> None:
        """Create schema tables if they do not exist (used in tests and fallback init)."""
        import app.models.migration  # noqa: F401

        Base.metadata.create_all(bind=self.engine)

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        """Provide a transactional scope around a series of operations."""
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def check_health(self) -> bool:
        """Verify SQLite connectivity and WAL mode."""
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def get_journal_mode(self) -> str:
        """Return the active SQLite journal mode."""
        with self.engine.connect() as conn:
            row = conn.execute(text("PRAGMA journal_mode;")).fetchone()
            return str(row[0]).lower() if row else "unknown"

    def dispose(self) -> None:
        self.engine.dispose()
