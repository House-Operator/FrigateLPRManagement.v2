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

## Secrets with SealedSecrets / External Secrets (mounted, not env)

Let a controller produce the Kubernetes Secret and have the chart mount it as files, so no
secret value is rendered by Helm or injected as an environment variable:

```yaml
# values.yaml
secrets:
  create: false
  existingSecret: lpr-secrets
  delivery: files            # mounted read-only at /run/secrets/lpr (secrets.mountPath)
```

The Secret must hold these keys (the file names the app reads):

| Key | Required | Notes |
|---|---|---|
| `SECRET_KEY` | yes | ≥ 32 bytes of entropy (cookie signing) |
| `ENCRYPTION_KEY` | yes | Fernet key (or comma-separated list for rotation) |
| `DATABASE_URL` | yes | `postgresql+asyncpg://user:password@host:5432/db` |
| `REDIS_URL` | yes | `redis://:password@host:6379/0` |
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD` | bundled datastores only | must match the passwords inside the URLs |
| `ADMIN_PASSWORD`, `METRICS_TOKEN` | optional | `METRICS_TOKEN` is required when `serviceMonitor.enabled` |

Create the SealedSecret (its name and namespace must match the release):

```bash
kubectl create secret generic lpr-secrets -n lpr --dry-run=client -o yaml \
  --from-literal=SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
  --from-literal=ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  --from-literal=POSTGRES_PASSWORD="$DB_PW" --from-literal=REDIS_PASSWORD="$REDIS_PW" \
  --from-literal=DATABASE_URL="postgresql+asyncpg://lpr:$DB_PW@<release>-frigate-lpr-postgresql:5432/frigate_lpr" \
  --from-literal=REDIS_URL="redis://:$REDIS_PW@<release>-frigate-lpr-redis:6379/0" \
  | kubeseal --format yaml > lpr-sealedsecret.yaml
```

Notes: the chart's workloads read the files at start-up, so restart them after the secret
changes (e.g. with [Reloader](https://github.com/stakater/Reloader) via `podAnnotations`).
The same mechanism works outside Kubernetes: set `SECRETS_DIR` to any directory of
`<SETTING_NAME>` files (Docker/Swarm secrets). Real environment variables still win.

### Image pull secret (sealed, in the release namespace)

For a private registry the chart can render the pull secret as well: each
`sealedImagePullSecrets` entry becomes a SealedSecret of type `kubernetes.io/dockerconfigjson`
in the release namespace. It uses strict scope (no `cluster-wide` annotation), so seal the
value for exactly that Secret name and namespace:

```yaml
# values.yaml
imagePullSecrets:
  - name: ghcr-pull
sealedImagePullSecrets:
  ghcr-pull: AgB...          # the sealed .dockerconfigjson
```

```bash
read -rs GH_TOKEN   # read:packages token; kept off argv and out of shell history
printf '%s' "$GH_TOKEN" \
  | jq -Rcj --arg user "$GH_USER" \
      '{auths: {"ghcr.io": {username: $user, password: ., auth: ("\($user):\(.)" | @base64)}}}' \
  | kubeseal --raw --scope strict --namespace lpr --name ghcr-pull --from-file=/dev/stdin
```

## Observability

`GET /metrics` (bearer token — see `METRICS_TOKEN`) exposes Prometheus metrics:

| Metric | Labels | Meaning |
|---|---|---|
| `lpr_events_ingested_total`, `lpr_events_dropped_total{reason}`, `lpr_events_malformed_total`, `lpr_events_ignored_total{type}` | | Frigate events accepted / filtered out / unparseable / valid but not LPR (e.g. `face`) |
| `lpr_recognitions_total` | `result` = `plate_match`, `label_match`, `unknown` | How each accepted recognition resolved |
| `lpr_plate_recognitions_total` | `plate`, `registered` = `true`/`false`, `via` = `text`/`label`/`none` | Recognitions per plate (registered or not) |
| `lpr_label_recognitions_total` | `label` | Recognitions per label of the matched registered plate (a plate with 2 labels counts once in each) |
| `lpr_plate_last_seen_timestamp_seconds` | `plate`, `registered` | When a plate was last recognised |
| `lpr_door_commands_total` | `source`, `outcome` | Garage commands |
| `lpr_door_command_seconds` | `source` | Open-command latency (issue → motion confirmed / failed) |
| `lpr_recovery_reopens_total`, `lpr_dead_letters_total`, `lpr_ingest_queue_depth` | | Door stall recovery, dead-lettered tasks, queue backlog |
| `lpr_http_requests_total` | `method`, `route`, `status` | API + UI page requests (route = template, e.g. `/api/v1/plates/{plate_id}`) |
| `lpr_http_request_duration_seconds` | `method`, `route` | Request latency histogram |
| `lpr_http_requests_in_progress` | | In-flight requests |
| `lpr_service_up` | `service` = `db`/`redis`/`mqtt`/`frigate`/`esphome` | 1 reachable / 0 down (`frigate` is the direct HTTP connection; disabled services are omitted) |
| `lpr_db_up`, `lpr_db_ping_seconds`, `lpr_db_size_bytes`, `lpr_db_max_connections` | | PostgreSQL reachability, round-trip, size, limit |
| `lpr_db_connections`, `lpr_db_pool_connections`, `lpr_db_table_rows` | `state` / `table` (fixed list) | Sessions by state, app pool (`size`/`checked_out`/`overflow`), rows per table |
| `lpr_db_transactions_total`, `lpr_db_blocks_total`, `lpr_db_deadlocks_total` | `result` / `source` | Commits vs rollbacks, buffer-cache hits vs disk reads, deadlocks |
| `lpr_redis_up`, `lpr_redis_ping_seconds`, `lpr_redis_memory_used_bytes`, `lpr_redis_memory_max_bytes`, `lpr_redis_connected_clients`, `lpr_redis_keys`, `lpr_redis_uptime_seconds` | | Redis health and size |
| `lpr_redis_commands_processed_total`, `lpr_redis_keyspace_hits_total`, `lpr_redis_keyspace_misses_total`, `lpr_redis_evicted_keys_total`, `lpr_redis_expired_keys_total` | | Redis throughput, hit ratio, evictions |
| `lpr_snapshot_storage_usage_ratio` | | Fill level of the snapshot volume (0..1) |
| `lpr_snapshots_removed_total` | `reason` = `capacity`/`missing_file`/`orphan_file` | Snapshots removed by the maintenance jobs |

The database/Redis/dependency figures are collected when `/metrics` is scraped (cached for 15 s, so a
busy scraper cannot load the datastores). All label values come from fixed lists.

### Snapshot storage cleanup

- **Disk pressure:** every `SNAPSHOT_CAPACITY_CHECK_MINUTES` (default 5) the fill level of the
  snapshot volume is checked. At `SNAPSHOT_MAX_USAGE_PERCENT` (default 80) the **oldest snapshots**
  are removed (database row first, then the file) until usage is back at
  `SNAPSHOT_TARGET_USAGE_PERCENT` (default 70). The gap is deliberate hysteresis. The recognitions
  themselves stay in the history; their image shows as *snapshot unavailable*.
- **Reconcile** (daily after the retention purge, and ~30 s after start): drops snapshot rows whose
  file no longer exists (e.g. a replaced volume) and deletes files no row points at. Items younger
  than 1 h are left alone, and nothing is touched when the snapshot directory does not exist.
- **Admins** can delete a single history entry or the whole history from the **History** page (also
  `DELETE /api/v1/recognitions/{id}` and `DELETE /api/v1/recognitions`). Both remove the database
  rows *and* the snapshot files, and are written to the audit log.
- A snapshot whose file is missing is a normal condition, not an error: the API answers `404` and
  the UI shows a placeholder.

Privacy / cardinality: `plate` carries the normalised plate text (max 16 chars), **including plates
that are not registered**, so anyone who can scrape `/metrics` can see who drives past — keep the
metrics token secret. Registered plates are bounded by the database; unregistered plates are kept
in a capped set (`METRICS_UNREGISTERED_PLATES_MAX`, default 500, chart
`app.metrics.unregisteredPlatesMax`): beyond the cap the least-recently-seen plate's series are
dropped (its counter restarts if it returns), so a busy street cannot blow up Prometheus. Set it
to `0` to stop exporting unregistered plate text. `/metrics` and `/health/*` requests are not counted. The metrics are per process, so with
`topology: split` the ingest-side metrics are not yet scraped (only the web pods are).

Helm (both opt-in):

```yaml
serviceMonitor: {enabled: true}           # needs secrets.metricsToken
grafanaDashboard: {enabled: true}         # ConfigMap for the Grafana sidecar (label grafana_dashboard=1)
prometheusRule:
  enabled: true
  labels: {release: kube-prometheus-stack}   # whatever your Prometheus selects on
```

The dashboard (`charts/frigate-lpr/dashboards/frigate-lpr.json`) has a datasource and
namespace selector and covers plates/labels, the ingest pipeline, the garage and HTTP. The
rules alert on missing metrics, dead letters, failing door commands, door stalls, queue backlog,
malformed events, HTTP 5xx rate and p95 latency (plus an optional "no events" rule).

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
- **Automatic sync — Settings → Frigate → "Plate sync with Frigate"** (all off by default,
  stored in the DB, applies without a restart):
  - *Sync automatically on a schedule*: direction (both ways / app → Frigate / Frigate → app)
    and an interval in minutes. Runs in the ingest/monolith workload, checked each minute.
  - *Push a plate to Frigate shortly after it is added or edited*: debounced by
    `FRIGATE_PUSH_DEBOUNCE_S` (default 20 s, Helm `app.frigate.pushDebounceSeconds`), so
    adding several plates is one push.
  - *Restart Frigate whenever plates are added to its config*: used by every sync (manual,
    start-up, scheduled, push) and only when a plate was actually written — a pull from
    Frigate, or a sync with nothing new, never restarts it. A restart briefly interrupts
    Frigate's detection and recording.
- **Restart on demand**: Plates → Frigate → *Restart Frigate…*, or `POST /plates/frigate/restart`
  (admin). Use it to load plates that were saved while the restart option was off.
  This replaces the old `FRIGATE_CONFIG_SAVE_OPTION` / `app.frigate.configSaveOption` setting.
- Frigate must expose the config API without auth (e.g. internal port 5000).

## Releases

Releases are automatic: **merging a PR is the only human step** (plus the one-click approval of the
`release` environment). On every merge to `main`, [`auto-release.yml`](.github/workflows/auto-release.yml)
reads the squash-commit titles (= the PR titles) since the last `v*` tag and, if something releasable
landed, dispatches [`release.yaml`](.github/workflows/release.yaml). That builds and publishes the
multi-arch image and the Helm chart (SBOM + signed provenance) and creates the tag and the GitHub
Release at the exact merge commit. The git tag is the version of record — no version-bump commits,
`pyproject.toml` is not edited.

| PR title | Release |
|---|---|
| `feat: …` / `feat(scope): …` | minor |
| `fix:`, `perf:`, `revert:`, `security:`, `deps:`, `deps(docker):`, `deps(security):` | patch |
| `feat!: …`, `fix!: …`, or a `BREAKING CHANGE:` footer | major (minor while below 1.0) |
| `ci:`, `chore:`, `docs:`, `test:`, `build:`, `refactor:`, `style:` | none |

The [`PR title`](.github/workflows/pr-title.yml) check rejects titles that are not Conventional
Commits, because a title that does not parse would silently never ship. Run
**Actions → Auto release → Run workflow** with `dry_run` to see the version it would pick; pushing a
`v*` tag by hand still works as an escape hatch. Only one release runs at a time; merges that land
meanwhile are picked up by the next run.

## Dependency updates (Dependabot)

[`.github/dependabot.yml`](.github/dependabot.yml) keeps the repo current: Python deps
(`pyproject.toml` + `uv.lock`), the `Dockerfile` and `docker-compose.yml` images (digest-pinned) and
GitHub Actions (SHA-pinned). Dependabot is the only updater.

- Update PRs open **Mondays at 05:00 (Europe/Sofia)** once a release is 7 days old
  (security updates ignore that delay and open immediately). Minor + patch updates of an
  ecosystem arrive as one grouped PR; **major updates arrive as individual PRs**.
- **Auto-merge:** [`dependabot-automerge.yml`](.github/workflows/dependabot-automerge.yml) enables
  squash auto-merge for patch and minor PRs; GitHub merges them only after the required `ci` and
  `security` checks pass (ruleset on `main`). Majors get a `major` label and wait for a person.
- Deliberately held back: Python minor/major (we are on 3.13), datastore majors
  (postgres/redis/mosquitto need a data migration), Helm 4.
- Not covered by Dependabot, so bump by hand: the tool versions pinned with a tarball checksum in the
  workflows (uv, Trivy, Helm, kubeconform, actionlint — update the matching `*_SHA256` in the same PR),
  the `uv` image in the `Dockerfile`'s `COPY --from`, and the postgres digest in the chart values and
  CI service containers.
- Known vulnerabilities without an upstream fix (orjson) are listed in `security.yml` with a review date.

## Testing & quality gates

```bash
make check              # ruff + mypy-strict + import-linter + the full test ladder (needs services)
make test-unit          # fast unit tests: in-memory fakes, fakeredis, no network
make test-integration   # repositories + WebAuthn on a real Postgres (DATABASE_URL, REDIS_URL)
make e2e                # the full ASGI app on real Postgres + Redis
```

The ladder, as run by [`ci.yml`](.github/workflows/ci.yml) (all actions SHA-pinned; the single
required check is the `ci` gate that aggregates every job):

| Layer | What it proves | Where |
|---|---|---|
| Static | ruff, mypy strict, import-linter hexagonal contracts, actionlint | `static`, `actionlint` |
| Unit | domain services/policies and the adapters (Redis, MQTT, ESPHome, storage) against in-memory doubles | `unit` |
| Integration | SQLAlchemy repositories and the WebAuthn registration/login flow (software authenticator) on real Postgres | `integration` |
| E2E | login, roles, plates, config, garage, recognitions, health and scheduled jobs through the real ASGI app | `e2e` |
| Coverage gate | **90 %** line+branch over the whole `app` package, measured on the union of the three layers above (the NiceGUI page builders in `app/interfaces/ui` and the process entry modules are the documented exclusions in `pyproject.toml`) | `coverage` |
| Container smoke | the built image starts, migrates, serves `/health/*`, `/login` and a real API login against Postgres + Redis | `docker` |
| Chart compatibility | `helm template` + kubeconform against Kubernetes 1.30 – 1.34 for the monolith, split and sealed-secret values | `compat-k8s` |
| Canary | weekly, informational: every dependency upgraded to its newest allowed release, full ladder re-run; opens one issue while it fails | `canary.yml` |

Python is pinned to 3.13 by `requires-python` (`>=3.13,<3.14`), so there is no Python-version matrix;
the compatibility axis that actually varies for this project is the Kubernetes version of the chart.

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
