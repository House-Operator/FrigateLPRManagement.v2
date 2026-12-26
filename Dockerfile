# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# ---------------------------------------------------------------------------
# Multi-stage build. Builder resolves the locked venv; runtime is Google
# distroless python3 (debian 13): no shell, no pip/apt, minimal attack surface,
# non-root. Base images are pinned by digest — Dependabot (.github/dependabot.yml) keeps them fresh.
# ---------------------------------------------------------------------------
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS builder

# uv, pinned by digest.
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /usr/local/bin/uv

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

# Re-point the venv interpreter at the runtime image's Python
# (/usr/bin/python3.13 in distroless/python3-debian13) so it stays valid after
# the copy — both are CPython 3.13 (same cp313 ABI, so wheels stay compatible).
# Also pre-create the writable snapshot dir (distroless has no shell at runtime).
RUN set -eux; \
    ln -sf /usr/bin/python3.13 /app/.venv/bin/python; \
    ln -sf /usr/bin/python3.13 /app/.venv/bin/python3; \
    ln -sf /usr/bin/python3.13 /app/.venv/bin/python3.13; \
    sed -i 's|^home = .*|home = /usr/bin|' /app/.venv/pyvenv.cfg; \
    mkdir -p /data/snapshots

# ---------------------------------------------------------------------------
FROM gcr.io/distroless/python3-debian13@sha256:d8a7b1a5a8bacc87574b8e37fafaa834f87acfca20ee2cbeddda6f4c8fa4764d AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:/usr/bin:$PATH" \
    HOME=/app \
    APP_ENV=prod

WORKDIR /app
# Numeric UID 1001 matches the chart's securityContext runAsUser/fsGroup and
# keeps shared-PVC ownership consistent across the split web/ingest/retention
# pods. Distroless has no useradd; a numeric USER needs no /etc/passwd entry.
COPY --from=builder --chown=1001:1001 /app /app
COPY --from=builder --chown=1001:1001 /data /data

USER 1001:1001
EXPOSE 8000
VOLUME ["/data/snapshots"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live').status==200 else 1)"]

# Shell-free entrypoint (distroless has no shell); mirrors the old entrypoint.sh.
ENTRYPOINT ["python", "-m", "app.entrypoint"]
CMD ["lpr-web"]
