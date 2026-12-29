FROM python:3.12.16-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

# Install FFmpeg (includes ffprobe), SQLite CLI, and curl for healthchecks
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg sqlite3 curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user (uid 1000) and prepare persistent volume mount point
RUN groupadd -g 1000 worker && \
    useradd -u 1000 -g 1000 -m -s /bin/sh worker && \
    mkdir -p /app /data/database /data/imports /data/media/pending /data/media/processed /data/media/failed /data/credentials /data/logs /data/backups && \
    chown -R worker:worker /app /data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && pip check

COPY --chown=worker:worker app /app/app
COPY --chown=worker:worker migrations /app/migrations
COPY --chown=worker:worker alembic.ini /app/alembic.ini
COPY --chown=worker:worker scripts /app/scripts
RUN chmod +x /app/scripts/*.sh

USER worker

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
