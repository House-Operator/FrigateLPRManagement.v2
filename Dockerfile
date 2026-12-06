# syntax=docker/dockerfile:1.9
# ---------------------------------------------------------------------------
# Multi-stage build. Builder resolves the locked venv; runtime is a slim image
# with only the venv + app (no uv, no build tools, non-root).
# ---------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# 1) Dependencies only (cached unless pyproject/uv.lock change).
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# 2) Project source, then install the project itself.
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    APP_ENV=prod

# Non-root runtime user. Pinned UID/GID so a shared snapshot PVC has consistent
# ownership across the web/ingest/retention pods in the k8s split topology, and
# so pod securityContext runAsUser/fsGroup can target a known id.
RUN groupadd --system --gid 1001 app && useradd --system --uid 1001 --gid app --home /app app

WORKDIR /app
COPY --from=builder --chown=app:app /app /app
COPY --chown=app:app docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh && mkdir -p /data/snapshots && chown -R app:app /data /app

USER app
EXPOSE 8000
VOLUME ["/data/snapshots"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live').status==200 else 1)"]

ENTRYPOINT ["entrypoint.sh"]
CMD ["lpr-web"]
