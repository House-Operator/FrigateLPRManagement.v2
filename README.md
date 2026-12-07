# FrigateLPRManagement v2

Self-hosted **license-plate-recognition garage automation**, all-Python rewrite.
[Frigate](https://frigate.video) does the plate OCR and publishes recognition
events over MQTT; this app matches plates against a monitored list, records every
recognition with a snapshot, and **opens a physical garage door** (a
[ratgdo](https://paulwieland.github.io/ratgdo/) ESPHome cover) on a match — with a
fail-safe cooldown and a stall auto-recovery monitor.

> **Safety-relevant.** This opens a physical door reachable over a tunnel. The
> architecture is **fail-safe** and **secure-by-default** by construction — see
> [`FrigateLPRManagement.v2.md`](./FrigateLPRManagement.v2.md) for the full spec
> and [`FrigateLPRManagement.md`](./FrigateLPRManagement.md) for the v1 behaviour
> being preserved and its audited gaps.

## Highlights

- **Ports & adapters (hexagonal)** with a single DI composition root
  ([`app/container.py`](app/container.py)); `domain` imports no framework or
  infrastructure (enforced by `import-linter`).
- **Fail-CLOSED cooldown** — a Redis outage denies the actuator instead of
  re-commanding the door on every OCR frame (v1 C3).
- **Record-intent-then-act (outbox)** — the door is never actuated inside a DB
  transaction; opens are idempotent per Frigate event id (v1 C4).
- **Typed value objects everywhere** — no `dict[str, Any]` across layers.
- **Secure by default** — no usable secret defaults; a fail-fast validator
  refuses to boot on weak/placeholder secrets outside dev; server-side sessions
  (no browser-stored tokens); security headers + CSP; rate limiting.
- **Single-writer** ingest + one owned `GarageController` (lock + cooldown +
  one recovery monitor as instance state).
- **100% Python**, UI included (NiceGUI) — no Node/TypeScript/nginx toolchain.

## Tech stack

Python 3.13 · FastAPI + Uvicorn · NiceGUI (UI) · SQLAlchemy 2 async + asyncpg ·
PostgreSQL 16 · Redis 7 · aiomqtt · aioesphomeapi · Alembic · argon2 · Fernet
(MultiFernet) · structlog + prometheus-client · APScheduler · uv · ruff ·
mypy-strict · import-linter · pytest.

## Running locally

```bash
cp .env.example .env            # then edit secrets (see below)
make services                   # postgres + redis + mosquitto (dev, host-exposed)
make dev                        # migrate + run the app on the host (hot reload)
# open http://localhost:8000  (UI)  ·  http://localhost:8000/api/docs  (API; dev only)
```

Generate real secrets for `.env`:

```bash
python -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print('ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

For local dev set `APP_ENV=dev` and `COOKIE_SECURE=false`. The first boot creates
the admin user; if `ADMIN_PASSWORD` is unset a one-time password is printed to the
logs and a reset is forced on first login.

## Running with Docker Compose

```bash
cp .env.example .env            # set POSTGRES_PASSWORD, REDIS_PASSWORD, SECRET_KEY, ENCRYPTION_KEY
docker compose up --build -d    # app (FastAPI + NiceGUI + ingest + scheduler) + postgres + redis
# open http://localhost:3001
```

The app port is published on **loopback only** (`APP_BIND`, default `127.0.0.1`) —
put a TLS-terminating reverse proxy in front, and set `FORWARDED_ALLOW_IPS` to the
proxy's address so login throttling sees real client IPs. Postgres and Redis ports
are **not** published to the host (surface minimization); images are pinned by digest. Migrations run (advisory-locked) from the app container entrypoint.
Then configure MQTT / Frigate / ESPHome in the admin UI (Settings) or via
`PUT /api/v1/config/*`.

## Security posture (defaults)

- **Passkeys gate privileged actions.** Password-only sessions are read-only; operator/admin
  actions (garage control, settings, users) need a passkey session
  (`REQUIRE_PASSKEY_FOR_PRIVILEGED=true`). Sign in with the password, enrol a passkey on the
  Account page, then sign in with it. Passkeys require user verification; passkeys registered
  before this was enforced may need re-enrolling.
- **Server-side sessions** (Redis): revoked on logout and password change; a fresh session id
  is issued at login — for the UI the whole session cookie, NiceGUI's browser id included, is
  replaced through a single-use, browser-bound hand-off (`/auth/establish`). Logins are throttled per account+IP, per IP, and per account.
- **Outbound targets** (MQTT/ESPHome/Frigate) may not be loopback, link-local/metadata,
  unspecified, multicast or reserved addresses; LAN (RFC1918) is allowed.
- `/metrics` needs `Authorization: Bearer $METRICS_TOKEN` (404 when unset); `/health/*` are
  minimal; interactive API docs are off outside dev (`DOCS_ENABLED`).
- Production refuses to boot with weak/placeholder secrets or database/Redis passwords.
- Helm: `networkPolicy.enabled` defaults on (restricts app egress to DNS, datastores and the
  LAN); `httpRoute.hostname` is required; see `values.yaml` for `app.trustedProxies`.

See [SECURITY.md](SECURITY.md) for reporting and release-verification details.

## Configuration

All app/DB/Redis/auth/tuning settings come from the environment
(see [`.env.example`](./.env.example)); **integration connection settings
(MQTT / Frigate / ESPHome) live in the DB** and are edited via the admin UI.
Garage tuning knobs that were hardcoded in v1 are now settings
(`GARAGE_OPEN_POSITION`, `COOLDOWN_TTL_S`, `COOLDOWN_FAIL_MODE`, …).

## Plate import / export & Frigate sync

Admin only (UI: **Plates** page; API: `/api/v1/plates/...`).

**JSON** — `GET /plates/export` downloads every plate with its labels;
`POST /plates/import[?overwrite=true]` takes that document as the request body.
Input is untrusted: size-capped (2 MiB / 10 000 plates), strictly schema-validated
(unknown fields, wrong types, control characters, over-long values are rejected),
and **all-or-nothing** — if anything is invalid nothing is imported and the error
never echoes the offending value. Plates are matched on their *normalized* number,
so re-importing never duplicates; by default an existing plate only gains labels
(`overwrite=true` replaces its fields). Afterwards the import is also reconciled with
Frigate (the same deduplicating sync, shown in the result); pass `sync_frigate=false` /
untick the UI switch to skip that. The import never fails because Frigate is down. Convert a v1 CSV with
`uv run python scripts/csv_to_plates_json.py v1_plates.csv plates.json`.
**Plate files hold real owner data and are gitignored (`/plates*.json`) — never commit them.**

**Frigate `lpr.known_plates`** — a plate's `allowed_labels` are the *names* under
`known_plates` in Frigate's config. Requires **Settings → Frigate → base URL**; saving
that setting is rejected unless Frigate answers and its config API (`/api/config/raw`)
is readable. Optionally on start-up (opt-in: `FRIGATE_SYNC_ON_STARTUP=true`, or Helm
`app.frigate.syncOnStartup`; ingest workload only, retried while Frigate boots) and on demand (`POST /plates/frigate/{sync,import,export}`)
the app imports Frigate's plates into the DB, then adds DB plates that Frigate lacks.

- Additive and deduplicated: nothing already in Frigate's config is removed or rewritten
  (comments, ordering and other sections are preserved; a missing `lpr` / `known_plates`
  is created). Deletions do not propagate in either direction.
- Only enabled, labelled plates are exported. Non-plain Frigate entries (e.g. regexes) are
  left untouched and not imported.
- `FRIGATE_CONFIG_SAVE_OPTION=saveonly` (default) writes Frigate's config file; set
  `restart` to also restart Frigate — only when plates were actually added.
- Frigate must expose the config API without auth (e.g. internal port 5000).

## Testing & quality gates

```bash
make check        # ruff + mypy-strict + import-linter + pytest (everything CI runs)
make test-unit    # fast pure-policy / service unit tests (no I/O)
make test-integration   # needs postgres + redis
```

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml), all actions SHA-pinned):
lint + format-check, mypy-strict, import-linter contracts, unit tests with a
coverage gate, integration + e2e against service containers, and a Docker image
build.

## Architecture

```
app/
  domain/        models · values · ports (Protocols) · policies (pure) · services
  infrastructure/ db (ORM+repos+UoW) · redis · esphome · frigate · mqtt · tasks · storage
  interfaces/    api (FastAPI routers) · ui (NiceGUI pages)
  core/          settings · security · encryption · observability
  container.py   composition root   ·   main.py / ingest.py / retention.py  entrypoints
```

The domain defines `Protocol` ports; infrastructure implements them; the arrow
always points inward. The same image runs three commands (`lpr-web`,
`lpr-ingest`, `lpr-retention`) for the Kubernetes web/ingest split described in
the spec — Compose runs everything in the one `app` process.
