# Phase 1 — Full Audit of the Three Existing Systems

> Historical document about the three legacy bots. The audit of gnode-ops itself
> (0.1.0-rc1) and its rc2 fixes are in `AUDIT-rc1.md` (source tree) and `CHANGELOG.md`.

Scope: everything in the supplied archive (`dashboard/`, `db-backup/`, `update-tracker/`).
Method: every source file was read; `.env` files were inspected by **variable name only**; databases were inspected on a copy;
claims marked **[verified]** were reproduced by running code or queries, **[evidence]** are inferred from data in the archive,
**[unverified]** could not be checked from the files available.

Status legend: Working · Partial · Broken · Missing · Security risk · Perf · Debt.

---

## 0. Blocking gap: System A (Dashboard bot) has no source code

`dashboard/` contains only `.env`, `data/state.json` and `data/audit.log`. There is no `main.py`, no Dockerfile, no compose file.

Where the source probably lives (from `audit.log`, 2026-06-22/23, [evidence]):

- on the server: `/root/projects/bots/telegram/dashboard/main.py` (also `.../mainNotifier/main.py`)
- upstream: GitHub repo `A-Ghanima/TDB`, file `main.py` (it was fetched with `wget` from `raw.githubusercontent.com`).
  From this workspace the repo returns HTTP 404 and no GitHub account is linked, so it is private or not reachable here.

Consequence, following the project rules: **the Dashboard review is NOT complete.** Nothing below about System A's *behaviour*
is verified. The new Server Overview / Docker Management features are built from the specification in the master prompt, not
from the old code. Parity with the old bot (see "Features inferred from data" below) stays an open item until `main.py`
is supplied (attach the file, or link GitHub so the repo can be attached read-only).

### System A — features inferred from data only (all [unverified])

| Feature | Evidence | Status |
|---|---|---|
| Roles: owner / admin / pending / blocked; `setrole` | `state.json.users`, 3 `setrole` audit events | Unverified |
| New users land in `pending` until approved | user `5001219217` role `pending` | Unverified |
| Container start / stop / restart / logs | audit events `start|stop|restart|logs <name>` | Unverified |
| Per-container restart counter, first-seen timestamps | `state.json.restart_counts`, `first_seen` | Unverified |
| Monitoring loop | `CHECK_INTERVAL=20` | Unverified |
| Battery low/recovered alert (laptop-style host) | `BATTERY_ALERT_PCT=20`, `BATTERY_RECOVER_PCT=30` | Unverified |
| UI sections (services / bots / network / monitoring) | `SECTION_SERVICES`, `SECTION_BOTS`, `SECTION_NETWORK`, `SECTION_MONITORING` | Unverified |
| Pseudo-terminal `/ssh` with working dir and timeout | `SSH_WORKDIR`, `SSH_TIMEOUT`, 157 SSH audit events | Unverified — **intentionally not carried over** |
| Admin command allow-list and destructive-pattern denylist | `ADMIN_SSH_ALLOW`, `DESTRUCTIVE_PATTERNS` | Unverified — replaced by typed operations |

### System A — security findings from the data we do have

| ID | Finding | Severity |
|---|---|---|
| A-S1 | `audit.log` contains **plaintext secrets**: of 157 SSH entries, 10 contain a literal Telegram bot token (one distinct token, pasted into commands and `.env` heredocs on 2026-06-23) and at least 4 more contain literal password / `BOT_TOKEN=` assignments, including a root-password change on 2026-05-07 (`chpasswd`). The log is a permanent plaintext copy. **[verified]** by pattern search; values deliberately not reproduced anywhere in this repo | High |
| A-S2 | The audit trail records *what an admin typed into a root shell* (157 of 188 events), including `curl … \| sh`, `sudo reboot`, `passwd`/`chpasswd`, `docker run -v <host path>`. A Telegram account takeover = root shell. **[verified]** | High |
| A-S3 | `ADMIN_SSH_ALLOW` is a prefix allow-list (`docker logs`, `systemctl`, …). Prefix matching on a shell string is bypassable (`docker logs x; id`). **[unverified: depends on code]** | High (probable) |
| A-S4 | Roles/users live in a JSON file next to a text log: no integrity, no transactions, no history of role changes beyond the log lines. | Medium |

**Rotate these now regardless of this project:** the bot token(s) that appear in `audit.log`, and — because the whole archive
(including three live `.env` files) has now been shared outside the server — the three Telegram bot tokens, the Docker Hub and
GHCR tokens, and the Nextcloud/Immich DB passwords. I never printed any of them, but they should be treated as exposed.

---

## 1. System B — `db-backup` (Backup bot)

### Feature inventory

| Feature | Status | Notes |
|---|---|---|
| Nextcloud MariaDB dump → gzip | **Partial** | works only if mysqldump succeeds; failures are masked (B-2) |
| Vaultwarden SQLite → gzip | **Partial** | live `cp` of a WAL database (B-3) |
| Telegram upload of files | **Partial** | no size check, no timeout, no retry (B-6) |
| Daily schedule at 02:00 | **Partial / likely broken** | env-less cron (B-5), UTC not Cairo, runs again on every restart |
| Immich DB backup | **Missing** | credentials present in `.env`, `postgresql-client` installed, nothing calls `pg_dump` (B-7) |
| Retention, checksums, manifests, verification, restore | **Missing** | |
| Failure notification | **Broken** | "All backups uploaded successfully!" is sent unconditionally (B-1) |

### Findings

| ID | Problem | Cause | Impact | Evidence |
|---|---|---|---|---|
| **B-1 (Critical)** | Local backup is deleted even when the Telegram upload failed; "success" message is sent regardless | `upload.py`: `send_file()` returns nothing, loop calls `os.remove(f)` unconditionally, last line sends the success text unconditionally; `res.ok` False is only `print`ed | A failed/oversized/timed-out upload **destroys the only copy** and still reports success | **[verified]** by reading `upload.py` lines 36-47 |
| **B-2 (High)** | A failed dump is stored as a valid `.gz` and reported as done | `mysqldump … \| gzip > file` under `set -e` without `pipefail`: the pipeline's status is gzip's | Empty/partial backups that look fine | **[verified]** by reading `backup.sh`; behaviour of POSIX pipelines is standard |
| **B-3 (High)** | Vaultwarden backup can be inconsistent or miss recent writes | `cp db.sqlite3`; WAL/-shm sidecars ignored; no `.backup`/`VACUUM INTO` | A restore may lose the latest vault items or be corrupt | **[verified]** from `backup.sh`; (the update tracker's inventory already knows the safe way: `/vaultwarden backup`) |
| **B-4 (High)** | No persistent local storage | `BACKUP_DIR=/tmp/backups`, compose has **no volume** for it | Combined with B-1, Telegram (50 MB bot limit) is the sole copy; local copies vanish on container recreate | **[verified]** `docker-compose.yml` has only the Vaultwarden mount |
| **B-5 (High, probable)** | The 02:00 cron job probably fails | `dcron` does not pass the container's environment to jobs; the job needs `BACKUP_DIR`, `NEXTCLOUD_DB_*`, `TELEGRAM_*` | Scheduled backups silently fail; the only backups that work are the ones taken at container start | **[unverified]** — check `/var/log/backup.log` inside the container |
| B-6 (Medium) | Upload robustness | `requests.post` without timeout; no size check against Telegram's 50 MB bot-API limit; no retry/backoff; blocking | Hangs forever on network stall; large DBs (Nextcloud) fail to upload | **[verified]** by reading code |
| B-7 (High) | Config/implementation gap: Immich DB | `.env` and `.env.example` define `IMMICH_DB_*` (filled in the real `.env`); `backup.sh` never uses them | The Immich Postgres database — the metadata of the whole photo library — has **no backup** from this system | **[verified]** |
| B-8 (Medium) | Full backup + upload on every container start | `entrypoint.sh` runs backup at start; compose uses `restart: always` | Every crash/redeploy re-uploads everything to Telegram | **[verified]** |
| B-9 (Medium) | One failure aborts the rest | `set -e` | If MariaDB is down, Vaultwarden is not backed up either | **[verified]** |
| B-10 (Low) | DB password in process arguments | `-p"$NEXTCLOUD_DB_PASSWORD"` | Visible in `/proc/*/cmdline` inside the container | **[verified]** |
| B-11 (Low) | Time zone | no `tzdata`, no `TZ` | "2 AM" is UTC, not Africa/Cairo | **[verified]** |
| B-12 (Debt) | Hardening | runs as root, writable FS, no healthcheck, no limits, no log rotation | | **[verified]** |

What is worth keeping: the idea (dump → compress → deliver), the static IP/network placement, `.env` + `.env.example` split.

---

## 2. System C — `update-tracker`

This is the most mature system (≈2,000 lines, structured logging, fixed-argv execution, 23 recorded operations in production).
It is **kept and extended, not rewritten**.

### Feature inventory

| Feature | Status | Notes |
|---|---|---|
| Compose service discovery via labels | Working | `docker_manager.Docker._ci`, `ctx_from` |
| GitHub releases/tags + ETag cache + rate-limit awareness | Working | `github.py` |
| Docker Hub / GHCR / GCR digest + tag lookup (anonymous bearer) | Working / Partial | private GHCR images cannot be checked (C-9) |
| Pinned-tag vs floating-tag logic, digest comparison, release-only state | Working | `version_checker.py` |
| Update inventory with groups (Immich, Loki) | Working | `inventory.json` (27 entries) |
| Pre-flight (compose identity, deps, stateful mounts, major-step limit, tag-edit plan) | Working | no disk-space / backup-integrity check |
| Dry-run default, one op at a time, timeouts, fixed argv, no shell | Working | `run()` uses `create_subprocess_exec` |
| Backup before update (mariadb/postgres dump, `cp`, vaultwarden `pre_exec`) | Partial | weak verification (size ≥ 100 B), never pruned |
| Compose/.env tag edit with atomic write + auto-restore before container is touched | Working | `compose_edit.py` |
| Health + application verification (`health`/`exec`/`http`) | Partial | multi-target bug (C-3) |
| Update All excludes `critical` | Working | `bulk_plan` |
| Telegram inline UI, history, settings | Partial | no RBAC, no search, English only |
| Persisted notification dedup + error cooldown | Working | `notifications` table |
| JSON logs with secret redaction | Working | `logutil.py` |
| Hardened container (read-only FS, `no-new-privileges`, mem/cpu limit, healthcheck, log rotation) | Working | |
| Rollback | **Partial** | compose files only; no previous digest/tag stored (C-5) |

### Findings

| ID | Problem | Cause | Impact | Evidence |
|---|---|---|---|---|
| **C-1 (High)** | No RBAC; confirmations not bound to user/time | `allowed_user_ids` is a flat list; `cfm:<unit>:<vk>` has no user binding, TTL or single-use | Any allow-listed user can do everything; button presses can be replayed until the update plan changes | **[verified]** `telegram_ui.py` |
| **C-2 (High)** | Raw, read-write `docker.sock` + `network_mode: host` | `docker-compose.yml`; a `socket-proxy` service already exists in the platform but is not used | Compromise of the bot = root on the host | **[verified]**. Note: `docker compose up` needs create/delete endpoints, so a proxy narrows but does not remove this risk |
| **C-3 (High, probable)** | Units whose containers span several Compose projects/tags verify against the wrong image | `match()` compares repo only (tag ignored); `_run_member` pulls `targets[0]`'s resolved image and uses one `expect_id` for **all** targets | Op #9 (Redis, `immich-redis` + `nextcloud_redis`): first container verified, second failed with "not running the new image" after 180 s → status `unhealthy` | **[evidence]** `tracker.db` op #9; root cause is a code-reading hypothesis to confirm against the live Compose files |
| **C-4 (Medium)** | False "failed" for floating tags | engine treats "pull produced no new image" as failure even though the checker said a new digest existed | Op #4 (`nginx:alpine`) and #23 (Loki): reported `failed` and, for Loki, the pull targeted `grafana/loki:3.7.10` while the container's tag was `latest` — i.e. Compose resolves to a different tag than the container runs. Pre-flight never compares *Compose-resolved image* with *running image ref* for floating tags | **[evidence]** `tracker.db` ops #4, #23 |
| **C-5 (High)** | Rollback is incomplete | Recovery only restores compose/env text; previous image digest/ID/tag is **not stored** | After a bad floating-tag update the old image may exist locally but nothing records which; recovery is manual archaeology | **[verified]** `docker_manager._recovery`, `operations` schema |
| C-6 (Medium) | Pre-flight lacks disk-space and backup-integrity checks; dump validation is `size >= 100` | | Truncated dump accepted; a full disk fails mid-pull | **[verified]** |
| C-7 (Medium) | Pre-update backups never pruned and live outside any backup catalogue | README: "never deleted" | Unbounded disk growth; not visible in a Backup Center | **[verified]** |
| C-8 (Medium) | **Version ordering treats prereleases as newer than finals** | `versions.key()` takes the first 10 numbers from any string: `1.2.3-rc1 → (1,2,3,1)` > `1.2.3 → (1,2,3,0)` | A beta tag could be offered as "update". Today masked by strict `tag_regex` in most inventory entries; breaks as soon as an entry lacks a regex or the GitHub-tags fallback is used | **[verified]** reproduced: `key('1.2.3-rc1') > key('1.2.3')` → `True`; same for `2.0.0-beta.2` |
| C-9 (Medium) | Registry client cannot use the configured GHCR credentials | `docker-config/config.json` has a `ghcr.io` login used only by `docker pull`; `registry.py` is anonymous | "GHCR authentication failure" scenario: checks fail for private images while pulls work | **[verified]** |
| C-10 (Medium) | Config drift | Running tree differs from the installer payload: `docker_manager.py` (`verify_by_service` hot-fix after op #8 — Nextcloud flagged unhealthy because the cron container has no HTTP), `inventory.json`, `docker-compose.yml`, `config.json`. Re-running the installer would regress the fix | **[verified]** by extracting the payload and diffing |
| C-11 (Low) | Notification delivery | `_send` loops users, no retry/backoff/rate limit, no delivery record | A Telegram outage silently drops alerts | **[verified]** |
| C-12 (Low) | SQLite without foreign keys or migrations | `CREATE TABLE IF NOT EXISTS` only | Cannot evolve schema safely | **[verified]** |
| C-13 (Debt) | Stray files | `*.bak.*`, `*.bak-fix`, 0-byte `sh`, WAL/SHM files inside `data/` | | **[verified]** |
| C-14 (Debt) | UI | strings inline (no localisation), no search, history limited to last 10, no cancel for Update All | | **[verified]** |

Behaviour that must be **preserved** (tests will pin it): fixed-argv execution, only `compose pull/up -d --no-deps <svc>`
mutating commands, no `down`/prune/volume, dry-run default, one-at-a-time lock, `vk` change aborts a confirmed update,
Update All skips `critical`, stale `running` operations marked `interrupted` on startup, no automatic DB restore.

---

## 3. Cross-system gaps

| Gap | Today | Target |
|---|---|---|
| Identity | 3 bot tokens (3 distinct values **[verified]** by fingerprint), 3 user lists (`config.json`, `state.json`, one chat id) | 1 token, 1 `users` table with roles |
| Audit | text log (A), `operations` table (C), stdout (B) | one `audit_events` table + structured JSON logs |
| Backups | B's cron job and C's pre-update backups use different formats and locations | one Backup Engine; update pre-flight asks it for a verified restore point |
| Notifications | each bot talks to Telegram on its own | one engine with dedup/cooldown/priority/grouping/delivery state |
| Scheduling | `crond` (B), `asyncio` loop (C), polling loop (A) | one scheduler with persisted last-run and locks |
| Docker access | A: unknown; C: raw socket | one `DockerManager` with typed operations and an allow-list |
| Secrets | `.env` per system, secrets inside logs (A) | one env contract, redaction on all log paths |

## 4. Data inventory for migration

| Source | Content | Plan |
|---|---|---|
| `update-tracker/data/tracker.db` | 28 services, 23 operations, 32 notification keys, 1 dismissal, 29 HTTP-cache rows, 4 settings. `integrity_check = ok`, WAL mode | import operations, dismissals, notification keys; **skip** `http_cache`, `services` (recomputed by first scan) |
| `dashboard/data/state.json` | 4 users (2 admin, 1 blocked, 1 pending), 74 `first_seen`, 4 `restart_counts` | import users + roles; first_seen/restart counts into `containers` as history |
| `dashboard/data/audit.log` | 188 lines: 157 SSH entries, 31 others (3 role changes, start/stop/restart/logs) | import **only** the 31 non-SSH events; SSH lines are **not** imported as allowed commands and are never stored as text (only a count in the migration report); the original file must be archived offline, then removed from the server tree |
