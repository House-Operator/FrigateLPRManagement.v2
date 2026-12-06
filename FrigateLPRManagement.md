# FrigateLPRManagement — Architecture & Rebuild Guide

> **Audience:** an engineer rebuilding this application from scratch. It documents the current system in enough detail to recreate its behaviour, then catalogues the gaps/technical debt and prescribes a clean‑code / OOP / SOLID target architecture to build toward instead of a line‑for‑line copy.
>
> Status of the current code: functional and deployed, but with significant architectural and security debt (see Part II). **Do not port the structure verbatim** — port the behaviour, build the structure per Part III.

---

## Part I — What it is & how it works today

### 1. Purpose

A self‑hosted license‑plate‑recognition (LPR) automation. [Frigate](https://frigate.video) performs the actual plate OCR on camera streams and publishes recognition events over MQTT. This app:

1. Ingests those events, matches the plate against a database of **monitored plates** (by normalized OCR text **or** by Frigate vehicle label),
2. Records every recognition (with a camera snapshot) and an audit trail,
3. On a match, **opens a physical garage door** via a [ratgdo](https://paulwieland.github.io/ratgdo/) ESPHome cover (Security+2.0), with a cooldown and a stall auto‑recovery monitor,
4. Exposes a React SPA for plate CRUD, recognition history, manual garage control, user management, and runtime configuration of the MQTT/Frigate/ESPHome integrations.

### 2. Tech stack

| Layer | Technology |
|---|---|
| Language | Python **3.13** (backend), TypeScript (frontend) |
| Backend framework | FastAPI ≥0.141, Uvicorn |
| Persistence | PostgreSQL **16** via SQLAlchemy **2.0** async + asyncpg; Alembic migrations |
| Cache / locks | Redis **7** via `redis.asyncio` |
| Messaging | MQTT via `aiomqtt` (Eclipse Mosquitto broker) |
| Device control | `aioesphomeapi` ≥45 (ESPHome native API → ratgdo cover) |
| Auth | PyJWT (HS256) + argon2‑cffi password hashing |
| Secrets at rest | `cryptography` Fernet |
| HTTP client | httpx (Frigate snapshot fetch) |
| Logging | structlog |
| Frontend | Vite 8, React **19**, MUI v9, TanStack Query v5, React Router v7, React Hook Form + Zod, Axios |
| Runtime packaging | `uv` (backend), multi‑stage Docker; nginx serves the SPA + proxies `/api` |
| Dev tooling | ruff (lint+format), mypy (strict), pytest + pytest‑asyncio, oxlint, pre‑commit |

### 3. Architecture & layering (current)

Three nominal backend layers under `backend/app/`:

```
api/          FastAPI routers (v1), auth deps, request/response schemas
  v1/         auth, users, plates, recognitions, garage, esphome, configuration, system
domain/       "pure" core — @dataclass models + async service classes
  models/     Plate, PlateRecognition, User/Role, AuditLog, config dataclasses, normalize_plate()
  services/   RecognitionService, GarageDoorService, PlateService, AuthService
infrastructure/  adapters wrapping external systems
  database/   async engine, ORM models, repositories (plate/recognition/config/audit/user)
  redis/      client singleton, PlateCache, GarageCooldown
  esphome/    ESPHomeClient (+ module singleton & reload)
  frigate/    FrigateClient (snapshot HTTP), parse_frigate_message, FrigateMessageHandler
  mqtt/       MQTTService, snapshot_cache (in‑proc dict), topic utils
  storage/    FilesystemSnapshotStorage (+ Protocol)
core/         config (Settings), security (JWT/argon2), encryption (Fernet)
main.py       FastAPI app + lifespan wiring
```

Domain entities are plain dataclasses and repositories map ORM⇄domain — a genuinely good seam. **However**, the dependency arrow is inverted from what the folders imply: domain services import concrete infrastructure classes directly, there are **no Protocols/ABCs anywhere**, and the object graph is rebuilt per request/per MQTT message with the real singletons faked via module‑level globals. See Part II.

### 4. Data model

PostgreSQL, 8 tables (Alembic revisions 001→009; `alembic upgrade head` runs on every API container start via `entrypoint.sh`). All timestamps are timezone‑aware (`TIMESTAMPTZ`, `datetime.now(UTC)`).

| Table | Key columns | Notes |
|---|---|---|
| `users` | id PK; email UNIQUE idx; hashed_password (argon2); role ENUM `roleorm`(admin/operator/viewer) default viewer; is_active; created_at | First user bootstrapped as ADMIN (id==1, hardcoded‑protected) |
| `plates` | id PK; plate_number; normalized_plate_number UNIQUE idx; owner_name; apartment; building; enabled; allowed_labels `VARCHAR(100)[]` default `{}`; user_owner_id FK→users (nullable); created_by FK→users; created_at; updated_at | `allowed_labels` added mig 006 (seeded from `lower(owner_name)`); `user_owner_id` mig 007 |
| `plate_recognitions` | id PK; plate_id FK→plates (**nullable** since 003, to log unknown cars); plate_number; vehicle_name (mig 005); camera; recognized_at idx + composite idx `[plate_id, recognized_at]`; garage_action; garage_action_status; snapshot_id FK→snapshots ON DELETE SET NULL (009); created_at | |
| `snapshots` | id PK; recognition_id FK→plate_recognitions ON DELETE CASCADE (009); storage_path; mime_type default image/jpeg; size_bytes; created_at | **Circular FK** with plate_recognitions — see gotcha |
| `mqtt_config` | singleton row; host; port 1883; username; **password_encrypted** (Fernet); tls_enabled; client_id; enabled; updated_at | |
| `frigate_config` | singleton row; recognition_topic (ORM default `frigate/+/car`, data‑migrated to `frigate/tracked_object_update` in 004); snapshot_topic; frigate_base_url; cameras `TEXT` (JSON `[{name,min_score}]`, mig 002+008); min_score (mig 008); updated_at | |
| `esphome_config` | singleton row; host; port 6053; **api_key_encrypted** (Fernet); device_name; cover_entity_key; updated_at | |
| `audit_log` | id PK; actor_id FK→users; action; plate_number; recognition_id FK→plate_recognitions ON DELETE SET NULL (009); notes; created_at idx | actions: `garage_open_auto`, `garage_open_manual`, `garage_close_manual` |

**Redis keys:** `plate:<normalized>` → JSON `CachedPlate` (TTL 86400s); set `known_labels` (lowercased); hash `label_to_plate` (label→plate JSON); `garage:cooldown:<key>` (`SET NX EX=30`).

**Circular‑FK gotcha:** `plate_recognitions.snapshot_id ↔ snapshots.recognition_id`. Migration 001 creates `snapshots` without the FK, adds it after `plate_recognitions` exists. Deletes must `UPDATE … SET snapshot_id=NULL` first. The `ondelete` rules live only in migration 009, **not** in the ORM `ForeignKey()` definitions — so `metadata.create_all()` would **not** reproduce the cascade behaviour; the Alembic history is authoritative.

### 5. External integrations

- **Frigate → MQTT (ingest):** `MQTTService` (aiomqtt) subscribes to the recognition topic (configured `frigate/tracked_object_update`, expanded per camera) + a hardcoded `frigate/+/snapshot`‑style snapshot topic. `parse_frigate_message()` requires `type=='lpr'` and extracts `{plate, camera, name→vehicle_name, score}`. `FrigateMessageHandler.handle()` applies camera + per‑camera/global `min_score` filters and drives the recognition pipeline.
- **Frigate HTTP (snapshots):** `FrigateClient.get_snapshot(camera)` → `GET {base_url}/api/{camera}/car/snapshot.jpg` (httpx, 5s). Fallback: in‑process `snapshot_cache` dict populated from the MQTT snapshot topic when `frigate_base_url` is unset.
- **ESPHome / ratgdo (actuation):** `ESPHomeClient` wraps `aioesphomeapi.APIClient` + `ReconnectLogic`. Auto‑discovers the `CoverInfo` entity (+ a `restart` button). `open()`=`cover_command(position=1.0)`, `close()`=`position=0.0`. `get_position()`→0‑100; `get_state()`→`opening`/`closing`/`open`/`closed`/`disconnected`/`restarting`/`unknown` (Security+2.0 protocol handled entirely by ratgdo firmware; the backend only speaks the ESPHome native API on port 6053).
- **Postgres / Redis / Filesystem:** as above. Snapshots on disk at `<SNAPSHOT_DIR>/YYYY/MM/DD/recognition-<id>.jpg`.
- **Telegram:** not in this backend — the garage access notification is sent by a *separate Home Assistant automation* (`lpr.yaml`), out of scope here.

### 6. Backend components

**Domain services** (all constructor‑injected):
- `RecognitionService.process(plate_raw, camera, vehicle_name)` — the pipeline orchestrator (§7).
- `GarageDoorService` — `open(normalized, recognition_id, cooldown_key=None)`, `ensure_fully_open(plate)` (recovery state machine), `manual_open()/manual_close()`, `get_status()`. Tunables (module constants): open confirm loop 15s/1s/0.2s; recovery `_OPEN_POSITION=90`, `_STALL_GRACE=5s`, `_MAX_RECOVERY_ATTEMPTS=2`, `_MONITOR_TOTAL_TIMEOUT=35s`, `_REOPEN_ON_IDLE_STALL=False`. Single process‑wide monitor via module globals `_active_monitor`/`_recovery_tasks`.
- `PlateService` — plate CRUD with write‑through Redis cache + label‑index rebuild on every mutation.
- `AuthService` — `login`/`refresh`/`get_user_from_token`/`bootstrap_admin`.

**Infrastructure adapters:** repositories (plate/recognition/config/audit/user) mapping ORM⇄dataclass; `PlateCache`, `GarageCooldown` (fail‑open), `ESPHomeClient`, `FrigateClient`, `FrigateMessageHandler`, `MQTTService` (backoff `[1,2,4,8,16,30]`+jitter, custom `+`/`#` matcher, fire‑and‑forget handler tasks), `FilesystemSnapshotStorage`, Fernet `encryption`.

**API (all under `/api/v1`)** — role‑gated via `require_admin` ⊃ `require_operator` ⊃ `require_viewer`:

| Group | Endpoints (auth) |
|---|---|
| auth | POST `/login` (form), POST `/refresh`, POST `/logout` (no‑op), GET/PATCH `/me` |
| users | GET/POST `/users`, GET/PUT/DELETE `/users/{id}` — **admin**; id==1 protected |
| plates | GET/POST/GET/PUT/DELETE — viewer read / operator write; non‑admin scoped to own `user_owner_id` |
| recognitions | GET list, GET `/{id}`, GET `/{id}/snapshot`, DELETE (admin) |
| garage | POST `/open`, POST `/close` (operator), GET `/status`, GET `/activity` (viewer) |
| esphome | GET `/status` (operator), POST `/restart` (admin) |
| config | GET/PUT `/mqtt`, `/frigate`, `/esphome` (admin) — hot‑reloads the live singletons |
| system | GET `/status`, `/health/ready`, `/health/live` (no auth) |

**Auth model:** stateless JWT HS256. Login → access token (30 min, carries `sub`+`role`+`type=access`) + refresh token (7 days, `type=refresh`). `get_current_user` requires `type==access` and loads the live user (so deactivation is enforced for access tokens). Roles: ADMIN>OPERATOR>VIEWER.

### 7. Key flows

**Recognition pipeline — `RecognitionService.process` (13 steps):**
1. `normalize_plate(raw)` = `re.sub(r'[^A-Z0-9]','', raw.upper().strip())`.
2. `PlateCache.get(normalized)`.
3. Cache miss → `PlateRepository.get_by_normalized`; if found+enabled populate cache, else cache `{"monitored": False}` (negative cache).
4. `is_monitored` = cached plate has a non‑None `plate_id`.
5. **Label match:** if not monitored and a `vehicle_name` is present, `PlateCache.get_by_label(vehicle_name.lower())` — opens the door for a car whose Frigate label matches `owner_name`/`allowed_labels` even when OCR text didn't match.
6. `RecognitionRepository.create(...)`.
7. Snapshot: `FrigateClient.get_snapshot` (if base URL set) else in‑proc `snapshot_cache`; save to filesystem + `set_snapshot`. Failures only warn.
8. If **not** monitored → log `skipped_unmonitored`, return.
9. **Cooldown key** = `f"plate:{plate_id}"` (stable vehicle identity, so OCR variants of one car share one cooldown) else normalized text.
10. `GarageDoorService.open(normalized, recognition_id, cooldown_key)`.
11. `update_garage_status(...)` mapping `GarageResult`→`GarageActionStatus`.
12. On SUCCESS → `AuditLogRepository.record("garage_open_auto", …)`.
13. Log `recognition_processed`.

**Garage open + recovery:** `cooldown.acquire(key)` (`SET NX EX=30`; **returns True / allows open on Redis error**) → if esphome None → `NOT_CONFIGURED` → confirm loop: send `open()`, poll `get_state()` ≤15s until `opening`/`open` → spawn single process‑wide `ensure_fully_open` monitor → `SUCCESS`. The monitor polls `get_position()` to full‑open; re‑issues `open()` **only while the opener still reports `opening` but position is frozen** (comms stall), bounded to 2 re‑opens/35s; aborts on closing/returned‑to‑closed; does **not** override an idle partial stop (travel‑limit/obstruction/manual STOP) unless `_REOPEN_ON_IDLE_STALL`.

**Config hot‑reload:** admin PUT `/config/frigate` → `mqtt_service.reset_subscriptions()` + re‑subscribe + `reload()`; PUT `/config/esphome` → `esphome.reload()`; PUT `/config/mqtt` → `mqtt_service.reload()`. Secrets write‑only (GET returns `*_configured` booleans).

### 8. Frontend

Vite + React 19 + MUI SPA, served by nginx (SPA fallback + `/api/` → `api:8000` proxy). Providers: `BrowserRouter > QueryClientProvider > ThemeProvider > AuthProvider`. **Access token lives only in a JS module variable**; the **7‑day refresh token is in `localStorage`** and exchanged for an access token on load and on any 401 (single‑flight refresh interceptor in `api/client.ts`). Pages: Login, Dashboard (status + recent recognitions + garage open/close), Plates (CRUD), History (paginated recognitions + snapshot blobs), Garage (open/close + status polling 2s in‑motion/5s idle), and admin Settings (MQTT/Frigate/ESPHome/Users). Forms validated with react‑hook‑form + Zod.

### 9. Configuration & environment

From `.env` via pydantic‑settings (`extra=ignore`). App/DB/Redis/auth/storage only — **integration connection settings (MQTT/Frigate/ESPHome) live in the DB**, edited via the admin UI.

| Env var | Purpose | Default |
|---|---|---|
| `SECRET_KEY` | **JWT signing AND Fernet key source** (SHA‑256) | `dev-secret-key-change-in-production` ⚠ |
| `DATABASE_URL` | async Postgres DSN (`postgresql+asyncpg://…`) | …@localhost/frigate_lpr |
| `REDIS_URL` | Redis DSN | redis://:password@localhost:6379/0 |
| `SNAPSHOT_DIR` | snapshot files | /data/snapshots |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | bootstrap admin | `ozhe` / `change-me` ⚠ |
| `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` | token TTLs | 30 / 7 |
| `RETENTION_DAYS` | retention window | 30 — **declared but never used** ⚠ |
| `DEBUG` | SQL echo / verbose | false |
| `POSTGRES_PASSWORD` / `REDIS_PASSWORD` | compose‑level secrets | password |

### 10. Deployment, migrations & CI

**docker‑compose** services: `postgres` (16‑alpine, `pg_isready` healthcheck, volume `postgres_data`), `redis` (7‑alpine, `requirepass`, `redis_data`), `api` (build `./backend`, `depends_on` healthy postgres+redis, volume `snapshot_data:/data/snapshots`, port 8000), `frontend` (build `./frontend`, nginx, `3001:80`). `docker-compose.dev.yml` adds Mosquitto (`allow_anonymous true`) and runs only postgres/redis/mosquitto (backend/frontend run on host via `make dev`/`make dev-frontend`).

**Migrations:** `backend/entrypoint.sh` runs `uv run alembic upgrade head` then `uvicorn` — so migrations execute on **every** container start (no separate deploy gate, no multi‑replica safety).

**CI (GitHub Actions):** `backend-lint` (`ruff check app/`, `ruff format --check app/`, `mypy app/`), `backend-unit` (`pytest tests/unit`), `backend-integration` (postgres+redis+mosquitto services, `alembic upgrade head`, `pytest tests/integration`), `frontend-build` (`npm ci && npm run build`). **No coverage gate; e2e tests exist but are not run; frontend is not linted or tested in CI.**

**From‑zero bring‑up:** `cp .env.example .env` and set secrets → `make up` → open `http://localhost:3001`, log in as admin, configure MQTT/Frigate/ESPHome in Settings.

---

## Part II — Gaps & technical debt (ranked)

Findings from an adversarial audit of the current code, by dimension. Severity reflects impact on correctness/safety/maintainability. **Several are safety‑relevant because this opens a physical door reachable over a tunnel.**

### Critical

| # | Area | Problem | Fix direction |
|---|---|---|---|
| C1 | Security | **`SECRET_KEY` defaults to a public in‑repo string and is never validated.** With HS256, anyone who knows the default can forge `{sub:1, role:admin}` and open the door. | Required secret, no default; fail‑fast startup validator; prefer asymmetric (RS256/EdDSA). |
| C2 | Security | **Bootstrap admin ships `change-me` / `ozhe`**; `.env.example` hardcodes it; no forced reset. | No default password; one‑time generated or invite flow; force reset on first login. |
| C3 | Reliability/Safety | **Cooldown fails OPEN** — `acquire()` returns True on any Redis error. It is the only dedup against the fire‑and‑forget MQTT concurrency; Redis down = every OCR frame re‑commands the door. | Fail **safe** (deny) for an actuator; explicit, tested `FailMode`. |
| C4 | Reliability | **Door is actuated inside a long (~20s) DB transaction** (open poll + 5s snapshot fetch before commit). A crash/cancel after the physical open but before commit → door open, no DB record. Also exhausts the connection pool under bursts. | Record intent + commit first (short tx); actuate via idempotent outbox/command handler; never hold a session across device/HTTP I/O. |
| C5 | Reliability | **MQTT handler tasks are fire‑and‑forget, unbounded, orphaned on shutdown/reload.** No concurrency cap, no ordering, no exception retrieval, no drain — a burst spawns unbounded handlers racing the one door; shutdown tears down tasks mid‑transaction. | Structured concurrency: bounded worker queue/TaskGroup, per‑identity ordering, retrieve every exception → retry/dead‑letter, graceful drain. |
| C6 | Architecture | **Systemic DIP violation** — domain services import concrete infra (Redis/SQLAlchemy/httpx/filesystem); **no Protocol/ABC exists**. The "domain" is domain in name only; nothing is swappable or testable without the real infra. | Ports & adapters: Protocol ports in domain, concretes in infra, import‑linter contract. |
| C7 | Architecture | **Per‑message/per‑request object construction + module‑global "singletons."** `GarageDoorService` is rebuilt per event, so the single‑door invariant can't live on any object — it was pushed into module globals. No composition root. | One composition root (DI container in lifespan); long‑lived singletons with explicit lifetimes. |

### High

- **Security:** at‑rest encryption key = `SHA‑256(SECRET_KEY)` (one secret for two purposes; rotating it breaks all stored MQTT/ESPHome secrets, no key‑id/versioning); refresh token in `localStorage` + **no security headers/CSP** (XSS = 7‑day door control); **no rate limiting** on login or garage open (`manual_open` even bypasses cooldown).
- **Reliability:** broad `except Exception` everywhere collapses transient/permanent/malformed into benign defaults (several fail open); **no per‑call device timeouts** (a hung ESPHome call stalls the handler past the wall‑clock bound); **score defaults to 1.0** so a payload missing `score` passes any threshold; parse failures silently drop 100% of events; `reset_subscriptions()` on a Frigate config edit **silently drops the snapshot handler**; all shared state is per‑process globals → **multi‑worker duplicates door opens**.
- **Architecture/Clean‑code:** `GarageDoorService` is a god‑object (cooldown + retry loop + monitor registry + state machine + manual control + status); `RecognitionService.process` is a ~110‑line multi‑responsibility method; **data crosses layers as `dict[str,Any]`** with duplicated hand‑built mappers and magic keys; `esphome_client` is untyped with a stringly‑typed state contract; function‑local imports paper over circular deps; `PlateService.update(**kwargs)` has a `X or existing.X` **falsy‑value bug** (empty string/list silently reverts).
- **Testing/Ops:** `RETENTION_DAYS` enforced by **nothing** — recognitions/snapshots grow until the disk fills; the single‑process assumption behind the recovery guard is undocumented and unenforced; **no coverage gate**; **frontend entirely untested**, not even linted in CI.

### Medium / Low (selected)

- `open()` reports SUCCESS + audits `garage_open_auto` when the door is only cracked (`position>5%`="open"); snapshot cache is unbounded, un‑TTL'd, camera‑keyed (not event‑keyed → stale image can attach to a new recognition) and per‑process; Redis client has no pool limits/timeouts; MQTT backoff resets on any successful TCP connect (tight loop under flapping); lifecycle start/stop/reload unlocked and racy; ESPHome client swapped to `None` during reload while in‑flight ops hold the old ref.
- Snapshot endpoint **IDOR** (no per‑owner check, unlike `get_recognition`); logout is a no‑op and tokens aren't revocable; no password strength policy; filesystem storage has no path‑containment guard; unauthenticated `/system/status` leaks backend/device reachability; Postgres/Redis ports published to the host; CORS hardcoded + wildcard methods with credentials; `verify_password` only catches mismatch (malformed hash → 500); admin invariant encoded as magic `user_id==1`; MQTT TLS not configurable.
- Pagination `total` = page length, not real count; duplicated config CRUD × 3 and `_to_response` mappers; audit action names are free‑floating strings; tunables scattered across 5 files as module constants; duplicated literal defaults; dead/misleading `snapshot_topic` field (subscription is hardcoded); `recognition_topic` default differs between ORM and domain/API; `UserRepository.count()` loads all rows.

---

## Part III — Target architecture for the rewrite

Build toward this rather than copying Part I. The guiding principles, then the concrete shape.

### Principles

1. **Ports & adapters (hexagonal).** The domain defines `Protocol` ports (`GarageCoverPort`, `PlateCachePort`, `CooldownPort`, `SnapshotProviderPort`, `PlateRepositoryPort`, `RecognitionRepositoryPort`, `AuditLogPort`, `UnitOfWork`). Infrastructure implements them (`EsphomeCover`, `RedisPlateCache`, …). Enforce *domain must not import `app.infrastructure.*`* with `import-linter`.
2. **One composition root, explicit lifetimes.** A `Container` built in the FastAPI lifespan constructs the graph **once**: **singletons** (the `GarageController` owning the one door, the ESPHome connection, caches, MQTT, a task supervisor), **request‑scoped** (DB session + repositories + unit‑of‑work), **transient** (use‑case orchestrators). Delivered via `Depends`/`app.state` — **no module globals**.
3. **One owned instance per physical resource.** The single door, its `asyncio.Lock`, its cooldown, and its recovery monitor are **instance fields on one long‑lived `GarageController`**. Manual and automatic opens go through one serialized command path.
4. **Typed value objects, never `dict[str,Any]` across layers.** `CachedPlate`, `DoorSnapshot`(position + `DoorState` enum + connected), `CoverStatus`, `FrigateEvent`, `AuditAction` enum, `GarageTuning`, and `Result`/typed‑error outcomes. The adapter returns structured state; the **domain** decides "fully open" from an owned threshold.
5. **Short, single‑purpose methods** separating *read the world* (I/O) → *decide* (pure policy) → *act*. The recovery decision becomes a pure `decide(snapshot, history) -> RecoveryAction{WAIT,DONE,ABORT,REOPEN}` unit‑tested with no I/O; the pipeline becomes `resolve → record → capture → open → record outcome` across small collaborators (`PlateResolver`, `RecognitionRecorder`, `GarageController`).
6. **Fail safe, never fail open.** When a guard that protects the actuator is unavailable (Redis cooldown, device feedback, parse validation), **deny or degrade conservatively** — the default must never be "open the door." Make the fail‑mode explicit config.
7. **Record intent, then act (outbox).** Commit the DB decision in a short transaction, then actuate via an idempotent (per Frigate event id) command handler that updates status in its own short transaction. Never hold a DB session across device/network I/O.
8. **Structured concurrency.** One supervised `TaskGroup`/bounded worker pool fed by a queue, per‑identity ordering, backpressure, every task's exception retrieved → retry/dead‑letter, single graceful drain on shutdown. Timeouts (`asyncio.timeout`) on every external call; backoff that only resets after a connection is confirmed stable.
9. **Secure by default / fail closed.** No secret has a usable default; a `model_validator` refuses to boot (crash‑loop) when any secret is missing/weak/placeholder outside debug. Separate signing key from a dedicated, versioned encryption key (MultiFernet). Refresh token in an httpOnly+Secure+SameSite cookie, short access token in memory, rotating one‑time refresh with reuse detection, a `token_version`/`jti` bumped on logout/password‑change/deactivation. Rate‑limit login + garage endpoints as middleware. One centralized object‑level authz function reused by every plate/recognition/snapshot endpoint. Path‑containment (or id‑derived paths) in storage. Security headers + strict CSP; drop host‑published DB/Redis ports; authenticate component‑status endpoints; environment‑driven CORS.
10. **Observability & ops.** `/health/ready` checks MQTT + ESPHome + DB + Redis (503 when a critical dep is down, surfacing the degraded‑guard condition); metrics on dropped/malformed events and door commands; a correlation id per event; structured error logs **with tracebacks**. A real `RetentionService.purge(now)` on a scheduler (and manual admin endpoint) actually enforces `RETENTION_DAYS`.
11. **Testing.** A real pyramid: pure‑policy unit tests (recognition resolution, recovery decisions) with fakes — **no monkeypatching module globals**; integration tests on repos/adapters; an e2e happy path **run in CI**; a concurrency test asserting two simultaneous opens produce exactly one physical OPEN + one monitor. Coverage gate (`--cov-fail-under`, high on domain/services). Frontend: Vitest + Testing Library + a Playwright happy path; lint+typecheck+test+coverage wired into CI.
12. **Keep what's already good.** The dataclass domain entities and ORM⇄domain mapping are the right instinct — extend that discipline (typed boundaries, thin edge adapters) to Redis, ESPHome, Frigate, and the API layer.

### Target module shape (illustrative)

```
domain/
  models/            Plate, PlateRecognition, User, AuditLog (dataclasses) + value objects
  value_objects/     DoorSnapshot, DoorState(enum), CoverStatus, CachedPlate, FrigateEvent,
                     AuditAction(enum), GarageTuning, CooldownOutcome, Result/errors
  ports/             GarageCoverPort, PlateCachePort, CooldownPort, SnapshotProviderPort,
                     *RepositoryPort, UnitOfWork  (Protocols)
  policies/          score/camera filter, "fully open" threshold, recovery decide() (pure)
  services/          PlateResolver, RecognitionRecorder, GarageController, IngestRecognition
infrastructure/      EsphomeCover, RedisPlateCache, RedisCooldown, SqlAlchemy*Repository,
                     FrigateSnapshotProvider(+MqttCache fallback), MqttIngest, TaskSupervisor
app/                 composition root (Container), FastAPI deps, routers, schemas
core/                settings (required secrets + validator), security (asymmetric JWT),
                     encryption (dedicated versioned key), observability (metrics, logging)
```

### Suggested rebuild order

1. **Core & config** — Settings with *required* secrets + fail‑fast validator; asymmetric JWT + argon2; dedicated versioned encryption key; structured logging + metrics scaffolding.
2. **Domain** — dataclass entities, value objects, enums, `normalize_plate`, ports (Protocols), pure policies (filter, fully‑open, recovery `decide`). Unit‑test the policies in isolation.
3. **Persistence** — async engine, ORM models **with `ondelete` in the model**, Alembic baseline matching the final schema (001→009 collapsed, circular‑FK handled), repositories implementing the ports, Unit‑of‑Work, `RetentionService`.
4. **Infra adapters** — `RedisPlateCache`/`RedisCooldown` (**fail‑closed**, pooled, timeouts), `EsphomeCover` (typed `DoorSnapshot`, per‑call timeouts), `FrigateSnapshotProvider` (event‑id‑correlated, TTL), `MqttIngest` (bounded queue + supervisor + dead‑letter), `TaskSupervisor`.
5. **Domain services** — `GarageController` (single owned instance: lock + cooldown + command + recovery monitor), `PlateResolver`, `RecognitionRecorder`, `IngestRecognition` use‑case (record‑then‑act/outbox).
6. **Composition root + API** — Container in lifespan; routers depending on ports via `Depends`; centralized authz; rate‑limit + security‑header middleware; `/health/ready`.
7. **Frontend** — same feature set; httpOnly‑cookie refresh; tests.
8. **CI/ops** — coverage gates, run e2e, frontend lint/test, migration discipline (separate deploy step or advisory‑lock guard), secrets from a manager, ops runbook (single‑ingest‑writer topology, backup/restore).

---

*Generated 2026‑11‑29 from an automated architecture map + adversarial audit of the codebase at this revision. Part I reflects the code as built; Parts II–III are recommendations, not yet implemented.*
