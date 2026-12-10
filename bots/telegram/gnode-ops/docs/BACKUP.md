# Backups

## What a backup is

For each target the engine produces an **artifact** plus a `.manifest.json` next to it, in `BACKUP_ROOT/<target-id>/`:

| Target type | Method | Artifact |
|---|---|---|
| `mariadb`, `mysql` | `mariadb-dump` (or `mysqldump`) with `--single-transaction`, password passed through the environment, never argv | `<id>-<UTC stamp>-j<job>.sql.gz` |
| `postgres` | `pg_dump --format=custom --file=` | `.dump` |
| `sqlite` | SQLite online backup API (consistent even with WAL and a running app; a raw `cp` is never used) | `.sqlite3.gz` |
| `files` | tar.gz of listed paths under `allowed_roots`, with excludes | `.tar.gz` |

Sequence per target: dump to `*.partial` → fsync → SHA-256 → **verify before it gets its final name** → write manifest → atomic
rename → record in the database (orphans from a crash in that window are reconciled at start-up). A failed dump leaves no artifact and the job is reported as failed; one failing target does not
stop the others. Passwords and users come from environment variables named in `config/backup_targets.json` (`password_env`,
`user_env`, `database_env`); the file itself holds no secrets.


> **TLS (changed in rc2):** database targets default to `tls: "default"` — MariaDB `--ssl --ssl-verify-server-cert`,
> MySQL `REQUIRED`, PostgreSQL `sslmode=require`. If your DB server has no TLS or a self-signed cert the dump will now
> fail instead of silently going plaintext: install a proper CA in the container, or explicitly set `"tls": "disabled"`
> per target (only on a trusted container network). `password_env` may not name bot secrets (`TELEGRAM_*`, `GITHUB_*`,
> `*_TOKEN`, …). Files backups no longer archive symlinks. Manual backup runs are quota-limited (6/hour/target set,
> `force` bypasses for admins).

Scheduled runs: daily at `BACKUP_DAILY_AT` in `TZ`. A scheduled run skips a target backed up less than 60 minutes ago, so a
restart or a double trigger cannot create a storm. **Starting the container never starts a backup** *(test)*.

## Verification levels (never overstated)

| Level | Types | What is proven |
|---|---|---|
| full | `sqlite`, `files` | the artifact is restored into a throw-away directory: SQLite `integrity_check` passes and has tables; the archive extracts |
| structural | `mariadb`, `mysql` | checksum, complete gzip stream, dump header **and completion marker** (truncated dumps are rejected) |
| full decompression | `postgres` | checksum + `pg_restore --file=/dev/null` reads every data block (not just the TOC); without `pg_restore` verification fails rather than passing |

A structural check does **not** prove that the dump loads into a database server. Do that quarterly by hand (below).
`verify_latest` re-checks the newest artifact of every target (weekly, Sunday 05:00, and on demand). A failure raises an
error notification.

## Retention

Daily at 04:30. Defaults: keep the newest 7 artifacts per target and anything younger than 30 days (`BACKUP_KEEP_LAST`,
`BACKUP_KEEP_DAYS`). It never deletes the newest N artifacts or the newest N **verified** ones, never a pinned artifact (the
update engine pins its pre-update backup), and never one that is not yet confirmed at a *required* destination. Deletion happens
only in retention, never in delivery. "Retention preview" in the bot shows what would go and deletes nothing.

## Delivery

Local storage is the destination. Telegram upload is **off** by default (`BACKUP_TELEGRAM_DELIVERY=false`) because artifacts are
not encrypted. An optional mounted directory (`BACKUP_MOUNTED_DIR`, e.g. an rclone/NFS mount) is a second destination.
Destinations listed in `BACKUP_REQUIRED_DESTINATIONS` (a configured mounted dir is required by default) are
*required*: retention never deletes the last copy not confirmed there, a failed required delivery makes the job
report failure (not success), and failed deliveries are retried by a later sweep. If Telegram delivery is enabled,
files larger than 49 MB are not sent (Bot API limit) and the failure is reported; the local copy is
never removed because of a delivery result. **There is no off-host copy by default: a local-only backup does not survive the loss
of the server.** Mirror `BACKUP_ROOT` yourself (rsync/rclone to another machine) until a remote destination exists. S3 and remote
storage are **not implemented**.

## Standalone verification (no bot needed)

```bash
python3 scripts/verify_backup.py /path/to/artifact                 # checksum + content checks, stdlib only
python3 scripts/verify_backup.py /path/to/artifact --restore-to /tmp/restore-test   # sqlite/files only: extract into a NEW empty dir
```

Exit 0 means verified; 1 means verification failed; 2 is a usage error. The script
**fails** (never prints OK) when it cannot actually verify: no manifest checksum for a
Postgres dump, missing `pg_restore`, a manifest whose type/size/sha256/name does not
match the artifact, or content that does not parse. `--restore-to` is refused for
MariaDB/MySQL/Postgres artifacts (they need a database server — see restore procedures)
instead of creating an empty directory. Decompression is size-capped
(`--max-decompressed-mb`). The script is in the source tree, not in the Docker image.

## Restore procedures (manual, documented, not automated)

The bot produces a **restore plan** (integrity result, ordered steps, warnings, dependent containers to stop) and never restores
into production. Always restore into a new place first:

1. Verify: `scripts/verify_backup.py <artifact>`.
2. **MariaDB/MySQL:** create an empty scratch database, `gunzip -c file.sql.gz | mariadb -h <scratch> -u <user> -p <scratch_db>`; compare row counts of key tables with production; only then plan the real restore.
3. **PostgreSQL:** `createdb scratch && pg_restore --dbname=scratch --no-owner file.dump`.
4. **SQLite (Vaultwarden):** `gunzip -c file.sqlite3.gz > restored.db`, `sqlite3 restored.db 'PRAGMA integrity_check'`. For the real restore stop the container, keep the old file, copy the restored file in, remove stale `-wal`/`-shm`, start, log in.
5. **Files:** `tar -xzf file.tar.gz -C /new/dir`, inspect, then copy over.
6. For a real restore stop the dependent containers first (listed in the plan), take a fresh backup of the current state, restore, start, verify the application.

These steps were **not rehearsed on your servers**. Schedule a restore drill after go-live and write the date down.

## Targets that must exist before updates are allowed

Every service marked `stateful` in the update inventory needs a `backup_target` (a target id above) or an explicit
`backup_exempt`. In your legacy inventory **all 10 stateful services** (npm, crowdsec, vaultwarden, nextcloud, immich-server,
mariadb, immich-pg, grafana, prometheus, loki) currently have neither, so their updates are blocked. Seven of them carry legacy
shell `backup` fragments, which are ignored by design (never executed); `immich-server`, `prometheus` and `loki` had no backup at all.
Map them to targets in `config/backup_targets.json`; see `MIGRATION.md`.
