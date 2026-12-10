# Gnode Operations Bot — 0.1.0-rc6

One Telegram bot that replaces three: the Dashboard bot (server status, Docker control), the DB Backup bot and the Docker Update
Tracker. One token, one database, one permission model, one audit trail, one notification engine.

> **Status: release candidate 2, not yet deployed.** rc2 fixes the findings of the full audit of rc1
> (see `CHANGELOG.md`). It passes its automated tests, linters and security scans (see
> `docs/OPERATIONS.md` for the exact commands), but it has **never run against your production Docker daemon or your real
> Telegram bot**. The legacy Dashboard bot's source was not available, so its behaviour was rebuilt from the specification, not
> ported (`docs/AUDIT.md`, section 0). Read "What is and is not done" before cutting over.

## What it does

| Area | Capabilities |
|---|---|
| Server | CPU / memory / disk / load / uptime, container summary, threshold alerts with cooldown |
| Docker | List, inspect, logs (redacted), start / stop / restart with a plan and confirmation. No delete, prune, run, exec or shell |
| Backups | MariaDB/MySQL, PostgreSQL, SQLite (online backup API) and file targets; checksum, manifest, verification, retention, restore **plan**, isolated restore **test** (SQLite, files) |
| Updates | GitHub / registry version detection, pinned and floating tags, per-service plan, dry-run by default, verified pre-update backup for stateful services, post-update health verification |
| Access | Roles `read_only < operator < admin < super_admin`; critical operations need a second super admin |
| Operations | Persisted scheduler, one notification engine with dedup/retry, structured redacted JSON logs, audit table, English and Arabic UI |

## Quick start

### Container (the supported deployment)

```bash
cp .env.example .env && chmod 600 .env        # fill TELEGRAM_BOT_TOKEN, SUPER_ADMIN_IDS (numeric ids), DOCKER_GID
cp config/backup_targets.example.json config/backup_targets.json   # edit
cp config/inventory.example.json config/inventory.json             # edit; needed before enabling updates
docker compose up -d --build
```

First `up` needs no `mkdir`/`chown`: `/data` and `/backups` are **named volumes**
(`gnode-data`, `gnode-backups`) initialised owned by the bot's uid 10001. If you replace
them with host bind mounts, create and chown them first
(`mkdir -p ./data ./backups && sudo chown 10001:10001 ./data ./backups`), otherwise the
bot cannot write its database, heartbeat or backups. `GNODE_ROOT` (your compose projects)
is mounted at the same host path; the bot uid needs write access to a project's
compose/.env files only if you enable update execution — append `:ro` to that mount while
updates stay disabled. By default the bot talks to a **read-only Docker socket-proxy**
(list/inspect/logs); container control and update execution are explicit opt-ins
(`docs/SECURITY.md`, header of `docker-compose.yml`).

### Host-side validation (`--check`)

`--check` is **not** read-only: it applies database migrations, syncs roles/bootstrap
admins, backup targets and schedules, and contacts Docker/GitHub/registries to validate
the inventory. Run it against a scratch `DATA_DIR`/`BACKUP_ROOT`, never with production
paths unless you intend those writes. On the host the container paths in `.env.example`
do not exist, so override them:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env        # fill token/ids; DOCKER_GID is unused on the host
cp config/backup_targets.example.json config/backup_targets.json
cp config/inventory.example.json config/inventory.json
mkdir -p .check/data .check/backups
DATA_DIR=$PWD/.check/data BACKUP_ROOT=$PWD/.check/backups \
  BACKUP_TARGETS_FILE=config/backup_targets.json .venv/bin/python -m app.main --check
```

A missing/invalid backup-targets or inventory file is a hard failure (non-zero exit),
not a warning. Run it for real only after reading `docs/OPERATIONS.md` (go-live checklist).

## Documentation

| File | Content |
|---|---|
| `docs/AUDIT.md` | Phase 1: what the three old systems really did, with findings |
| `docs/ARCHITECTURE.md` | Layers, decisions, honest implementation status |
| `docs/SECURITY.md` | Threat model, Docker socket risk, what is and is not protected |
| `docs/BACKUP.md` | Backup engine, retention, verification, restore procedures |
| `docs/UPDATES.md` | Update engine rules, inventory format, rollback reality |
| `docs/OPERATIONS.md` | Configuration, go-live checklist, runbook, tests and scans |
| `docs/MIGRATION.md` | Importing the legacy data and cutting over safely |
| `CHANGELOG.md` | Release history (rc1, rc2 audit fixes) |

## What is and is not done

Implemented and covered by automated tests (with fakes for Telegram, Docker and registries):
the table above, the migration importer, crash recovery marking, and the architecture rules
(no shell, layering, no secrets in the repo). "Covered by tests" is not "proven in
production" — see the list below.

Not done, deliberately stated:

- **Dashboard parity is unverified** (source not provided). Battery alerts, the "bots / network" sections and the old UI layout do not exist.
- **Docker image was not built in the audit sandbox** (no Docker daemon there). The Dockerfile and compose files are validated
  statically (`docker compose config`, hardening tests); CI builds the image and smoke-tests it.
- **Backups are not encrypted** and only go to local storage (optionally Telegram, off by default). No S3 or remote destination.
- **Database restore is never automatic** and a restore into a disposable database *server* is documented, not automated.
- **No automatic rollback** of an update after the container has been replaced: the engine stores the previous image id and prints a recovery plan.
- **All 10 stateful services in the legacy inventory are blocked from updating** until each gets a `backup_target` or `backup_exempt` (the legacy shell `backup` fragments on 7 of them are ignored by design). 3 of them (immich-server, prometheus, loki) had no backup of any kind in the legacy system.

Licensed under the MIT License (`LICENSE`).
