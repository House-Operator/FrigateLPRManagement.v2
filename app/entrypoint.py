"""Shell-free container entrypoint for the distroless runtime image.

Mirrors the previous ``docker/entrypoint.sh``: optionally run the advisory-locked
database migrations (in-process), then exec the given command. Implemented in
Python because the distroless image ships no shell. Migrations are serialized by
a Postgres advisory lock (see ``app/db_migrate.py``), so running them here is
safe even if more than one container starts at once. In Kubernetes migrations
run in the chart's migrate Job and ``RUN_MIGRATIONS`` is ``false`` for app pods.
"""

from __future__ import annotations

import os
import sys

from app.db_migrate import run as run_migrations


def main() -> None:
    cmd = sys.argv[1:]
    if os.environ.get("RUN_MIGRATIONS", "true").lower() == "true":
        print("[entrypoint] running database migrations...", flush=True)
        run_migrations()
    if not cmd:
        raise SystemExit("[entrypoint] no command provided")
    print(f"[entrypoint] starting: {' '.join(cmd)}", flush=True)
    # Replace this process with the trusted container CMD (from the image spec).
    os.execvp(cmd[0], cmd)  # noqa: S606


if __name__ == "__main__":
    main()
