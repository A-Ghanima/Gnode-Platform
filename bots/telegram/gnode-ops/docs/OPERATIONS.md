# Operations

## Configuration

Everything comes from environment variables (`.env`, mode 600, never committed).
`python -m app.main --check` validates the configuration **and writes**: it applies
database migrations, syncs roles/bootstrap admins, backup targets and schedules, and
contacts Docker/GitHub/registries to validate the inventory. It exits without polling
Telegram. Invalid values — including a missing/invalid backup-targets or inventory
file — fail with the variable/file name (never a secret value) and a non-zero exit.
Do not run `--check` with production `DATA_DIR`/`BACKUP_ROOT` unless you intend those
writes; use scratch paths for validation (README, "Host-side validation").

| Variable | Default | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_BOT_TOKEN_FILE` | required | a new token; do not reuse the three legacy ones |
| `SUPER_ADMIN_IDS` | required | numeric ids, comma separated; add a second super admin. Removing an id revokes that user at next start |
| `TZ`, `BOT_LANGUAGE` | `Africa/Cairo`, `en` | schedules use `TZ`; `ar` is supported |
| `LOG_LEVEL`, `LOG_DIR` | `INFO`, `$DATA_DIR/logs` | JSON logs |
| `DATA_DIR`, `BACKUP_ROOT` | `/data`, `/backups` | **must match the compose mounts**; the healthcheck reads `/data/heartbeat`, so changing `DATA_DIR` in compose requires changing the healthcheck too |
| `DRY_RUN` | `true` | update engine only plans |
| `UPDATES_ENABLED`, `GNODE_ROOT`, `CONFIG_DIR`, `INVENTORY_FILE` | `false`, -, `config`, `config/inventory.json` | `GNODE_ROOT` is mounted at the same host path; label paths outside it are refused |
| `SCAN_INTERVAL_MINUTES` | `360` (min 15 effective) | update scan interval |
| `BACKUP_TARGETS_FILE` | `config/backup_targets.json` (`/app/config/...` in compose) | |
| `BACKUP_DAILY_AT`, `BACKUP_SCHEDULE_ENABLED` | `02:00`, `true` | |
| `BACKUP_KEEP_LAST`, `BACKUP_KEEP_DAYS`, `BACKUP_MIN_FREE_MB`, `BACKUP_MIN_INTERVAL_MINUTES` | `7`, `30`, `1000`, `60` | retention / space / scheduled-skip |
| `BACKUP_JOB_TIMEOUT_SECONDS`, `BACKUP_DUMP_ATTEMPTS` | `3600`, `2` | |
| `BACKUP_TELEGRAM_DELIVERY`, `BACKUP_TELEGRAM_MAX_MB` | `false`, `49` | artifacts are unencrypted; off by default |
| `BACKUP_MOUNTED_DIR`, `BACKUP_MOUNTED_NAME` | -, `mounted` | optional off-host mounted destination; required by default when set |
| `BACKUP_REQUIRED_DESTINATIONS` | mounted dir if set, else none | comma list, e.g. `telegram,mounted`; retention never deletes the last unconfirmed copy; delivery failures are reported and retried |
| `ALERT_CPU_PERCENT`, `ALERT_MEMORY_PERCENT`, `ALERT_DISK_PERCENT` | `90` | |
| `ALLOW_GROUPS`, `ALLOWED_GROUP_IDS` | off | groups ignored otherwise. In an allowed group every reply (logs, plans, user lists) is visible to all members — prefer private chat |
| `CONFIRMATION_TTL_SECONDS` | `120` | confirm + second-approval window |
| `DOCKER_HOST` | socket-proxy (set by compose) | do not set for the default posture; raw socket is an explicit override (compose header) |
| `DOCKER_GID` | required by compose | gid of `/var/run/docker.sock`, used by the socket-proxy |
| `DOCKER_PROXY_POST`, `DOCKER_PROXY_ALLOW_START/STOP/RESTARTS` | `0` | opt-in container control through the proxy (compose header) |
| `GITHUB_TOKEN` / `_FILE`, `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` / `_FILE` | - | registry/GitHub rate limits and private images |
| `CRITICAL_CONTAINERS`, `SELF_CONTAINER_NAME` | -, `gnode-ops` | extra critical containers; the container the bot may not stop/update |

Database passwords for backup targets are read from the environment variables named by
`password_env` in `backup_targets.json`; sensitive names (bot/GitHub/DockerHub tokens)
are refused there.

## First run and volumes

`/data` and `/backups` are named volumes (`gnode-data`, `gnode-backups`) initialised
owned by uid 10001, so the first `docker compose up` is writable with no setup.
Replacing them with bind mounts requires `mkdir -p ./data ./backups && sudo chown
10001:10001 ./data ./backups` first (Docker auto-creates missing bind sources as root).
rc1 bind-mount data is not migrated automatically: copy `./data`/`./backups` into the
named volumes (or keep chowned bind mounts) before switching. `GNODE_ROOT` projects:
the bot needs write access to compose/.env files only for update execution; keep the
mount `:ro` while updates are disabled.

## Scheduled jobs

| Job | When | Notes |
|---|---|---|
| `backup.daily` | `BACKUP_DAILY_AT` | skips targets backed up in the last 60 min |
| `backup.retention` | 04:30 daily | deletes only what retention rules allow |
| `backup.verify` | Sunday 05:00 | re-verifies the newest artifact of each target |
| `monitor.sample` | every 5 min | threshold alerts with cooldown |
| `housekeeping` | 03:30 daily | purges old notifications, confirmations, audit rows, expired locks |
| `updates.scan`, `updates.pins` | every `SCAN_INTERVAL_MINUTES` (min 15), 04:00 | only when updates are enabled |

After a restart no job fires immediately; missed runs are skipped (`skip` policy), the next run time is stored before a job starts,
and a job holding its lock is reported as `skipped_busy`. Orphaned `running` operations and jobs are marked `interrupted` at start-up.

## Verification commands (what was run for this release)

```bash
ruff check app tests scripts          # lint incl. security rules (S)
mypy                                  # strict-ish type check of app/
pytest                                # unit, integration, failure, security, backup, update, bot, bootstrap, architecture tests
bandit -r app -ll                     # medium/high findings: none (6 reviewed false positives are annotated)
pip-audit -r requirements.txt         # no known vulnerabilities at the time of the run
docker compose config -q              # compose syntax (needs DOCKER_GID and an .env file)
```

Not run here: `docker build` (no daemon in the build sandbox; CI does it) and anything against real Telegram or the real Docker daemon.

## Go-live checklist (nothing is done for you)

1. **Rotate secrets** that were exposed (three bot tokens, Docker Hub/GHCR tokens, Nextcloud and Immich DB passwords). Create a *new* bot token for this bot.
2. Create `.env`; `stat -c %g /var/run/docker.sock` → `DOCKER_GID`; put your numeric Telegram id in `SUPER_ADMIN_IDS` (add a second super admin, otherwise critical operations can never be approved).
3. Write `config/backup_targets.json` (map Nextcloud DB, Vaultwarden, Immich DB and the files you care about). Give each of the 10 stateful services a `backup_target` or `backup_exempt` in the inventory (3 of them, `immich-server`, `prometheus`, `loki`, had no backup at all before).
4. `python -m app.main --check` (scratch paths first — it writes; see Configuration) and read the output. Copy both `config/backup_targets.example.json` and `config/inventory.example.json` to their real names and edit them.
5. Migrate legacy data **as a dry run first** (`MIGRATION.md`).
6. Start with `DRY_RUN=true`, `UPDATES_ENABLED=false` and the default read-only socket-proxy. Check `/start`, Status, Docker list, then opt in to container control (`DOCKER_PROXY_*`) and try a harmless action on a non-critical container, "Run backup now" (plan + confirm), **then restore that backup to a scratch location**.
7. Mirror `BACKUP_ROOT` off the host. Without this a disk failure loses everything.
8. Enable updates in dry-run, read several plans, then switch `DRY_RUN=false` for one non-critical service before anything else.
9. Only then stop the three old bots (keep their data untouched for a few weeks).

## Runbook

| Symptom | Check |
|---|---|
| Container unhealthy | the healthcheck reads the age of `/data/heartbeat` (30 s writer). Stale = the event loop is stuck or the process is dead: `docker logs gnode-ops` |
| Bot silent | token valid? `docker logs` for `main.polling_error`; users get a reference id in errors, grep it in the JSON log |
| "Docker is not reachable" | socket mount, `DOCKER_GID`, daemon up. The bot keeps running and reports it |
| Backup failed | notification names the target; audit and `backup_jobs` have the reason; try the standalone verifier on the last good artifact |
| Update shows "blocked" | open the plan: reasons are listed (no backup target, tag mismatch, disk space, compose edit not possible) |
| A restart happened mid-operation | the operation is `interrupted`; nothing is re-run. Inspect the container, follow the stored recovery plan if needed |
| Locked out | add your id to `SUPER_ADMIN_IDS` and restart; bootstrap ids are re-asserted at start |

Logs are JSON lines in `LOG_DIR` and stdout (rotated by Docker: 5 MB x 3). The audit trail is the `audit_events` table (also shown
in the bot for admins). Back up `/data/gnode-ops.db` too: it is itself a recommended backup target (SQLite type).

## Upgrading gnode-ops itself (and rolling back)

The running version is `app.__version__` (logged at startup; `CHANGELOG.md` per release).
Tag each built image with its version before replacing it, so rollback has an image:

```bash
docker tag gnode/gnode-ops:local gnode/gnode-ops:0.1.0-rc1   # retain the previous image
# unpack the new release over the checkout (keep .env and config/*.json), then:
docker compose build && docker compose up -d
docker logs gnode-ops | head    # confirm the new version and clean start
```

Database migrations run at start-up; before applying a pending migration the bot writes
a private snapshot under `$DATA_DIR/db-snapshots/`. Config compatibility: new variables
have safe defaults; removed/renamed variables are called out in `CHANGELOG.md`.
Rollback: `docker compose down`, set `image: gnode/gnode-ops:<previous>` (or rebuild the
previous tarball), `docker compose up -d`. If the new version applied a migration the old
code cannot read, restore the pre-migration snapshot into the `gnode-data` volume first
(stop the bot, replace `gnode-ops.db`, remove `-wal`/`-shm`, start). Backups in
`gnode-backups` are plain artifacts + manifests and stay readable by
`scripts/verify_backup.py` regardless of bot version.
