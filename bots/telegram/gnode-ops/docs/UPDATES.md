# Updates

Updates are **off** until `UPDATES_ENABLED=true`, and **dry-run** until `DRY_RUN=false`. In dry-run the engine builds the whole plan
and runs its checks but changes nothing.

## Inventory (`config/inventory.json`)

One entry per service or group. Unknown fields are rejected. The legacy file loads unchanged except for legacy `backup`
fragments, which produce a warning and are ignored.

| Field | Meaning |
|---|---|
| `id` (`[a-z0-9-]`, ≤24), `name`, `group` | identity; services sharing a `group` are updated as one unit |
| `image`, `containers` | the image repository and the Compose service/container names |
| `github`, `github_mode`, `tag_regex`, `registry_tags` | where the newest version comes from; regexes keep prereleases out |
| `update_policy` | `manual` (default) or `never` (the new version is still reported, but any update plan is blocked) |
| `critical` | needs a super admin plus a second approver; skipped by Update All |
| `stateful`, `backup_target`, `backup_exempt` | stateful units need a verified pre-update backup or an explicit exemption |
| `verify`, `verify_by_service` | `health`, `exec` (fixed argv list) or `http` (container IP and port) |
| `max_major_step` | refuse to jump more than N major versions |
| `version_probe` | read the running version from inside the container (fixed argv) |

## What happens on "Update"

1. **Plan**: identify containers by exact container name / Compose project+service (never by bare service name across projects); compare the Compose-resolved image with the running image (a mismatch for floating tags is a **blocker**); check each target container separately, including every replica; resolve the exact tag/digest; check the compose/.env edit is possible (anchors, digest pins and untagged images are refused); disk space; major-step limit; prerelease ordering (a final release is newer than its own release candidates, including via `registry_tags`). Label-supplied paths outside `GNODE_ROOT` are refused. Planning runs `docker compose config`, so it is not purely passive.
2. **Blockers** stop the process and are shown with reasons. Stateful units without a backup target are a blocker.
3. **Confirmation** bound to you and to the plan hash, which covers the full compose content, the compose context and the resolved image digest. If anything in the plan changes the confirmation is void. Critical units need a second super admin, who is shown the from→to plan and can reject it.
4. **Execute**, one operation at a time (DB lock): backup through the Backup Engine and **verify it** (stateful only), pin it; store the previous image id/tag/digest, container name and compose edits; edit the tag with an atomic write; `docker compose pull <svc>`; `docker compose up -d --no-deps <svc>`; verify each container runs the new image and passes its check.
5. **Result**: success, failed or aborted. "Pull produced no new image" for a floating tag is *aborted*, not failed. The pre-update backup is unpinned `pin_days` (7) after a verified success.

Timeouts (code defaults, `UpdateSettings`): pull 900 s, up 300 s, health 180 s, settle 20 s.
Update All plans every non-critical unit, lists the skipped critical ones, asks one confirmation and runs the units sequentially.

## Rollback: what exists and what does not

- If the compose/env edit or pull fails **before the container is replaced**, the text files are restored automatically.
- After the container was replaced and verification fails, the status is `failed` with a **recovery plan** built from the stored
  data (previous image id and tag, the edited files, the backup artifact id). **Nothing is rolled back automatically** and no
  database is ever restored automatically. You follow the plan by hand.

## HTTP checks need network reachability

15 of the 28 legacy services use `verify.type = http` against the container IP. The default compose file uses a bridge network, from
which those addresses are generally unreachable, so those updates would fail verification. Options: add the override
`docker-compose.hostnet.yml` (as the old tracker did; less isolated), join the bot to each target's network, or change those
entries to `health`/`exec`. Decide before enabling updates for them; this was not exercised against your real stack.

## Registries and rate limits

GitHub is queried with ETag caching and honours rate limits (`GITHUB_TOKEN` raises the limit). Registry checks use anonymous bearer
tokens, or `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` for Docker Hub. Private GHCR images are not checked unless credentials are added
per host in code (`RegistryClient(credentials=...)`; only Docker Hub is wired through the environment today).
