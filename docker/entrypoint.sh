#!/usr/bin/env bash
# Entrypoint: run the advisory-locked migration step, then exec the given command.
# Migrations are serialized by a Postgres advisory lock (see app/db_migrate.py),
# so running them here is safe even if more than one container starts at once.
set -euo pipefail

if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
    echo "[entrypoint] running database migrations..."
    python -m app.db_migrate
fi

echo "[entrypoint] starting: $*"
exec "$@"
