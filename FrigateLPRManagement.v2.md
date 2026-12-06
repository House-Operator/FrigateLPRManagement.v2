# FrigateLPRManagement — v2 Architecture & Build Spec

> **Audience:** an engineer building **v2 from scratch**. v2 is an all‑Python rewrite (backend **and** UI), closing every gap catalogued in the v1 audit and optimized for correctness, safety, and maintainability.
>
> **Relationship to v1:** this supersedes `FrigateLPRManagement.md` (which documents the *as‑built* v1 and its debt). Read v1 Part I for the behaviour to preserve and Part II for the gaps; this document is the target. Where v2 deliberately differs from v1 behaviour, it is called out.
>
> **Two headline changes in v2:** (1) **the frontend is Python** — no Node/TypeScript/React/Vite/nginx toolchain; (2) the architecture is **ports‑and‑adapters with a DI composition root**, **fail‑safe**, and **secure‑by‑default**, so the Part II findings are closed by construction, not patched.

---

## 1. Goals & non‑goals

**Goals**
- 100% Python stack (UI included); one language, one toolchain, one test runner.
- Close **all** v1 gaps (see the traceability matrix, §13). Safety‑critical ones (fail‑open cooldown, door‑in‑transaction, forged‑admin) are closed structurally.
- Clean code / OOP / SOLID: typed boundaries, small single‑purpose units, dependency inversion, no module‑global state.
- Optimize: fewer moving parts (one app process + Postgres + Redis), async throughout, bounded concurrency, proper indexes/pooling, server‑push UI instead of polling where it helps.
- Preserve v1 behaviour that works: the recognition→match→open pipeline, label matching, per‑vehicle cooldown dedup, the garage stall auto‑recovery semantics, plate/recognition/user/config features.

**Non‑goals**
- Plate OCR itself (Frigate does it; LPR *latency* is tuned in Frigate config, out of this app's scope).
- The Home Assistant `lpr.yaml` automation / Telegram notification (external).
- Horizontal multi‑replica of the ingest consumer (v2 is single‑writer by design; §9 explains how to scale later).

---

## 2. Tech stack (all Python)

| Concern | v2 choice | Why |
|---|---|---|
| Language | **Python 3.13** everywhere | single language incl. UI |
| Web/API | **FastAPI** + Uvicorn | async, typed, OpenAPI |
| **UI** | **NiceGUI** (mounted on the same FastAPI app) | Python‑only components, websocket live‑push (ideal for garage status/position + recognition feed), server‑side sessions (no browser‑stored tokens), ships its own assets → **no Node build** |
| ORM / DB | SQLAlchemy 2.0 async + asyncpg, **PostgreSQL 16** | keep v1's good ORM⇄domain seam |
| Migrations | Alembic (single advisory‑locked deploy step) | safe under restarts |
| Cache / locks / rate‑limit | Redis 7 (`redis.asyncio`) | plate cache, cooldown, single‑flight door lock, login/door throttles |
| Messaging | `aiomqtt` | Frigate ingest |
| Device | `aioesphomeapi` | ratgdo cover |
| Auth | server‑side sessions (httpOnly cookie) for the UI; JWT only if a machine API is needed; argon2 hashing | kills the localStorage‑token gap |
| Secrets at rest | `cryptography` Fernet with a **dedicated, versioned** key (MultiFernet) | separate from signing key |
| Scheduling | APScheduler (or a lifespan task) | retention purge |
| Observability | structlog + `prometheus-client` + OpenTelemetry (optional) | metrics + ready probe |
| Tooling | uv, ruff (lint+format), mypy‑strict, pytest + pytest‑asyncio + coverage gate, import‑linter, pre‑commit | one toolchain for the whole repo |

**UI framework rationale.** NiceGUI is chosen because it lives *inside* the FastAPI process, pushes updates over a websocket (so the Garage page reflects live door position/state without client polling), gives server‑rendered components (tables, forms, dialogs) written only in Python, and uses a **server‑side session** so no credential is ever stored in the browser. **Alternatives considered:** *HTMX + Jinja2 + FastAPI* — the leanest, zero‑build, maximally transparent option; pick it if you prefer classic server‑rendered pages over NiceGUI's reactive model (it still needs 2–5s polling for live status). *Reflex* and *Streamlit* were rejected: Reflex compiles to Next.js and needs a Node/Bun build (reintroduces the JS toolchain v2 is removing); Streamlit is a data‑app tool, poor for multi‑page authenticated CRUD + admin. The domain/infrastructure layers are UI‑agnostic, so the UI choice is swappable without touching the core.

---

## 3. Architecture — ports & adapters + composition root

```
app/
  domain/
    models/        Plate, PlateRecognition, User, AuditLog (frozen dataclasses)
    values/        DoorSnapshot, DoorState(enum), CoverStatus, CachedPlate, FrigateEvent,
                   AuditAction(enum), GarageTuning, CooldownOutcome, Result/typed errors
    ports/         Protocols: GarageCoverPort, PlateCachePort, CooldownPort,
                   SnapshotProviderPort, PlateRepoPort, RecognitionRepoPort,
                   AuditPort, UnitOfWork, Clock
    policies/      pure functions: event_filter(), fully_open?(), recovery.decide()
    services/      PlateResolver, RecognitionRecorder, GarageController, IngestRecognition,
                   AuthService, PlateService, RetentionService
  infrastructure/  adapters implementing ports:
                   EsphomeCover, RedisPlateCache, RedisCooldown, RedisRateLimiter,
                   SqlAlchemy{Plate,Recognition,Audit,User}Repo, SqlAlchemyUnitOfWork,
                   FrigateSnapshotProvider(+MqttCache fallback), MqttIngest, TaskSupervisor,
                   SystemClock, FernetSecretBox
  interfaces/
    api/           FastAPI routers (machine API, optional) + schemas
    ui/            NiceGUI pages/components (Python)
  core/            Settings(+validator), security(sessions/argon2), encryption, observability
  container.py     the composition root (builds the object graph once)
  main.py          FastAPI app + lifespan: build Container, mount API + UI, start ingest
```

**Dependency rule (enforced by `import-linter`):** `domain` imports **nothing** from `infrastructure`, `interfaces`, or frameworks. Infrastructure implements domain ports. Interfaces (API/UI) depend on domain services obtained from the Container. The arrow always points inward.

**Composition root (`container.py`).** Built **once** in the FastAPI lifespan. Owns lifetimes explicitly:
- **Singletons:** `GarageController` (the one door — holds the ESPHome cover, an `asyncio.Lock`, the cooldown, the recovery monitor as **instance** state), `EsphomeCover`, caches, `MqttIngest`, `TaskSupervisor`, Redis pool, scheduler.
- **Request/event‑scoped:** DB session + repositories + `UnitOfWork`.
- **Transient:** use‑case orchestrators (`IngestRecognition`, etc.).

No module‑level mutable singletons anywhere. UI and API handlers receive collaborators via `Depends`/`app.state.container`, never by importing an infrastructure module.

---

## 4. Domain model & typed boundaries

Data **never** crosses a layer as `dict[str, Any]`. Value objects (frozen dataclasses / `StrEnum`):

- `DoorState(StrEnum)`: `OPENING | CLOSING | OPEN | CLOSED | DISCONNECTED | RESTARTING | UNKNOWN`.
- `DoorSnapshot`: `state: DoorState`, `position: int | None` (0‑100), `connected: bool`. The **adapter returns this**; the domain decides "fully open" via `GarageTuning.open_position` (default 90) — the lossy `>5%="open"` judgement is removed from the adapter.
- `CachedPlate`: typed, with `to_cache()/from_cache()` owned by the cache layer and a `cooldown_key` property (`f"plate:{id}"`). A distinct sentinel represents "looked‑up, not monitored" (negative cache) instead of a magic `{"monitored": False}` dict.
- `FrigateEvent`: validated (pydantic) ingest payload — `plate, camera, vehicle_name, score, event_id`. **Missing `score` fails the threshold** (defaults to 0.0), never passes it.
- `AuditAction(StrEnum)`: `GARAGE_OPEN_AUTO | GARAGE_OPEN_MANUAL | GARAGE_CLOSE_MANUAL | …`; the activity filter derives from the enum.
- `GarageTuning`: `open_position`, `stall_grace_s`, `max_recovery_attempts`, `monitor_timeout_s`, `open_confirm_timeout_s`, `cooldown_ttl_s`, `fail_mode` — sourced from Settings, injected (no scattered module constants).
- `Result[T]` / typed domain errors: `DeviceUnavailable`, `DeviceTimeout`, `TransientInfra`, `ConfigError`, `MalformedEvent`, `PlateAlreadyExists`. Expected outcomes are typed results/optionals; exceptional states are domain exceptions translated to HTTP/UI at the edge. **One** error convention across the whole domain.

Ports are `typing.Protocol`s so every collaborator is substitutable by a fake in tests.

---

## 5. Data model (optimized)

Same 8 logical tables as v1 (§v1.4), with these corrections baked in:
- **`ondelete` declared in the ORM models** (not only in a migration), so the schema is reproducible and the Alembic baseline matches the model.
- A clean Alembic **baseline** (v1's 001→009 collapsed) that creates the circular `plate_recognitions ↔ snapshots` FK correctly (create `snapshots` without the back‑FK, add it after, with `ON DELETE SET NULL` / `CASCADE`).
- **Added indexes** on the columns v1 filters but didn't index: `plate_recognitions.camera`, `audit_log.action`.
- `UserRepo.count()` uses `SELECT count(*)`, not load‑all.
- `RETENTION_DAYS` is **enforced** (see RetentionService, §9).
- `frigate_config.snapshot_topic` is either honored by the subscription or removed (no dead/misleading field); defaults declared **once** (on the domain config object), referenced everywhere.

Repositories map ORM⇄frozen‑dataclass domain models (keep v1's seam). Partial updates use `model_dump(exclude_unset=True)` applied field‑by‑field (fixes v1's `X or existing.X` falsy‑revert bug). Duplicate detection catches SQLAlchemy `IntegrityError` → `PlateAlreadyExists` (no string‑matching on driver messages). A single **Unit‑of‑Work** owns the transaction (commit on success / rollback on error) — route and ingest handlers never call commit/rollback themselves.

---

## 6. External integrations (hardened)

- **MQTT ingest (`MqttIngest`):** thin adapter — decode bytes → validated `FrigateEvent`, hand to the `IngestRecognition` use‑case. Camera/score **filtering moves into a domain policy** (`event_filter`, unit‑testable with no MQTT). Subscriptions are **declarative & idempotent** (one `desired_subscriptions()` used by startup *and* reload, so a Frigate‑config edit can never drop the snapshot handler). Backoff escalates and only **resets after the connection is stable** for N seconds; a max‑attempts ceiling raises an alert instead of a silent tight loop. Lifecycle transitions are guarded by a lock (atomic reload).
- **Snapshots (`SnapshotProviderPort`):** one composite adapter (`FrigateHttpSnapshot` with an `MqttSnapshotCache` fallback) — the domain asks one port and never knows the source. The cache is **event‑id‑correlated with a short TTL** (so a stale image can't attach to a new recognition) and bounded.
- **ESPHome cover (`EsphomeCover`):** implements `GarageCoverPort` returning a typed `DoorSnapshot`; **every device call wrapped in `asyncio.timeout`** → `DeviceTimeout`. The connection is owned by the `GarageController` and swapped atomically under its lock on reload (no `None`‑window TOCTOU).
- **Redis:** one pooled client (bounded `max_connections`, connect/read timeouts, retry policy) created in the Container; **fail‑closed** on timeout for the actuator path.

---

## 7. The Python UI (NiceGUI)

Mounted on the same FastAPI app (`ui.run_with(app)`); served by the one app process. **Server‑side session** via NiceGUI's per‑user storage keyed by a signed, httpOnly, Secure, SameSite cookie — **no token in the browser**, so v1's localStorage‑refresh‑token XSS exposure is gone.

Pages (feature parity with v1's SPA):
- **Login** — posts to `AuthService.login`; establishes the server session; forced password change on first login.
- **Dashboard** — live system status (MQTT/ESPHome/DB/Redis), recent recognitions, garage open/close.
- **Plates** — CRUD table + form (owner‑scoped for non‑admins).
- **History** — paginated recognitions with server‑streamed snapshot thumbnails; **true total count**.
- **Garage** — open/close + **live** door state/position pushed over the websocket (no polling loop).
- **Settings (admin)** — MQTT / Frigate / ESPHome / Users; secrets write‑only.

Auth/role gating is a NiceGUI page decorator calling the same domain authz used by the API. Forms validate with pydantic models (shared with the domain), so client and server validation can't diverge. UI handlers call domain services from the Container; they never touch infrastructure modules.

> If HTMX+Jinja2 is chosen instead: identical page set as server‑rendered templates, `hx-get`/`hx-post` partials, the Garage page polls `/garage/status` every 2–5s (as v1 did). Same server‑side session and same domain calls.

---

## 8. Key flows (v2)

**Recognition ingest — record‑intent‑then‑act (outbox).** The safety fix for v1 C4 (door opened inside a long transaction):
1. `MqttIngest` decodes → `FrigateEvent`; the `event_filter` policy applies camera/score rules (missing score ⇒ rejected).
2. `PlateResolver` (cache → DB → label match) returns a typed `MatchResult`.
3. `RecognitionRecorder` **persists the recognition + snapshot and commits in a short transaction**, enqueuing an `OpenGarage` command in an **outbox** when monitored.
4. A command handler consumes the outbox and calls `GarageController.open(event_id=…)` — **idempotent per Frigate event id**, so a crash/retry can't double‑open. The DB session is **never** held across device or HTTP I/O.
5. The outcome updates recognition status + writes the audit record in its own short transaction.

**Garage control — one owned `GarageController`.** Holds the cover, an `asyncio.Lock`, the cooldown, and the single recovery monitor as **instance** fields (no module globals). `open(source, event_id)`:
- Acquire cooldown via `CooldownPort` → **fail‑closed** (deny) if Redis is unavailable, surfaced on the ready probe (v1 C3 fixed).
- Send OPEN, confirm motion with a **bounded, timed** loop.
- Report `SUCCESS` only when the door is **fully open** (position ≥ `open_position`), or a distinct `IN_PROGRESS`/`PARTIAL` — not "cracked 6% = success" (v1 fixed). The audit reflects the terminal outcome.
- Recovery: read `DoorSnapshot` → pure `recovery.decide(snapshot, history) → WAIT|DONE|ABORT|REOPEN` (unit‑tested with no I/O) → act. Re‑issue OPEN only while `OPENING` but position stalled; never override an idle/closing/manual‑STOP; bounded attempts/timeout. Manual and auto opens share this **one serialized command path** with one consistent cooldown policy.

**Auth / session.** Argon2 (catch the base `VerificationError`; `check_needs_rehash` upgrades on login). Server‑side session; logout and password‑change/deactivation invalidate the session server‑side (real revocation, unlike v1's no‑op logout). A `token_version` is kept if/when a machine JWT API is also exposed. Rate limiting + lockout on login; server‑side debounce on garage endpoints (v1 had none).

---

## 9. Concurrency, reliability & ops

- **Structured concurrency:** one `TaskSupervisor` (`asyncio.TaskGroup`) owns all background work. MQTT messages feed a **bounded queue** drained by a fixed worker pool with **per‑identity (per‑plate/camera) ordering** and backpressure — no unbounded fire‑and‑forget. Every task's exception is retrieved and routed to **retry (backoff) or dead‑letter**; terminal failures are metered and alertable. Shutdown: stop producers → **drain in‑flight work with a timeout** → cancel recovery monitors → disconnect ESPHome → dispose DB → close Redis (single ordered graceful drain; v1 C5 fixed).
- **Timeouts & backoff** on every external interaction; MQTT backoff resets only after stable connection.
- **Single‑writer topology:** the ingest consumer and `GarageController` run in **one** process (one Uvicorn worker). This is enforced/asserted at startup and documented; a Redis `SET NX` lock additionally guards the door so even an accidental second instance can't double‑command. To scale later, split ingest into its own single‑replica worker process; the UI/API can scale independently because they hold no door state.
- **Retention:** `RetentionService.purge(now)` (tested against an injected `Clock`) deletes recognitions/snapshots older than `RETENTION_DAYS`, unlinks snapshot files (respecting the FK order), runs on a scheduler, exposes a manual admin trigger, and meters rows/files reclaimed. (v1 gap closed.)
- **Observability:** `/health/live` is bodyless 200/503; `/health/ready` checks MQTT + ESPHome + DB + Redis and **surfaces the degraded‑guard (Redis‑down) condition**; Prometheus metrics for events ingested/dropped/malformed, door commands + outcomes, recovery re‑opens, queue depth; a correlation id per event threaded through logs; error logs include tracebacks (no silent broad‑except).

---

## 10. Security model (secure by default)

- **No usable secret defaults.** `SECRET_KEY`/session key, a **separate** encryption key, DB and Redis passwords, and the initial admin credential are **required**; a pydantic `model_validator` refuses to boot (crash‑loop) when any is missing, weak, or equals a shipped placeholder — outside debug. (v1 C1 fixed.)
- **Bootstrap admin:** no default password; generate a one‑time password printed once to logs (or an invite flow) and force reset on first login; validate the admin email. (v1 C2 fixed.)
- **Key separation & rotation:** at‑rest encryption uses its own randomly‑generated key with key‑id/versioning (MultiFernet) so rotating the signing key doesn't brick stored MQTT/ESPHome secrets.
- **Sessions:** httpOnly+Secure+SameSite server‑side session (no browser‑stored credential); real server‑side logout/revocation; password change / deactivation invalidate active sessions.
- **Rate limiting** (Redis token bucket) on login (per‑IP + per‑account + lockout) and a server‑side minimum interval on garage open/close, as cross‑cutting middleware.
- **Authorization** is one centralized object‑level function reused by every plate/recognition/snapshot handler (fixes the snapshot IDOR); the protected‑admin rule is an explicit `is_protected`/"last admin" domain invariant, not magic `user_id==1`.
- **Input hardening:** constrained password type (min length, bounded), validated MQTT/API payloads, and **path‑containment** (or id‑derived paths) in the snapshot store.
- **Surface minimization:** DB/Redis ports **not** published to the host; component‑status endpoints require auth; security headers + strict CSP + `X‑Frame‑Options: DENY` + `nosniff` + HSTS (set by the app and/or the TLS edge); CORS driven by env (no wildcard‑with‑credentials). TLS terminates at the existing cloudflared tunnel / a thin reverse proxy.
- **MQTT TLS** configurable (CA/client‑cert/verify mode), verified by default.

---

## 11. Configuration & environment (v2)

Everything via pydantic‑settings with the fail‑fast validator. Tunables that were v1 module constants become settings (injected as `GarageTuning`, `CooldownPolicy`, `CachePolicy`, `MqttBackoffPolicy`). New/changed vs v1:

| Var | Purpose | Notes |
|---|---|---|
| `SECRET_KEY` / `SESSION_SECRET` | session/JWT signing | **required**, validated ≥32B entropy |
| `ENCRYPTION_KEY` | at‑rest secret encryption | **required, separate** from signing |
| `ADMIN_EMAIL` / initial admin | bootstrap | no default password; forced reset |
| `COOLDOWN_TTL_S`, `GARAGE_OPEN_POSITION`, `STALL_GRACE_S`, `MAX_RECOVERY_ATTEMPTS`, `MONITOR_TIMEOUT_S`, `OPEN_CONFIRM_TIMEOUT_S` | garage tuning | were hardcoded in v1 |
| `COOLDOWN_FAIL_MODE` | fail‑closed/open | default **closed** |
| `RETENTION_DAYS` | retention | now **enforced** |
| `RATE_LIMIT_*` | login/door throttles | new |
| `CORS_ORIGINS` | allowed origins | env‑driven, no wildcard+credentials |
| `DATABASE_URL`, `REDIS_URL`, `SNAPSHOT_DIR` | as v1 | pooled/bounded |

Integration connection settings (MQTT/Frigate/ESPHome hosts) remain DB‑stored and edited in the admin UI.

---

## 12. Deployment, migrations & CI (optimized)

- **Fewer services.** One **`app`** container (Python: FastAPI + NiceGUI UI + ingest + scheduler, single worker) + `postgres` + `redis`. The v1 `frontend` nginx/Node container is **gone**. TLS/edge via the existing cloudflared tunnel (or a thin Caddy if needed). For **Kubernetes** (the stated production target) this splits into a scalable `web` workload and a single‑replica `ingest` workload — see **§15**.
- **Migrations are a discrete, advisory‑locked step** (`alembic upgrade head` guarded by a Postgres advisory lock) run before the app serves — not re‑run blindly on every container start, safe if more than one instance ever starts.
- **CI gates:** ruff check + format‑check, mypy‑strict, `import-linter` contract (domain↔infra), **pytest with `--cov-fail-under`** (high on `domain/services`), integration tests (postgres+redis+mosquitto) **and the e2e happy path actually run**, and UI tests (NiceGUI supports a pytest user‑simulation harness; or Playwright‑python for a browser happy path). One toolchain, no separate Node CI job.
- **Backups & runbook:** documented pg_dump/restore, snapshot‑volume backup, and the single‑ingest‑writer topology constraint.

---

## 13. Gap → resolution traceability

Every v1 Part II finding and how v2 closes it:

| v1 finding | v2 resolution |
|---|---|
| **C1** forged admin / default `SECRET_KEY` | Required secrets + boot‑time validator; asymmetric option; §10 |
| **C2** default admin `change-me`/`ozhe` | No default password, one‑time/invite + forced reset; §10 |
| **C3** cooldown fails open | `CooldownPort` fail‑**closed** for the actuator, surfaced on ready probe; §8/§9 |
| **C4** door actuated in long DB tx | Record‑intent‑then‑act outbox; short tx; idempotent per event id; §8 |
| **C5** unbounded orphaned MQTT tasks | `TaskSupervisor` bounded queue + ordering + dead‑letter + graceful drain; §9 |
| **C6** DIP violation, no ports | Protocol ports; import‑linter; §3 |
| **C7** per‑message construction + globals | Composition root + owned singletons + explicit lifetimes; §3 |
| encryption key = SHA256(secret) | Dedicated versioned encryption key (MultiFernet); §10 |
| localStorage refresh token / no CSP | Server‑side session cookie + security headers/CSP; §7/§10 |
| no rate limiting | Redis rate‑limit middleware on login + garage; §10 |
| broad excepts / fail‑open defaults | Typed error hierarchy, narrow catches, fail‑safe; §4/§6 |
| no device timeouts | `asyncio.timeout` on every device call; §6 |
| score defaults to 1.0; parse drops silently | Validated `FrigateEvent`, missing score ⇒ reject, metered; §4/§6 |
| reset_subscriptions drops snapshot handler | Declarative idempotent subscriptions; §6 |
| multi‑worker duplicates opens | Single‑writer + Redis `SET NX` door lock; §9 |
| god‑object GarageDoorService | Split: CooldownPolicy / OpenCommand / RecoveryMonitor / GarageController; §3/§8 |
| 110‑line process() | PlateResolver + RecognitionRecorder + use‑case; §8 |
| `dict[str,Any]` contracts | Typed value objects/DTOs; §4 |
| `X or existing.X` update bug | `exclude_unset` partial update; §5 |
| snapshot IDOR | Centralized object‑level authz; §10 |
| logout no‑op / no revocation | Server‑side session revocation; §8 |
| path traversal latent | Path‑containment / id‑derived paths; §10 |
| retention unenforced | `RetentionService` + scheduler; §9 |
| no readiness / observability | `/health/ready` + metrics + correlation ids; §9 |
| no coverage gate / UI untested / e2e not run | Coverage gate + UI tests + e2e in CI; §12 |
| `cracked 6% = SUCCESS` | Report SUCCESS only when fully open; §8 |
| snapshot cache stale/unbounded | Event‑id‑correlated, TTL‑bounded; §6 |
| pagination total wrong | Repo `count(filters)`, true total; §5/§7 |
| scattered constants / dup defaults | Injected tuning objects, defaults declared once; §4/§11 |
| magic `user_id==1` admin | Explicit protected‑admin invariant; §10 |
| Postgres/Redis host‑exposed | Internal network only; §10/§12 |
| DB/Redis/frontend sprawl | One `app` process, no Node; §12 |

---

## 14. Build order (milestones)

1. **Foundation** — repo (uv, ruff, mypy‑strict, import‑linter, pre‑commit), `core` (Settings + validator, session security, versioned encryption, observability), the `Clock` port.
2. **Domain** — frozen entities, value objects, enums, `normalize_plate`, ports (Protocols), pure policies (`event_filter`, `fully_open?`, `recovery.decide`). **Unit‑test policies first** (no I/O).
3. **Persistence** — ORM (with `ondelete`), clean Alembic baseline, repositories, Unit‑of‑Work, `RetentionService`. Integration‑test against a real Postgres.
4. **Infra adapters** — `RedisPlateCache`/`RedisCooldown` (fail‑closed, pooled), `EsphomeCover` (typed snapshot, timeouts), `FrigateSnapshotProvider` (event‑correlated), `MqttIngest` + `TaskSupervisor` (bounded, dead‑letter), `FernetSecretBox`.
5. **Domain services** — `GarageController` (owned, locked, one command path + recovery), `PlateResolver`, `RecognitionRecorder`, `IngestRecognition` (outbox), `AuthService`, `PlateService`. Test the concurrency invariant (two opens ⇒ one physical OPEN).
6. **Composition root + interfaces** — `container.py`; FastAPI app + lifespan; machine API (optional) with centralized authz + rate‑limit/security middleware + `/health/ready`; **NiceGUI UI** pages with server‑side sessions.
7. **Ops/CI** — advisory‑locked migration step; coverage gate; e2e + UI tests in CI; metrics/dashboards; backup + runbook; the two‑service compose (`app`, `postgres`, `redis`).

---

## 15. Kubernetes deployment (production target)

The v2 ports/DI design is Kubernetes‑ready: the UI/API hold **no** door state, so only the ingest + `GarageController` is stateful‑by‑role. Run the **same image** as two workloads with different commands.

### Workloads
- **`web` Deployment** — FastAPI API + NiceGUI UI. Stateless, horizontally scalable. Command: `uvicorn app.main:app`. **NiceGUI caveat:** it keeps per‑client UI state in server memory + a session store, so scaling `web` > 1 needs **session affinity** (sticky sessions at the Ingress / `service.sessionAffinity: ClientIP`) or a Redis‑backed session store; for a homelab, `replicas: 1` is simplest. (The HTMX+Jinja2 alternative has no affinity constraint — a point in its favour if you expect to scale the UI.)
- **`ingest` Deployment** — MQTT consumer + `GarageController` + command/outbox handler. **`replicas: 1`, `strategy: Recreate`** (never two active ingesters during a rollout). It owns the one door. A **Redis `SET NX` lease / leader election** around the door guards against a transient double‑pod during rollout so the physical door is never double‑commanded. Command: `python -m app.ingest`.

> This is the single‑writer topology from §9 made concrete; k8s makes the web/ingest split the default rather than a "later" option. The web/API can scale freely precisely because the ports design kept door state out of it.

### Stateful backends & storage
- **Postgres:** CloudNativePG operator (or a managed DB) with a PVC; never host/NodePort‑exposed.
- **Redis:** operator/Helm or managed — used for plate cache, cooldown, the door lease, rate limits, and (optionally) the NiceGUI session store.
- **Snapshots → object storage (the ports payoff).** A `ReadWriteMany` PVC shared between `web` (reads) and `ingest` (writes) is painful in k8s. Instead implement the storage port with an **`S3SnapshotStorage`** adapter (in‑cluster MinIO or external S3). **Zero domain change** — just a different adapter wired in the Container. Keep `FilesystemSnapshotStorage` for local/dev. This is the one code addition k8s motivates.
- **MQTT broker:** the existing external Mosquitto via a `Service`/`Endpoints`, or in‑cluster.

### Networking
- **Device egress (critical):** the `ingest` pod must reach the **ratgdo on the LAN** (`10.10.4.x:6053`) and the MQTT broker. Ensure pod egress/routing to those networks (CNI + any `NetworkPolicy`) or the garage silently never opens. This is the single most likely k8s‑migration failure.
- **Ingress / TLS:** an Ingress or Gateway API in front of `web` with cert‑manager, **or** run the existing **cloudflared as an in‑cluster Deployment** targeting the `web` Service (reuses the tunnel the homelab already has — likely the least‑effort path). App sets security headers/CSP regardless of the edge.

### Config, secrets, probes, jobs
- **Secrets:** k8s `Secret` for `SECRET_KEY`, `ENCRYPTION_KEY`, DB/Redis creds, initial admin — mounted as env; the fail‑fast validator (§10) still refuses to boot on placeholders. Prefer **External Secrets Operator** or **Sealed Secrets** over plaintext manifests.
- **ConfigMap:** non‑secret settings (garage tuning, retention days, CORS origins, fail‑mode).
- **Probes:** both workloads expose `/health/live` (livenessProbe) and `/health/ready` (readinessProbe, checks MQTT/ESPHome/DB/Redis per §9). Tune `ingest` so a **transient** ESPHome/Redis blip fails *readiness* only (it deregisters from nothing critical — ingest has no Service) while *liveness* trips only on true deadlock; otherwise a flaky device would restart‑loop the one ingester.
- **Migrations:** a Helm **`pre-upgrade` hook `Job`** running the advisory‑locked `alembic upgrade head` before new pods roll — **not** an initContainer on every pod (avoids N concurrent migration runs).
- **Retention:** a k8s **`CronJob`** running `python -m app.retention` — more k8s‑native than an in‑process scheduler and decoupled from app lifecycle.

### Packaging & resilience
- Ship a **Helm chart** (or Kustomize) with values toggling snapshot backend (fs/S3), `web` replicas + affinity, probe timings, and resources. **One image, three commands** (`web` / `ingest` / `retention`).
- `resources` requests/limits on every workload; a `PodDisruptionBudget` for `web`. The `ingest` has **no PDB** (single replica by design) — document that a node drain briefly suspends auto‑open until it reschedules (manual open via UI still works once `web`+`ingest` are up).

### Local/dev vs production
Local/dev stays **Docker Compose** (`app` + `postgres` + `redis` + Mosquitto). Production is **Kubernetes** with the web/ingest split above. No domain or service code differs between the two — only the Container's wiring (adapters + lifetimes) and the deployment manifests.

---

*v2 spec generated 2026‑11‑29. The domain/infrastructure design is UI‑agnostic; NiceGUI is the recommended Python UI, HTMX+Jinja2 the lean alternative. Supersedes the v1 architecture doc for new work; keep v1 as the record of the system being replaced.*
