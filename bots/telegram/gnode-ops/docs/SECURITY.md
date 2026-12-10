# Security

Scope: this document describes what the code does and does not protect against. Every statement marked *(test)* is pinned by
an automated test; everything else is design intent or operator responsibility.

## Assets and attackers

| Asset | Why it matters |
|---|---|
| Telegram bot token | Whoever has it *is* the bot |
| Docker socket | Root-equivalent control of the host |
| Database dumps (Nextcloud, Vaultwarden vault, Immich) | Private data; **stored unencrypted** |
| Telegram accounts of the admins | Their identity is the only login |

Attackers considered: a stranger who finds the bot, a blocked or low-privilege user, a compromised or hijacked admin account,
a replayed or forwarded button, a malicious value in a container name / log line / registry response, a crash in the middle of
an operation.

## Controls

**Identity.** Telegram numeric user id only. Unknown users are recorded as `pending` (bounded at 20) and get one neutral
message; blocked and pending users never reach a handler. Group chats are ignored unless `ALLOW_GROUPS` is on *and* the chat
id is listed in `ALLOWED_GROUP_IDS` (enabling groups with no list is a startup error) *(test)*. Note that in an allowed group,
bot replies are visible to every group member, including people with no bot account: keep groups for status, not logs.
Usernames are never trusted. `SUPER_ADMIN_IDS` accepts numbers only, and removing an id from it revokes that account at the
next start (demoted to `read_only` and blocked, audited) *(test)*. Container logs require the `operator` role or above;
`read_only` cannot read them *(test)*.

**Authorisation.** Roles `read_only < operator < admin < super_admin` map to explicit permissions (`app/core/permissions.py`).
`require()` is called inside the services, so a forged callback cannot skip it *(test: read-only user refused for control, backup, user management)*.
Operators can only *request* container actions; those need a `critical.authorize` holder (super admin) who is not the requester *(test)*.
Admins cannot approve or touch critical services *(test)*. Exceptions where the check lives in the handler layer are listed in `ARCHITECTURE.md`.

**Confirmations.** Docker start/stop/restart and update execution create a confirmation: a database row bound to user,
operation, target and plan hash, stored only as a SHA-256 hash of the token *(test)*. It expires (default 120 s), is consumed
atomically (replay fails), cannot be consumed by another user, and is void if the plan changes *(test)*. Critical operations
and operator-requested container actions additionally need a second approver, who can approve once or reject outright
*(test)*; permission is re-checked at execute time against the actor's current role, so a demotion between request and
confirm takes effect *(test)*. Not every state-changing tap is confirmation-gated: backup runs, update dismissals, manual
scans and user-management actions are single-tap for the roles that hold those permissions.

**No generic shell.** There is no `/ssh` and no free-text command: any message that is not a command just shows the menu *(test)*.
The legacy shell feature was removed on purpose; the legacy log shows why (157 shell commands, some with plaintext secrets).
Docker is driven through fixed argv lists: `ps`, `inspect`, `logs`, `version`, `image inspect`, `start`, `stop`, `restart`,
`pull <image>`, `compose config`, `compose pull <svc>`, `compose up -d --no-deps <svc>`, and inventory-defined
`exec <container> <argv>` health checks (argv from the admin-owned inventory file only, never from chat; note `exec` is
refused by the default socket-proxy posture). Container names and image tags are validated; there is no `rm`, `down`,
`prune`, `volume`, `run` or user-supplied `exec`. Label-supplied compose paths are constrained to `GNODE_ROOT` when the
client is wired with it (see `DockerClient(gnode_root=...)`).
Static checks forbid `shell=True`, `os.system`, `eval`/`exec`, `pickle`, disabled TLS verification, and restrict where processes may start *(test)*.
The gnode-ops container itself is protected from being stopped from Telegram *(test)*.

**Secrets.** Read from the environment only; the configuration object hides them from `repr`; logs, audit details, errors shown
in Telegram and container logs pass through redaction, including `chpasswd` lines, `user: password` pairs, spaced
`mysqldump -p password`, JWTs, cookies/session ids, `Authorization: <scheme> <value>` and quoted values with spaces
*(test)*. Redaction is a safety net, not a guarantee: treat log access as secret access. Confirmation tokens are hashed at
rest *(test)*; backup artifacts and the bot database are not encrypted (see limitations). Unexpected errors
show the user a short reference id, never the exception *(test)*. Database passwords are never in the targets file, only the name of the
environment variable. No secret patterns exist in the repository *(test)*.

**Injection.** Dynamic SQL is limited to reviewed placeholder strings *(test + bandit review)*. All HTML sent to Telegram is
escaped *(test: `<script>` in logs)*. Callback data is bounded to 64 bytes *(test)*. Archive extraction uses the `data` filter and
refuses absolute or `..` paths *(test)*.

**Availability.** Per-user rate limit for known users, one operation at a time via expiring DB locks (container actions hold
the update lock, so they cannot race an update), job timeouts, and streaming output caps: Docker subprocess, registry and
GitHub response bodies are capped while streaming, not buffered first *(test)*. Registry auth realms and pagination must
stay on allow-listed https origins, so a malicious registry cannot turn a scan into SSRF or steal the bearer token *(test)*.
Crash recovery marks orphaned work `interrupted` and never re-runs it *(test)*.

## The Docker socket (read this)

Mounting `/var/run/docker.sock` gives the container the ability to start a privileged container with the host filesystem mounted,
i.e. root on the host. **The default compose file therefore does not give the bot the socket.** The bot talks to a
digest-pinned `tecnativa/docker-socket-proxy` over an internal-only network; the proxy alone mounts the socket (read-only),
publishes no host port, and is read-only by default (`POST=0`: list/inspect/logs/version only).

Opt-in levels (`.env`, see the compose header): container control adds `DOCKER_PROXY_POST=1` plus
`DOCKER_PROXY_ALLOW_START/STOP/RESTARTS=1` (start/stop/restart of existing containers; still no create/exec/build).
Update execution (`compose pull/up`) needs container create/delete and image/network endpoints, which is effectively
host-root-equivalent through the proxy, or the raw socket via an explicit override file you create yourself. Treat either
as root on the host: a bug that lets a chat user influence a Docker argument, or code execution in the bot, owns the host.
Keep `UPDATES_ENABLED=false` unless that residual risk is worth it. A separate, privileged "updater" container is a
stronger design and is **not built**. The proxy configuration in this repository was validated statically
(`docker compose config` in CI); it has not been run against a production daemon here.

`DOCKER_HOST` is validated: plaintext `tcp://` is accepted only to loopback, a private address, or a single-label
container name (the proxy); routable plaintext endpoints are refused at startup *(test)*.

**Host networking.** `docker-compose.hostnet.yml` exists because HTTP post-update checks need to reach container IPs. It removes network
isolation for the bot (and with it much of the proxy's isolation value). Prefer `verify: health|exec` in the inventory and keep the default bridge network.

## Known limitations

- Backups are **not encrypted at rest**. Anyone who can read `BACKUP_ROOT` or the Telegram chat that receives artifacts can read your databases. Telegram delivery is off by default for that reason.
- Telegram account takeover of a super admin is not defended against beyond the second-approver rule (needs *two* super admins).
- The legacy Dashboard bot was not reviewed (no source), so its own vulnerabilities are unknown. Retire it after cut-over.
- No external penetration test was done. Scans run: ruff (including the `S` security rules), mypy, bandit, pip-audit (see `OPERATIONS.md`).
- Anything already shared outside the server (the three `.env` files, the audit log with a literal bot token and a `chpasswd` line) must be considered compromised: **rotate the three bot tokens, Docker Hub and GHCR tokens, and the Nextcloud and Immich database passwords now.**
