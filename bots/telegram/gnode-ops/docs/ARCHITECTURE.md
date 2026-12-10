# Architecture

Gnode Operations Bot is a **modular monolith**: one Python process, one Docker image, one Telegram bot token, one SQLite
database. Workers are in-process `asyncio` tasks owned by a single lifecycle manager. Nothing is split into separate
services unless there is an operational reason (see ADR-3 for the one place that may justify it).

## Layers and dependency rule

```
bot/            Telegram only: handlers, keyboards, middlewares, callbacks, localization
  └── calls ──▶ services/   business logic, no Telegram imports
                  └── uses ──▶ infrastructure/   Docker CLI, registries, GitHub, SQLite, storage backends, Telegram client
core/           config, redaction, permissions, exceptions — imported by everyone, imports nobody
```

Rules. 1-2 and 5-6 are enforced by `tests/test_architecture.py`; 3-4 are conventions covered by behavioural tests:

1. Dependencies point inward: `core` imports nothing from `app`; `infrastructure` only `core`; `services` and `scheduler` only
   `core` and `infrastructure`; `bot` may use all of them. Only `bot` imports `aiogram`; the sender and
   document channel in `infrastructure.telegram` talk to the Bot API over `aiohttp`.
2. The `bot` layer never imports `subprocess`/`os`/`shutil` and may only import `ContainerInfo` from the Docker client.
3. No cycles between `services` packages; shared needs go through `core` types or constructor injection.
4. State-changing service methods take an `Actor` and call `require(actor, Permission.X)` themselves. Hiding a button is never
   the control. **Exceptions, enforced one layer up in `bot/handlers.py` with `require()`:** audit listing, backup
   status/jobs listing, settings changes, scan and dismiss of update candidates (`Checker` has no actor parameter),
   and the bot-level confirmations for backup-run/user-changes (the underlying service calls still `require()`).
   These are read-only, advisory, or double-checked, but they are not purely service-enforced.
5. No `shell=True`, `os.system`, `eval`/`exec`, `pickle`, unverified TLS; processes start only from `infrastructure/docker/client.py`
   and `services/backup_manager/dumpers.py`.
6. No hard-coded secrets anywhere in the repository (the architecture test scans `app/`, `config/`, `docs/`, `scripts/`, `.github/`, README, `.env.example`, compose files, Dockerfile and `pyproject.toml`).

## Component map and honest status

"Tested" means automated tests exist and pass in this repository. Nothing here has run against the production host.

| Package | Responsibility | Status |
|---|---|---|
| `core.config` | Typed settings from environment, validated at start-up, safe defaults (`DRY_RUN=true`, updates off, Telegram backup delivery off) | Implemented, tested |
| `core.redaction` | Secret redaction for logs, errors, audit details | Implemented, tested |
| `core.permissions` | Roles, permissions, `Actor`, `require()` | Implemented, tested |
| `core.exceptions` | Error taxonomy with `retryable` classification | Implemented, tested |
| `infrastructure.database` | SQLite (WAL, FK, busy timeout), checksummed migrations, one worker thread, expiring DB locks | Implemented, tested |
| `infrastructure.docker` | Fixed-argv Docker/Compose client, name validation | Implemented, tested against a fake `docker` executable only |
| `infrastructure.storage` | `LocalStorage`, `MountedDirChannel` (wired via `BACKUP_MOUNTED_DIR`) | Implemented, tested. **S3 / remote object storage: not implemented** |
| `infrastructure.telegram` | Message sender, document delivery channel | Implemented, tested with a recording session (no real Telegram call) |
| `services.audit_manager` | Redacted audit events (pruned after the retention window by housekeeping; not tamper-evident) | Implemented, tested |
| `services.user_manager` | Users, roles, last-owner protection | Implemented, tested |
| `services.confirmation` | Single-use, user/operation/plan-bound, expiring tokens, optional second approver | Implemented, tested |
| `services.notification_manager` | Dedup, cooldown, escalation, grouping, retry, rate limit | Implemented, tested |
| `services.backup_manager` | Dumpers, atomic artifacts, checksums, manifests, retention, verification, restore plan, restore test | Implemented, tested. **Encryption: not implemented** |
| `services.update_manager` | Version detection, inventory, plan, execute, recovery data | Implemented, tested with fakes. **Automatic rollback: not implemented** |
| `services.docker_manager` | Typed container start/stop/restart, protected containers | Implemented, tested |
| `services.system_monitor` | `/proc` metrics, alert rules | Implemented, tested |
| `services.migration` | Importers for `tracker.db`, `state.json`, `audit.log` | Implemented, tested. A dry-run against copies of the original files was reported during development; that evidence is not in this repository |
| `scheduler` | Persisted schedules, timezone-aware, missed-run policy, job locks | Implemented, tested |
| `bot` | Menus, auth middleware, confirmations, handlers, en/ar | Implemented, tested through the real aiogram `Dispatcher` with a recorded API. **Never connected to real Telegram** |
| `bootstrap`, `main`, `migrate_cli` | Composition root, `--check`, migration CLI | Implemented, tested (including real subprocess runs) |
| Dashboard parity | Behaviour of the old System A | **Unknown: source not provided** |

## Architecture decision records

### ADR-1 Modular monolith, not microservices
Three tiny bots became three processes only by accident. One process halves memory on a homelab, removes the cross-bot
identity problem, and lets the backup engine and update engine share locks and restore points. Revisit only if a component
needs a different privilege level (ADR-3).

### ADR-2 Keep SQLite; add migrations, FK, WAL, and a single-writer access path
Data volume is megabytes, one host, one writer. PostgreSQL would add a service that itself needs backup and monitoring.
SQLite stays with: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout`, `synchronous=NORMAL`, explicit transactions,
versioned migrations recorded in `schema_migrations` (checksummed), `PRAGMA integrity_check` at start, and the database
itself is a backup target. All access goes through `Database.run()` which executes on one dedicated worker thread, so no
SQLite call blocks the event loop and connections are never shared across threads.

### ADR-3 Docker access: typed operations now, privilege split if needed
The existing fixed-argv `docker`/`docker compose` approach is proven (23 production operations) and is kept. The unified
bot adds an operation catalogue instead of generic commands: `inspect`, `logs`, `stats`, `start`, `stop`, `restart`,
`compose pull <svc>`, `compose up -d --no-deps <svc>`. There is no `rm`, `down`, `prune`, `volume`, `exec` from user input.
`DOCKER_HOST` is configurable; the shipped compose file runs a digest-pinned `socket-proxy` that is read-only by
default, with container control as an explicit opt-in (see `docs/SECURITY.md`). **Honest limitation:** `docker compose up` needs create/remove API calls, so any proxy that allows updates
still allows a compromised bot to create containers. The residual risk is documented in `SECURITY.md`; if it is not
acceptable, the update path can be moved into a second container from the same image holding the raw socket, with the
bot talking to it over a Unix socket. That split is not built now because it adds a process without removing the risk on
its own.

### ADR-4 RBAC enforced in services
Roles: `read_only < operator < admin < super_admin`. Permissions are explicit strings (`docker.view`, `docker.control`,
`backup.run`, `update.execute`, `user.manage`, …). `require(actor, perm)` raises `PermissionDenied` and is called inside
the service, so a forged callback or a future HTTP handler cannot bypass it. Telegram numeric user id is the only identity.
Unknown users get no response at all in groups and a generic refusal in private chat; rejected access attempts are
audited (rate-limited to avoid log flooding). Permission denials inside services are not all audited.

### ADR-5 Confirmations are database rows, not callback strings
Callback data carries only `ok:<token>`, `no:<token>` or `ap:<token>` (random token). The row binds `user_id`, `operation`, `target`, `plan_hash`,
`expires_at`, `used_at`, optional `approver_id`. `consume()` is one atomic `UPDATE … WHERE used_at IS NULL AND expires_at > now`,
so replays and double-taps fail. If the recomputed plan hash differs at execution time the confirmation is invalid
("the plan changed"). High-risk operations can require a second Super Admin to approve.

### ADR-6 Backups are artifacts with manifests; deletion belongs to retention only
Each run produces `artifact + .manifest.json` (sha256, size, tool versions, source, created_at, consistency method),
written to a temp name, `fsync`ed, renamed atomically. A delivery (Telegram, S3, …) never deletes anything. Retention is
the only deleter and refuses to delete the last N verified artifacts per target. Verification = checksum + decompress test
(+ `PRAGMA integrity_check` for SQLite, header/trailer check for SQL dumps, full `pg_restore`
decompression for PostgreSQL). The bot never restores into production at all: it produces a
restore *plan* (integrity result, steps, warnings); isolated restore tests extract SQLite/files
artifacts into a throw-away directory. Database restore is a documented manual procedure.

### ADR-7 One notification engine
Every producer calls `notifier.emit(Event)`. The engine fingerprints events, applies per-severity cooldown, groups events of
the same category inside a window, honours per-user preferences, retries with exponential backoff, rate-limits sends, and
records delivery state. "Success" events are only emitted by code that has already verified success.

### ADR-8 Own minimal scheduler
`APScheduler` would be a new dependency for three schedule shapes (daily, weekly, interval). The scheduler persists
`last_run`/`next_run`, uses `zoneinfo` (Africa/Cairo supported), never runs a job just because the process started,
applies a missed-run policy (`skip` by default, `run_once` optional), and takes a database job lock so jobs cannot overlap.

### ADR-9 Localization layer
Message catalogs (`en`, `ar`, identical keys/placeholders, test-enforced) keyed by id. Menus,
buttons, handler messages and handler-visible errors go through the catalogs; detail text
generated inside services (plan blockers/warnings, backup/update statuses, notification
bodies, audit event types) is currently English in both languages. Language is a user setting.

### ADR-10 No generic shell
The `/ssh` capability is **removed**. Each legitimate administrative need becomes a typed operation with validated
parameters, fixed argv, timeout, output cap, audit entry. Anything that cannot be expressed that way is out of scope for
the bot and is done over real SSH by a human.

## Operation lifecycle

`request → authorize → plan (dry-run data) → confirmation row → confirm (consume token, re-plan, compare hash) →
lock → execute (persisted state at each step) → verify → record → notify`. State lives in `operations` so a crash leaves a
row that start-up marks `interrupted`.

## Data model

Defined in `app/infrastructure/database/migrations/0001_init.sql`: `users`, `roles`, `permissions`, `role_permissions`,
`services`, `containers`, `backup_targets`, `backup_jobs`, `backup_artifacts`, `backup_destinations`, `backup_deliveries`,
`update_checks`, `update_operations`, `dismissed_updates`, `http_cache`, `operations`, `notifications`,
`notification_deliveries`, `user_settings`, `system_settings`, `audit_events`, `confirmations`, `schedules`,
`job_runs`, `locks`. (`schema_migrations` is created by the migration runner itself, not by `0001_init.sql`.)
