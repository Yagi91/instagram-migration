"""Structured logging configuration with automatic secret redaction."""

from __future__ import annotations

import logging
from logging.handlers import TimedRotatingFileHandler
import re
from typing import Iterable

from app.core.config import Settings

_TOKEN_PATTERNS = [
    re.compile(r"(access_token=)([^&\s\"']+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
    re.compile(r"(OAuth\s+)([A-Za-z0-9._~+/=-]{16,})", re.IGNORECASE),
    re.compile(r"(Apikey\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
    re.compile(r"(bot)([0-9]+:[A-Za-z0-9_-]+)", re.IGNORECASE),
]


def sanitize_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Remove configured secret values and common token query patterns from text."""
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(r"\1[REDACTED]", result)
    return result


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts credentials before records are emitted."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = list(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_text(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: sanitize_text(v, self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    sanitize_text(a, self._secrets) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


def setup_logging(settings: Settings) -> None:
    """Configure root logger with stdout and daily rotating file handler."""
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = settings.logs_dir / "worker.log"

    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    redactor = SecretRedactingFilter(settings.sensitive_values())

    root = logging.getLogger()
    root.setLevel(level)
    # Remove old handlers to prevent duplicates on reload/tests
    for h in list(root.handlers):
        root.removeHandler(h)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)
    root.addHandler(stream_handler)

    try:
        file_handler = TimedRotatingFileHandler(
            filename=str(log_file),
            when="midnight",
            interval=1,
            backupCount=settings.log_retention_days,
            encoding="utf-8",
            utc=True,
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        root.addHandler(file_handler)
    except OSError:
        # In read-only test setups, stdout logging remains active.
        pass
