# Changelog

## 0.1.0-rc6 (2026-12-09)

- Charger alerts are now near-instant: power checked every 10s in a background loop (was 1-minute schedule + group window, up to ~90s), disconnect severity critical so no grouping delay.

- Fix charger alert on real hardware: mounting only `/sys/class/power_supply` left dangling symlinks; compose now mounts whole `/sys` read-only at `/host-sys`.

- Laptop-as-server: charger-disconnect alert within ~1 minute (host `/sys/class/power_supply` mounted read-only at `/host-power`), reconnect resolve, low-battery critical alert (`ALERT_BATTERY_PERCENT`, default 20), battery line in Server status. Config permission errors degrade instead of crash-looping.
- Fix rc3 Dockerfile: `COPY --chmod=a+rX` plus an inline comment is invalid (build failed). Now `COPY --chmod=755` with the comment on its own line.

- Fix crash loop on first real deployment: `0002_audit_fixes.sql` shipped mode 0660, unreadable by container uid 10001. Dockerfile copies app code with `--chmod=a+rX` so source modes can never do this again. (rc2 = audit fix release below, renumbered.)

Fixes from the full A-to-Z audit of 0.1.0-rc1 (`AUDIT-rc1.md` in the source tree).
Still a release candidate: never run against production Docker or a real Telegram bot.

### Bot / UX
- Callback errors are visible again on real Telegram: a callback query is answered
  exactly once; errors after the answer are delivered by message edit/send.
- HTML truncation is entity/tag-safe; long or `&`-dense logs can no longer break sends.
- Approver flow: plan summary + expiry in the approval request, a real Reject that
  cancels and notifies the requester, no-approver is surfaced instead of "has been
  asked", sibling approval buttons are disabled after approve/reject.
- Backup run and user approve/role/block/unblock now show a plan and require
  confirmation bound to the state shown; affected users are notified.
- Explicit block/unblock (no toggle), dismiss bound to the displayed version key,
  stale/malformed callbacks get "expired" instead of an internal error.
- Access requests notify super admins; pending users sort first; lists paginate
  with counts; buttons are permission-gated; Docker-down is shown in Status;
  edit failures fall back to a new message; audit list is cursor-paginated with
  UTC-labelled times; non-text messages show the menu; command menu registered.
- Rate limiting runs before any database work (unknown/blocked included), replies
  are throttled, and auth bookkeeping is bounded.
- Arabic catalog completed for new strings; menus/errors routed through catalogs
  (service-generated detail text remains English — see docs/ARCHITECTURE.md ADR-9).

### Security / deployment (see docs/SECURITY.md)
- Default compose posture is a read-only Docker socket-proxy; the bot no longer
  mounts the raw socket. `/data` and `/backups` are named volumes (first `up`
  works with no mkdir/chown).
- Update plan hash binds compose content and image digest; label paths are
  constrained to `GNODE_ROOT`; registry URLs are validated (no SSRF/token leak).
- Removing a super admin from `SUPER_ADMIN_IDS` revokes them; user-management
  guards apply to approve/unblock; critical-service protection fails closed.

### Core / data integrity
- Lock heartbeat/fencing for long backups and updates; retention claims rows
  before deleting; required backup destinations are wired and delivery failure
  is reported and retried; PostgreSQL verification decompresses fully; update
  recovery plan is persisted before containers are touched; update announcements
  are re-emitted after a failed delivery; scheduler/notification/DB reliability fixes.
- `scripts/verify_backup.py` fails on garbage/unverifiable artifacts and refuses
  `--restore-to` for types it cannot restore.

### Packaging / docs
- Version coherence: `0.1.0-rc6` (`0.1.0rc6` in pyproject, `app.__version__`),
  LICENSE (MIT), this changelog, pyproject build-system/dependencies/metadata,
  pinned `pip-audit`, coverage configuration.
- README quick-start split into container vs host paths; `--check` mutation
  warning; complete configuration table; self-upgrade/rollback procedure.

## 0.1.0-rc1 (2026-12-09)

First release candidate: unified Telegram operations bot (server status, Docker
control with confirmations and second approver, backups with verification and
retention, update detection/execution with dry-run default, roles, scheduler,
notifications, audit trail, English/Arabic UI, legacy migration importer).
Passed its automated tests; not deployed. Superseded by rc2 after the audit.
