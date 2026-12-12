# syntax=docker/dockerfile:1
FROM python:3.12-slim

# Copy official uv binary (pinned explicitly to match installed uv 0.13.13)
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /usr/local/bin/

# Runtime & uv deterministic build settings
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/tmp/uv-cache \
    DB_PATH=/data/spacerace.sqlite \
    SPACERACE_DB_PATH=/data/spacerace.sqlite \
    SPACERACE_LOCAL_DB_PATH=/tmp/spacerace.sqlite \
    SPACERACE_BACKUP_DIR=/data/backups \
    STATUS_HOST=0.0.0.0 \
    STATUS_PORT=8080

# Minimal OS libraries required by scientific/solver wheels (HiGHS/SciPy/DuckDB) & TLS
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Create dedicated non-root runtime user and persistent /data mount point for SQLite WAL
RUN groupadd --system --gid 10001 appuser \
    && useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/appuser --shell /usr/sbin/nologin appuser \
    && mkdir -p /app /data /tmp/uv-cache \
    && chown -R appuser:appuser /app /data /tmp/uv-cache

WORKDIR /app

# 1. Install frozen third-party dependencies first for layer caching
COPY --chown=appuser:appuser pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# 2. Copy application source & configs, then install project strictly from uv.lock
COPY --chown=appuser:appuser src ./src
COPY --chown=appuser:appuser configs ./configs
RUN uv sync --frozen --no-dev \
    && chown -R appuser:appuser /app /data /tmp/uv-cache

# Prevent any network lookups when uv run executes inside the container
ENV UV_OFFLINE=1

VOLUME ["/data"]
EXPOSE 8080

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3); sys.exit(0 if 200 <= r.status < 300 else 1)"]

CMD ["uv", "run", "--frozen", "--no-dev", "python", "-m", "swarm_rocket.spacerace.daemon"]
