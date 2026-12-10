# Gnode Update Tracker

Telegram bot that discovers your Docker services, compares them with GitHub releases and registry images
(Docker Hub, GHCR, GCR), and lets you update **one service at a time, only after you press Confirm**.

## Safety model
- Only user IDs in `config.json` → `allowed_user_ids` can talk to the bot. Everyone else is rejected. Private chats only.
- Telegram text never reaches a command line. Callback data is matched against `inventory.json` ids; commands are fixed argv lists (no shell).
- The only mutating Docker commands: `compose pull <svc>` and `compose up -d --no-deps <svc>` (plus `docker pull` for base images). No `down`, no volume or prune commands.
- Compose project/file/service come from the container's Compose labels. If they can't be identified, the update is refused.
- Compose files are never changed for floating tags. For pinned tags the bot backs up the file(s), edits only the tag (or the `.env` variable it uses), validates `docker compose config`, and restores the files automatically if anything fails *before* a container is touched.
- Success is only reported after: new image running, container healthy (or stable), and the configured application check passes.
- Failures never auto-restore database backups; you get manual recovery commands.
- One operation at a time (lock). All commands have timeouts.
- **`dry_run` is ON by default.** Pre-flight checks run for real, but no file, image or container is changed.
- The bot has no public ports. Mounting `docker.sock` is root-equivalent on the host: that is why access is allow-listed and commands are fixed. Don't expose the bot's host/user to others.

## Install
```sh
cd ~/Gnode/bots/telegram/update-tracker
cp .env.example .env && chmod 600 .env       # fill TELEGRAM_BOT_TOKEN, GNODE_ROOT (absolute path), optional GITHUB_TOKEN
# edit config.json -> "allowed_user_ids": [your numeric Telegram id]   (ask @userinfobot)
docker compose up -d --build
docker compose logs -f
```
`GNODE_ROOT` is mounted at the same absolute path inside the container, because Compose labels contain host paths.
Backups go to `${GNODE_ROOT}/backups/update-tracker/<timestamp>-<service>/`.

## First run (do not skip)
1. `/start` → **Check Updates**.
2. `/validate` (or Settings → Validate inventory). It tests every GitHub repo and image/tag in `inventory.json`. Fix entries marked ❌ (some repos/tags in the inventory were not verified: MariaDB/server, immich-app/postgres, google/cadvisor, grafana/promtail).
3. Run a **dry-run** update of a harmless service (e.g. a node exporter) and read the log.
4. Set `"dry_run": false` in `config.json` (or `DRY_RUN=false`) and `docker compose up -d`.

## Commands and buttons
`/start` dashboard · `/scan` · `/status` · `/validate` · `/help`.
Dashboard: Check Updates, All Services, Available Updates, Update History, Settings.
Update card: **Update** → confirmation screen with pre-flight → **Confirm Update** / **Cancel**; **Details**; **Dismiss**
(silences that exact version; a newer one notifies again). **Update All** shows a separate confirmation. It excludes anything
marked `critical` (databases, CrowdSec, Vaultwarden, Nextcloud, NPM, Socket Proxy…) and anything with failing pre-flight; those are updated individually.

## How versions are decided
- **Pinned tag** (`1.2.3`, `v1.2.3-alpine`, or matching `registry_tags.regex`): GitHub release → candidate tags (same `v`/suffix style) → must exist in the registry, else registry tag list. Result `UPDATE_AVAILABLE` (tag exists) or `RELEASE_AVAILABLE` (GitHub only, no image yet).
- **Floating tag** (`latest`, `release`, `alpine`, `3.12-alpine`, `31`): the running image's RepoDigest is compared with the registry digest of the same tag. `latest` is never assumed to be the newest stable release.
- Actual app version: `version_probe` (exec in container) or the `org.opencontainers.image.version` label.
- Statuses: Update available · GitHub release available (no image) · Up to date · Update unavailable · Version detection failed · Detected, not tracked.
- Services sharing an upstream use `group` (Immich server+ML, Loki+Promtail): one card, one notification, one update. Nextcloud and its cron container share an image, so both are recreated together.
- GitHub: ETag + TTL cache in SQLite (304s are free), rate-limit aware, falls back to cached data.

## inventory.json
Per service: `image`, `github`, `group`, `critical`, `stateful`, `update_policy` (`never` = detect only), `tag_regex`, `registry_tags`,
`verify` (`health` | `exec` | `http`), `backup` (`dump`: mariadb/postgres, `pre_exec`, `cp`), `version_probe`, `max_major_step`, `notes`.
Stateful services need persistent mounts. A configured backup that fails blocks the update. Check `backup` paths for your containers.
Custom containers use `"kind": "custom"` and are never updated. Base images (`kind: base_image`) are only pulled; rebuild images built FROM them yourself.

## Notifications
New update (once per version, persisted in SQLite so restarts don't repeat), update completed/failed/unhealthy, GitHub/registry/Docker failures (once per 24h).
More than `max_individual` new updates → one digest message.

## Files
`tracker.py` entry · `config.py` · `database.py` · `github.py` · `registry.py` · `versions.py` · `version_checker.py` · `docker_manager.py` (Docker, Compose, update engine) · `compose_edit.py` · `telegram_ui.py` · `notifier.py` · `logutil.py` (JSON logs, secrets redacted) · `errors.py`.

## Troubleshooting
- "compose file not visible to the bot": `GNODE_ROOT` must be the exact host path that contains the projects.
- Immich uses `${IMMICH_VERSION:-release}`: that's a floating tag (digest compare). If you pin it in `.env`, the bot edits that `.env` line.
- Recovery after a failed update is printed in Telegram and stored in Update History.
- Old backups are never deleted by the bot; prune `backups/update-tracker` yourself.
