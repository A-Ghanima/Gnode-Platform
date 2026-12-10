"""The update engine: plan -> confirm -> execute, one operation at a time, dry-run unless explicitly disabled.

Guarantees (each has a test in tests/test_update_engine.py):
  * `execute()` itself checks the permission, consumes a confirmation bound to (user, operation, unit, plan hash) and takes a
    database-backed lock, so a missing UI check cannot bypass any of them
  * a unit marked critical needs UPDATE_CRITICAL and a second approver; `update_all` never includes critical units
  * the plan hash covers the update version, the containers (name + running image id), the full contents of every
    compose/env file, the compose context paths and the expected registry digest resolved at plan time: if any of
    them changes after the user was shown the plan the confirmation is void and nothing runs; the pulled image's
    digest is verified against the expected one before anything is recreated
  * the update lock is heartbeated for the whole operation (including the pre-update backup); if a refresh reports the
    lock was lost, the operation aborts before its next mutation (fencing)
  * the recovery plan and a phase journal are persisted BEFORE any compose edit/pull/recreate, so a crash leaves an
    interrupted operation with a usable recovery plan, which `recover()` surfaces and notifies about
  * stateful services need a verified pre-update backup made through the Backup Engine (catalogued, pinned, retained),
    otherwise the update is blocked; it never edits a file or touches a container before that backup exists
  * the compose files are backed up first and put back automatically if anything fails BEFORE a container is recreated
  * C-3: every container is pulled, compared and verified against ITS OWN resolved image (units spanning several compose
    projects no longer verify against the first container's image)
  * C-4: a floating tag whose compose-resolved image differs from the image the container runs is a blocker, and a pull that
    produces no new image is "aborted: nothing changed", not "failed"
  * C-5: previous image id, digest, tag, compose backup directory and backup artifact are stored in `update_operations`, and a
    recovery plan with exact commands is generated for every failure after containers were touched
  * no automatic rollback and no automatic database restore: live data may be newer than the backup
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

import aiohttp

from app.core.exceptions import Busy, ConfirmationError, DockerError, GnodeError, ValidationError
from app.core.permissions import Actor, Permission, require
from app.core.redaction import ev, redact, safe_exc
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.infrastructure.docker import ComposeCtx, ContainerInfo, DockerClient, parse_ts
from app.services.audit_manager.service import AuditManager
from app.services.backup_manager.engine import BackupEngine, EventSink, NullSink
from app.services.confirmation import ConfirmationService, plan_hash
from app.services.update_manager import compose_edit
from app.services.update_manager.compose_edit import EditError
from app.services.update_manager.models import (
    UPDATE_AVAILABLE,
    InventoryItem,
    ItemStatus,
    MemberPlan,
    TargetPlan,
    Unit,
    UnitProvider,
    UpdatePlan,
    UpdateResult,
    UpdateSettings,
)
from app.services.update_manager.refs import canon, split_ref
from app.services.update_manager.versions import nums, valid_tag

log = logging.getLogger("update")
LOCK_NAME = "update"
OP_EXECUTE = "update.execute"
OP_ALL = "update.all"
ALL_TARGET = "all-non-critical"

Progress = Callable[[str], Awaitable[None]]
HttpStatus = Callable[[str, float], Awaitable[int]]


class Registry(Protocol):
    """What the engine needs from the registry client to bind the expected digest into the plan (checker.Registry)."""

    async def manifest_digest(self, image: str, tag: str) -> str: ...


async def default_http_status(url: str, timeout: float) -> int:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s, s.get(url, allow_redirects=False) as r:
        return r.status


class _LockLost(Exception):
    """Internal: the update lock heartbeat reported the lock is no longer ours. Abort before the next mutation."""


class _Stop(Exception):
    """Internal: a member failed. Carries the outcome."""

    def __init__(self, status: str, error_class: str, message: str, recovery: str | None = None) -> None:
        super().__init__(message)
        self.status, self.error_class, self.message, self.recovery = status, error_class, message, recovery


class UpdateEngine:
    def __init__(self, *, db: Database, locks: LockManager, audit: AuditManager, docker: DockerClient, units: UnitProvider,
                 confirmations: ConfirmationService, settings: UpdateSettings, backups: BackupEngine | None = None,
                 events: EventSink | None = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, disk_free: Callable[[Path], int] | None = None,
                 http_status: HttpStatus = default_http_status, registry: Registry | None = None,
                 gnode_root: Path | str | None = None, self_container_name: str | None = None,
                 heartbeat_interval_seconds: float | None = None) -> None:
        self.db, self.locks, self.audit, self.docker, self.units = db, locks, audit, docker, units
        self.confirmations, self.settings, self.backups = confirmations, settings, backups
        self.events: EventSink = events or NullSink()
        self.clock, self.sleep = clock, sleep
        self.disk_free = disk_free or self._disk_free
        self.http_status = http_status
        self.registry = registry
        root = gnode_root if gnode_root is not None else settings.gnode_root
        self.gnode_root = Path(root) if root else None
        self.self_container_name = (self_container_name or settings.self_container_name
                                    or os.environ.get("SELF_CONTAINER_NAME") or "gnode-ops")
        self.heartbeat_interval = heartbeat_interval_seconds
        self._cancel_all = False
        self._held_owner: str | None = None
        self._held_ttl: float = 0.0
        self._lock_lost = False
        self._active_ops: set[int] = set()

    @staticmethod
    def _disk_free(path: Path) -> int:
        p = path
        while not p.exists() and p != p.parent:
            p = p.parent
        return shutil.disk_usage(p).free

    # ================================================================== lifecycle
    async def recover(self) -> int:
        """Start-up: update operations left 'running' by a crash become 'interrupted'. Each one is surfaced with its
        stored recovery plan (log + notification), because the compose files may already point at the new tag."""
        rows = await self.db.fetchall(
            "SELECT o.id, o.target, o.summary, u.recovery_plan, u.compose_backup FROM operations o "
            "LEFT JOIN update_operations u ON u.operation_id=o.id WHERE o.kind='update' AND o.status='running'")
        n = await self.db.execute_rowcount(
            "UPDATE operations SET status='interrupted', finished_at=?, error_class='interrupted', "
            "summary='the bot stopped during this update; check the containers and the recovery plan' WHERE kind='update' AND status='running'",
            (self.clock(),))
        for r in rows:
            recovery = r.get("recovery_plan") or "No recovery plan was stored for this operation; inspect the containers and compose files manually."
            ev(log, "update.interrupted", logging.WARNING, op=r["id"], target=r["target"],
               has_recovery_plan=bool(r.get("recovery_plan")), compose_backup=r.get("compose_backup"))
            with contextlib.suppress(Exception):      # a notification failure must not block start-up recovery
                await self.events.emit("update", str(r["target"]), "error",
                                       f"Update of {r['target']} was interrupted",
                                       f"The bot stopped during this update (operation #{r['id']}).\n{recovery}"[:3000])
        await self.locks.clear_expired()
        return n

    @property
    def busy(self) -> bool:
        """True while this engine holds the update lock. Use `is_busy()` to also see another process's lock."""
        return self._held_owner is not None

    async def is_busy(self) -> bool:
        return self.busy or await self.locks.is_locked(LOCK_NAME)

    @asynccontextmanager
    async def _held_lock(self, ttl: float) -> AsyncIterator[str]:
        """Acquire the update lock and heartbeat it (same TTL) until released. A failed refresh fences the operation:
        `_lock_lost` is set and the next check point aborts before mutating anything else."""
        owner = await self.locks.acquire(LOCK_NAME, ttl=ttl)
        self._held_owner, self._held_ttl, self._lock_lost = owner, ttl, False
        interval = self.heartbeat_interval or min(60.0, max(1.0, ttl / 3))
        beat = asyncio.create_task(self._heartbeat(owner, ttl, interval))
        try:
            yield owner
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            self._held_owner = None
            await self.locks.release(LOCK_NAME, owner)

    async def _heartbeat(self, owner: str, ttl: float, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                ok = await self.locks.refresh(LOCK_NAME, owner, ttl)
            except Exception as e:                    # a DB hiccup is not proof of loss; the next beat/check decides
                ev(log, "update.lock_heartbeat_failed", logging.WARNING, error=safe_exc(e))
                continue
            if not ok:
                self._lock_lost = True
                ev(log, "update.lock_lost", logging.ERROR)
                return
            for op_id in list(self._active_ops):
                with contextlib.suppress(Exception):
                    await self.db.execute("UPDATE operations SET heartbeat_at=? WHERE id=? AND status='running'",
                                          (self.clock(), op_id))

    async def _check_lock(self, owner: str, ttl: float) -> None:
        if self._lock_lost or not await self.locks.refresh(LOCK_NAME, owner, ttl):
            self._lock_lost = True
            raise _LockLost("the update lock was lost (another operation may be running); aborting before further changes")

    # ================================================================== planning (read-only)
    async def plan(self, actor: Actor, unit_id: str) -> UpdatePlan:
        require(actor, Permission.UPDATE_VIEW)
        return await self._plan(unit_id, actor)

    async def _plan(self, unit_id: str, actor: Actor | None = None) -> UpdatePlan:
        plan = UpdatePlan(unit_id=unit_id, dry_run=self.settings.dry_run)
        unit = self.units.unit(unit_id)
        if not unit:
            plan.blockers.append("Unknown service.")
            return self._seal(plan)
        plan.name, plan.vk, plan.critical = unit.name, unit.vk, unit.critical
        members = [(it, st) for it, st in unit.items if st and st.status == UPDATE_AVAILABLE]
        if not members:
            plan.blockers.append("No update is available for this service.")
            return self._seal(plan)
        try:
            ctrs = await self.docker.containers()
        except DockerError as e:
            plan.blockers.append(f"Docker unreachable: {safe_exc(e)}")
            return self._seal(plan)
        free = self.disk_free(self.settings.backup_dir)
        if free < self.settings.min_free_bytes:
            plan.blockers.append(f"Not enough free disk space for backups: {free // 2**20} MiB free, {self.settings.min_free_bytes // 2**20} MiB required.")
        cache: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
        for it, st in members:
            try:
                await self._plan_member(it, st, ctrs, plan, cache, actor)
            except (DockerError, EditError, ValidationError) as e:
                plan.blockers.append(f"{it.name}: {e}")
        return self._seal(plan)

    def _seal(self, plan: UpdatePlan) -> UpdatePlan:
        """Bind the confirmation to everything that will run: full compose/env file contents (by hash), the compose
        context paths, the containers, the planned edits and the expected registry digest. Editing any line of the
        compose file (privileged/volumes/command), any .env variable, or repointing the labels after the plan was
        shown voids the confirmation."""
        plan.plan_hash = plan_hash({
            "unit": plan.unit_id, "vk": plan.vk, "dry": plan.dry_run, "blockers": plan.blockers,
            "members": [{"item": m.item.id, "mode": m.mode, "cur": m.cur, "target": m.target,
                         "expected_digest": m.expected_digest,
                         "targets": [{"c": t.container.name, "cid": t.container.id, "img": t.container.image_id,
                                      "ref": t.container.image_ref, "resolved": t.resolved,
                                      "expected_digest": t.expected_digest,
                                      "ctx": [t.ctx.project, t.ctx.service, t.ctx.workdir,
                                              list(t.ctx.files), list(t.ctx.env_files)],
                                      "env_files": t.env_files, "file_hashes": list(t.file_hashes),
                                      "edits": [(c["path"], c["line"], c["old"], c["new"]) for c in t.changes]}
                                     for t in m.targets]}
                        for m in plan.members]})
        return plan

    # ------------------------------------------------------------------ plan helpers
    def _under_root(self, path: str) -> bool:
        if self.gnode_root is None:
            return True
        root = os.path.realpath(self.gnode_root)
        return os.path.commonpath([root, os.path.realpath(path)]) == root

    @staticmethod
    def _file_hashes(paths: list[str]) -> tuple[tuple[str, str], ...]:
        out: list[tuple[str, str]] = []
        for path in paths:
            try:
                with open(path, "rb") as fh:
                    out.append((path, hashlib.sha256(fh.read()).hexdigest()))
            except OSError:
                out.append((path, "unreadable"))
        return tuple(out)

    async def _expected_digest(self, it: InventoryItem, st: ItemStatus, ref: str, plan: UpdatePlan) -> str | None:
        """Digest the pull must produce, resolved at plan time. With a registry wired in, resolution failure is a
        blocker (fail closed); without one we fall back to the digest the checker resolved at scan time."""
        host, repo, tag, _ = split_ref(ref)
        tag = tag or "latest"
        if self.registry is not None:
            try:
                digest = await self.registry.manifest_digest(f"{host}/{repo}", tag)
            except Exception as e:
                plan.blockers.append(f"{it.name}: cannot resolve the expected digest of {host}/{repo}:{tag} "
                                     f"({safe_exc(e)}); refusing to plan an unbound update.")
                return None
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest or ""):
                plan.blockers.append(f"{it.name}: registry returned a malformed digest for {host}/{repo}:{tag}.")
                return None
            return digest
        if st.expected_digest:
            return st.expected_digest
        plan.warnings.append(f"{it.name}: no expected digest is bound into this plan "
                             "(wire the registry client into UpdateEngine, or rescan).")
        return None

    def _select(self, it: InventoryItem, mine: list[ContainerInfo], plan: UpdatePlan) -> list[ContainerInfo]:
        """Defence in depth over whatever the unit provider matched: explicit selectors are re-checked here, the
        bot's own container is refused, divergent installed tags block, and image-only matching across several
        projects/services is called out as ambiguous."""
        if it.containers:
            names = {n for n in it.containers if "/" not in n}
            pairs = {(n.split("/", 1)[0], n.split("/", 1)[1]) for n in it.containers if "/" in n}
            mine = [c for c in mine if c.name in names or (c.project, c.service) in pairs]
        elif it.project and it.service:
            mine = [c for c in mine if c.project == it.project and c.service == it.service]
        if any(c.name == self.self_container_name for c in mine):
            plan.blockers.append(f"{it.name}: this is the bot's own container ('{self.self_container_name}'); "
                                 "self-update through the bot is refused (update it from the host).")
        tags = {split_ref(c.image_ref)[2] or "latest" for c in mine}
        if len(tags) > 1:
            plan.blockers.append(f"{it.name}: matched containers run divergent tags ({', '.join(sorted(tags))}); "
                                 "bring them to the same tag first.")
        if not it.containers and not (it.project and it.service):
            groups = sorted({(c.project, c.service) for c in mine}, key=lambda g: (g[0] or "", g[1] or ""))
            if len(groups) > 1:
                plan.warnings.append(f"{it.name}: image-only matching spans several Compose projects/services ("
                                     + ", ".join(f"{p}/{sv}" for p, sv in groups)
                                     + "); all of them will be updated. Set `containers` or `project`+`service` "
                                       "in the inventory if that is not intended.")
        return mine

    async def _plan_member(self, it: InventoryItem, st: ItemStatus, ctrs: list[ContainerInfo], plan: UpdatePlan,
                           cache: dict[tuple[str, tuple[str, ...]], dict[str, Any]],
                           actor: Actor | None = None) -> None:
        name = it.name
        if it.update_policy == "never" or it.kind == "custom":
            plan.blockers.append(f"{name}: update policy is 'never'.")
            return
        for tag in (st.installed_tag, st.target_tag):
            if tag is not None and not valid_tag(tag):
                plan.blockers.append(f"{name}: refusing invalid image tag {tag!r}.")
                return
        mode = "pull_only" if it.kind == "base_image" else ("pinned" if st.pinned else "floating")
        m = MemberPlan(it, st, mode, st.installed_tag, st.target_tag)
        if mode == "pull_only":
            m.expected_digest = await self._expected_digest(it, st, it.image, plan)
            plan.checks.append(f"{name}: image pull only (images built FROM it must be rebuilt separately)")
            plan.members.append(m)
            return
        mine = self._select(it, self.units.match(it, ctrs), plan)
        if not mine:
            plan.blockers.append(f"{name}: container not found.")
            return
        checked_services: set[tuple[str, str]] = set()
        digest_cache: dict[str, str | None] = {}
        for c in mine:
            ctx = self.docker.ctx_from(c)
            for path in (ctx.workdir, *ctx.files, *ctx.env_files):
                if not self._under_root(path):
                    plan.blockers.append(f"{name}: compose path '{path}' is outside GNODE_ROOT; refusing label-supplied paths outside it.")
            ck = (ctx.project, tuple(ctx.files))
            if ck not in cache:
                cache[ck] = await self.docker.compose_config(ctx)
            svc = (cache[ck].get("services") or {}).get(ctx.service)
            if not svc:
                raise DockerError(f"service '{ctx.service}' not found in Compose config")
            if "build" in svc:
                raise DockerError(f"service '{ctx.service}' has a build: section (not a pulled image)")
            if (ctx.project, ctx.service) not in checked_services:
                checked_services.add((ctx.project, ctx.service))
                self._check_dependencies(name, ctx, svc, ctrs, plan)
                plan.checks.append(f"{name}: Compose project '{ctx.project}', service '{ctx.service}'")
            if it.stateful and not any(x["type"] in ("volume", "bind") for x in c.mounts):
                plan.blockers.append(f"{name}: stateful service without persistent volumes.")
            resolved = str(svc.get("image", ""))
            if mode == "floating":
                self._check_floating(name, c, resolved, plan)
            envf = ctx.env_files[0] if ctx.env_files else os.path.join(ctx.workdir, ".env")
            if not self._under_root(envf):
                plan.blockers.append(f"{name}: env file '{envf}' is outside GNODE_ROOT.")
            changes: list[dict[str, Any]] = []
            if mode == "pinned":
                assert m.cur is not None and m.target is not None
                step = it.max_major_step
                if step:
                    cur_nums, tgt_nums = nums(m.cur), nums(m.target)
                    if not cur_nums or not tgt_nums:
                        plan.blockers.append(f"{name}: cannot verify max_major_step for numberless tag(s) {m.cur} -> {m.target}.")
                    elif tgt_nums[0] - cur_nums[0] > step:
                        raise DockerError(f"major jump {m.cur} -> {m.target} exceeds the allowed step ({step})")
                changes = compose_edit.plan_edit(list(ctx.files), envf, ctx.service, m.cur, m.target)
            env_files = [envf] if os.path.isfile(envf) else []
            hash_paths = list(dict.fromkeys([*ctx.files, *ctx.env_files, *env_files]))
            hashes = self._file_hashes(hash_paths)
            if any(h == "unreadable" for _, h in hashes):
                plan.blockers.append(f"{name}: a compose/env file is not readable, so the plan cannot bind its contents.")
            digest_ref = f"{canon(c.image_ref)}:{m.target}" if mode == "pinned" and m.target else resolved
            if digest_ref and digest_ref not in digest_cache:
                digest_cache[digest_ref] = await self._expected_digest(it, st, digest_ref, plan)
            expected = digest_cache.get(digest_ref) if digest_ref else None
            m.expected_digest = m.expected_digest or expected
            m.targets.append(TargetPlan(c, ctx, changes, env_files, resolved, expected, hashes))
        self._check_backup_requirement(it, plan, actor)
        if it.notes:
            plan.warnings.append(f"{name}: {it.notes}")
        plan.checks.append(f"{name}: Compose/.env tag will be changed {m.cur} -> {m.target} (backed up first)" if mode == "pinned"
                           else f"{name}: floating tag '{m.cur}' (image digest comparison, no file edit)")
        plan.members.append(m)

    @staticmethod
    def _check_dependencies(name: str, ctx: ComposeCtx, svc: dict[str, Any], ctrs: list[ContainerInfo], plan: UpdatePlan) -> None:
        deps = svc.get("depends_on") or {}
        if isinstance(deps, list):
            deps = {d: {} for d in deps}
        for dn, spec in deps.items():
            spec = spec or {}
            if spec.get("required", True) is False:
                continue                                   # required: false -> a non-running dependency is not a blocker
            replicas = [x for x in ctrs if x.project == ctx.project and x.service == dn]
            if not replicas:
                plan.blockers.append(f"{name}: dependency '{dn}' has no container.")
                continue
            condition = spec.get("condition")
            if condition == "service_completed_successfully":
                # NOTE: ContainerInfo does not expose the exit code yet (docker client), so an exited (not dead /
                # restarting) dependency is taken as completed; exposing exit_code there would tighten this.
                if not any(x.state == "exited" and not x.restarting for x in replicas):
                    plan.blockers.append(f"{name}: dependency '{dn}' has not completed successfully.")
            elif condition == "service_healthy":
                if not any(x.running and x.health == "healthy" for x in replicas):
                    plan.blockers.append(f"{name}: dependency '{dn}' is not healthy.")
            elif not any(x.running for x in replicas):
                plan.blockers.append(f"{name}: dependency '{dn}' is not running.")

    @staticmethod
    def _check_floating(name: str, c: ContainerInfo, resolved: str, plan: UpdatePlan) -> None:
        """C-4: the pull would fetch `resolved`; the container must currently run that same reference or the update would
        pull one thing and verify another (real case: container on 'latest', compose resolves to 'grafana/loki:3.7.10')."""
        rh, rr, rt, _ = split_ref(resolved) if resolved else ("", "", None, None)
        ch, cr, ct, _ = split_ref(c.image_ref) if c.image_ref else ("", "", None, None)
        if not resolved:
            plan.blockers.append(f"{name}: Compose does not define an image for this service.")
        elif (rh, rr) != (ch, cr) or (rt or "latest") != (ct or "latest"):
            plan.blockers.append(f"{name}: Compose resolves to '{resolved}' but container '{c.name}' runs '{c.image_ref}'. "
                                 f"Fix the Compose file or recreate the container first.")

    def _check_backup_requirement(self, it: InventoryItem, plan: UpdatePlan, actor: Actor | None = None) -> None:
        if not it.stateful:
            return
        if it.backup_exempt:
            plan.warnings.append(f"{it.name}: stateful service explicitly exempt from the pre-update backup (backup_exempt).")
        elif not it.backup_target:
            plan.blockers.append(f"{it.name}: stateful service has no `backup_target` in the inventory (set one, or `backup_exempt: true` to accept the risk).")
        elif self.backups is None or it.backup_target not in self.backups.targets:
            plan.blockers.append(f"{it.name}: backup target '{it.backup_target}' is not defined in config/backup_targets.json.")
        else:
            plan.checks.append(f"{it.name}: verified pre-update backup of target '{it.backup_target}' will be made first")
            if actor is not None:
                missing = [p.value for p in (Permission.BACKUP_RUN, Permission.BACKUP_VERIFY) if not actor.has(p)]
                if missing:
                    plan.blockers.append(f"{it.name}: the pre-update backup needs permission(s) {', '.join(missing)}, "
                                         f"which role {actor.role.value} does not have.")

    # ================================================================== confirmation
    async def request(self, actor: Actor, unit_id: str) -> tuple[UpdatePlan, str | None]:
        """Build the plan and, if it can run, a confirmation token bound to this user, unit and plan."""
        self._require_execute(actor, self.units.unit(unit_id))
        plan = await self._plan(unit_id, actor)
        if plan.blockers:
            return plan, None
        token = await self.confirmations.create(actor, OP_EXECUTE, unit_id, plan.plan_hash, requires_second=plan.critical)
        return plan, token

    @staticmethod
    def _require_execute(actor: Actor, unit: Unit | None) -> None:
        require(actor, Permission.UPDATE_EXECUTE)
        if unit is not None and unit.critical:
            require(actor, Permission.UPDATE_CRITICAL)

    # ================================================================== execution
    async def execute(self, actor: Actor, unit_id: str, token: str, progress: Progress | None = None) -> UpdateResult:
        unit = self.units.unit(unit_id)
        self._require_execute(actor, unit)
        ttl = self._lock_ttl()
        async with self._held_lock(ttl):              # Busy if another update is running; heartbeated throughout
            plan = await self._plan(unit_id, actor)
            if not plan.blockers:
                try:
                    await self._check_lock(self._held_owner or "", ttl)
                except _LockLost as e:
                    raise Busy(str(e)) from e
                try:
                    await self.confirmations.consume(token, actor, OP_EXECUTE, unit_id, plan.plan_hash)
                except ConfirmationError as e:
                    await self.audit.record(actor, "update.denied", unit_id, result="denied", failure_reason=str(e))
                    raise
            return await self._run_unit(actor, plan, unit, self._held_owner or "", progress, ttl)

    async def update_all_plans(self, actor: Actor) -> tuple[list[UpdatePlan], list[str]]:
        """Non-critical units with an available update, plus the names of critical ones that are deliberately left out."""
        require(actor, Permission.UPDATE_VIEW)
        plans: list[UpdatePlan] = []
        skipped: list[str] = []
        for u in self.units.candidates():
            if u.critical:
                skipped.append(u.name)
            else:
                plans.append(await self._plan(u.id, actor))
        return plans, skipped

    async def request_all(self, actor: Actor) -> tuple[list[UpdatePlan], list[str], str | None]:
        require(actor, Permission.UPDATE_EXECUTE)
        plans, skipped = await self.update_all_plans(actor)
        runnable = [p for p in plans if not p.blockers]
        if not runnable:
            return plans, skipped, None
        token = await self.confirmations.create(actor, OP_ALL, ALL_TARGET, plan_hash([p.plan_hash for p in runnable]))
        return plans, skipped, token

    def cancel_all(self) -> None:
        self._cancel_all = True

    async def update_all(self, actor: Actor, token: str, progress: Progress | None = None) -> list[UpdateResult]:
        """Sequential, stops at the first failure, never touches critical units."""
        require(actor, Permission.UPDATE_EXECUTE)
        ttl = self._lock_ttl() * 4
        self._cancel_all = False
        results: list[UpdateResult] = []
        async with self._held_lock(ttl):              # heartbeat refreshes with this same TTL (never shrinks it)
            plans, _ = await self.update_all_plans(actor)
            runnable = [p for p in plans if not p.blockers]
            try:
                await self._check_lock(self._held_owner or "", ttl)
            except _LockLost as e:
                raise Busy(str(e)) from e
            try:
                await self.confirmations.consume(token, actor, OP_ALL, ALL_TARGET, plan_hash([p.plan_hash for p in runnable]))
            except ConfirmationError as e:
                await self.audit.record(actor, "update.denied", ALL_TARGET, result="denied", failure_reason=str(e))
                raise
            for p in runnable:
                if self._cancel_all or self._lock_lost:
                    break
                res = await self._run_unit(actor, p, self.units.unit(p.unit_id), self._held_owner or "", progress, ttl)
                results.append(res)
                if res.status not in ("success", "dry_run"):
                    break                                  # do not pile further changes onto a broken situation
            return results

    def _lock_ttl(self) -> float:
        s = self.settings
        return float(s.pull_timeout_seconds + s.up_timeout_seconds + s.health_timeout_seconds + 600)

    # ------------------------------------------------------------------ one unit
    async def _run_unit(self, actor: Actor, plan: UpdatePlan, unit: Unit | None, owner: str, progress: Progress | None,
                        ttl: float | None = None) -> UpdateResult:
        ttl = ttl if ttl is not None else self._lock_ttl()
        dry = self.settings.dry_run
        pairs = [(it.name, st) for it, st in (unit.items if unit else ()) if st and st.status == UPDATE_AVAILABLE]
        from_v = "; ".join(f"{n}: {st.installed_tag or '?'}" for n, st in pairs)
        to_v = "; ".join(f"{n}: {st.target_tag or '?'}" for n, st in pairs)
        started = self.clock()
        op_id = await self.db.execute(
            "INSERT INTO operations(kind,target,status,requested_by,role,dry_run,previous_state,requested_state,started_at,heartbeat_at) "
            "VALUES ('update',?,'running',?,?,?,?,?,?,?)",
            (plan.unit_id, actor.user_id, actor.role.value, int(dry), from_v[:500], to_v[:500], started, started))
        await self.db.execute("INSERT INTO update_operations(operation_id, group_id, from_version, to_version) VALUES (?,?,?,?)",
                              (op_id, plan.unit_id, from_v[:500], to_v[:500]))
        lines: list[str] = []
        self._active_ops.add(op_id)

        async def say(line: str) -> None:
            line = redact(line)
            lines.append(line)
            await self.db.execute("UPDATE operations SET log = log || ?, heartbeat_at=? WHERE id=?", (line + "\n", self.clock(), op_id))
            await self._check_lock(owner, ttl)        # fencing: abort if the lock is no longer ours
            ev(log, "update.step", op=op_id, msg=line)
            if progress:
                with contextlib.suppress(Exception):          # a UI failure must never abort an update
                    await progress("\n".join(lines[-14:]))

        status, error_class, summary, recovery = "failed", "internal", "", None
        try:
            if plan.blockers:
                status, error_class, summary = "blocked", "preflight", "Not started: " + " ".join(plan.blockers)
            else:
                status, summary = await self._run_members(actor, plan, op_id, say)
                error_class = ""
        except _Stop as s:
            status, error_class, summary, recovery = s.status, s.error_class, f"{s.message}", s.recovery
        except _LockLost as e:
            status, error_class, summary = "failed", "lock_lost", str(e)
        except asyncio.CancelledError:
            await self._finish(op_id, "interrupted", "interrupted", "cancelled during shutdown; check the containers", None)
            self._active_ops.discard(op_id)
            raise
        except Exception as e:
            ev(log, "update.crash", logging.ERROR, op=op_id, error=safe_exc(e))
            status, error_class, summary = "failed", "internal", f"Unexpected error: {safe_exc(e)}"
        recovery = await self._finish(op_id, status, error_class, summary, recovery)
        self._active_ops.discard(op_id)
        await self.audit.record(
            actor, OP_EXECUTE, plan.unit_id, previous=from_v, requested=to_v, operation_id=op_id,
            result="ok" if status in ("success", "dry_run") else ("blocked" if status in ("blocked", "aborted") else "failed"),
            duration_ms=int((self.clock() - started) * 1000), failure_reason=None if status in ("success", "dry_run") else summary[:500],
            details={"status": status, "dry_run": dry, "critical": plan.critical})
        await self._notify(plan, status, summary)
        return UpdateResult(op_id, plan.unit_id, plan.name or plan.unit_id, status, summary, recovery, dry, from_v, to_v, tuple(lines))

    async def _finish(self, op_id: int, status: str, error_class: str, summary: str, recovery: str | None) -> str | None:
        """Record the outcome. A recovery plan persisted before the containers were touched is never discarded: if
        this failure carries none of its own, the stored plan is surfaced in the result."""
        def fn(c: sqlite3.Connection) -> str | None:
            c.execute("UPDATE operations SET status=?, finished_at=?, summary=?, error_class=? WHERE id=?",
                      (status, self.clock(), redact(summary)[:1000], error_class or None, op_id))
            if recovery:
                row = c.execute("SELECT recovery_plan FROM update_operations WHERE operation_id=?", (op_id,)).fetchone()
                stored: str | None = row["recovery_plan"] if row else None
                if stored and recovery in stored:
                    return stored                    # keep the phase-stamped, possibly multi-member stored plan
                merged = f"{stored}\n\n{recovery}" if stored else recovery
                c.execute("UPDATE update_operations SET recovery_plan=? WHERE operation_id=?", (redact(merged), op_id))
                return merged
            if status in ("failed", "partial", "interrupted"):
                row = c.execute("SELECT recovery_plan FROM update_operations WHERE operation_id=?", (op_id,)).fetchone()
                return str(row["recovery_plan"]) if row and row["recovery_plan"] else None
            return None
        return await self.db.tx(fn)

    async def _notify(self, plan: UpdatePlan, status: str, summary: str) -> None:
        key = plan.unit_id
        if status == "partial":
            await self.events.emit("update", key, "critical" if plan.critical else "error",
                                   f"Update of {plan.name or key} partially completed", summary[:600])
        elif status == "failed":
            await self.events.emit("update", key, "critical" if plan.critical else "error", f"Update of {plan.name or key} failed", summary[:600])
        elif status == "success":
            await self.events.resolve("update", key, f"{plan.name or key} updated", summary[:300])

    # ------------------------------------------------------------------ members
    async def _run_members(self, actor: Actor, plan: UpdatePlan, op_id: int, say: Callable[[str], Awaitable[None]]) -> tuple[str, str]:
        done: list[str] = []
        for m in plan.members:
            try:
                outcome = await self._run_member(actor, m, op_id, say, multi=len(plan.members) > 1)
            except _Stop as s:
                extra = f" Completed before the failure: {', '.join(done)}." if done else ""
                # A multi-member unit that got part-way is 'partial', never "nothing was changed".
                status = "partial" if done and s.status in ("failed", "aborted", "blocked") else s.status
                raise _Stop(status, s.error_class, f"{m.item.name}: {s.message}.{extra}", s.recovery) from None
            if outcome == "unchanged":
                if done:
                    raise _Stop("partial", "no_change",
                                f"{m.item.name}: the pull produced no new image for this member, but earlier members "
                                f"were updated and verified: {', '.join(done)}")
                raise _Stop("aborted", "no_change", f"{m.item.name}: the pull produced no new image, so nothing was changed")
            done.append(m.item.name)
        if self.settings.dry_run:
            return "dry_run", "Dry run finished: nothing was changed."
        warning = ""
        try:
            await self.units.rescan({plan.unit_id}, "post-update")
        except Exception as e:                        # a rescan failure must not turn a verified update into a failure
            warning = f" Warning: the post-update rescan failed ({safe_exc(e)}); the update itself was verified."
            ev(log, "update.rescan_failed", logging.WARNING, op=op_id, error=safe_exc(e))
        again = False
        if not warning:
            u = self.units.unit(plan.unit_id)
            again = u is not None and any(st and st.status == UPDATE_AVAILABLE for _, st in u.items)
        return "success", (f"Updated and verified: {', '.join(done)}."
                           + (" A rescan still reports an update (a newer version may have appeared)." if again else "")
                           + warning)

    async def _journal(self, op_id: int, phase: str, say: Callable[[str], Awaitable[None]],
                       recovery: str | None = None) -> None:
        """Persist a phase marker (operations.log, via `say`) BEFORE the phase's mutation, and stamp the stored
        recovery plan with the last phase reached, so a crash leaves a precise record of how far things got."""
        await say(f"[phase] {phase}")
        if recovery is not None:
            row = await self.db.fetchone("SELECT recovery_plan FROM update_operations WHERE operation_id=?", (op_id,))
            base = (row or {}).get("recovery_plan") or recovery
            stamped = re.sub(r"\nPhase journal:.*$", "", base, flags=re.S)
            stamped += f"\nPhase journal: last phase '{phase}' at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.clock()))}."
            await self.db.execute("UPDATE update_operations SET recovery_plan=? WHERE operation_id=?",
                                  (redact(stamped), op_id))

    @staticmethod
    def _pulled_digest(info: dict[str, Any] | None, ref: str) -> str | None:
        want = canon(ref)
        for rd in (info or {}).get("repo_digests") or []:
            name, _, digest = str(rd).partition("@")
            if digest and canon(name) == want:
                return digest
        return None

    def _check_pulled_digest(self, ref: str, info: dict[str, Any] | None, expected: str | None) -> str | None:
        """None if the pulled image matches the digest bound into the plan; an error message otherwise."""
        if not expected:
            return None
        got = self._pulled_digest(info, ref)
        if got is None:
            return f"pulled image {ref} has no registry digest to verify against the plan ({expected})"
        if got != expected:
            return f"pulled image {ref} digest {got} does not match the digest bound into the confirmed plan ({expected})"
        return None

    async def _run_member(self, actor: Actor, m: MemberPlan, op_id: int, say: Callable[[str], Awaitable[None]],
                          multi: bool = False) -> str:
        try:
            return await self._run_member_inner(actor, m, op_id, say, multi)
        except _LockLost as e:
            # The recovery plan persisted before any mutation is surfaced by `_finish`.
            raise _Stop("failed", "lock_lost", str(e)) from e

    async def _run_member_inner(self, actor: Actor, m: MemberPlan, op_id: int, say: Callable[[str], Awaitable[None]],
                                multi: bool = False) -> str:
        it, name, dry, s = m.item, m.item.name, self.settings.dry_run, self.settings
        if m.mode == "pull_only":
            await say(f"{name}: docker pull {it.image}")
            if dry:
                await say("[dry-run] nothing pulled")
                return "dry_run"
            old = await self.docker.image_info(it.image)
            prev = {it.id: {"image_id": (old or {}).get("id", ""), "image_ref": it.image,
                            "tag": split_ref(it.image)[2] or "latest",
                            "digest": self._pulled_digest(old, it.image) or ""}}
            recovery = (f"Recovery plan for {name}\nPrevious image {prev[it.id]['image_id'] or '(none)'} for {it.image}.\n"
                        f"To go back: docker pull {shlex.quote(it.image)}@<previous digest> and re-tag it, or rebuild "
                        "dependent images from the previous base.")
            await self._store_previous(op_id, prev, None, None, recovery=recovery, member_id=it.id, multi=multi)
            await self._journal(op_id, f"{it.id}:pulling", say, recovery)
            try:
                await self.docker.pull_image(it.image, s.pull_timeout_seconds)
            except DockerError as e:
                raise _Stop("failed", "pull", f"pull failed: {safe_exc(e)}", recovery) from e
            new = await self.docker.image_info(it.image)
            err = self._check_pulled_digest(it.image, new, m.expected_digest)
            if err:
                raise _Stop("failed", "digest", err, recovery)
            if not new or (old and new["id"] == old["id"]):
                return "unchanged"
            await say(f"✔ new image {new['id'][7:19]} (rebuild dependent images manually)")
            return "success"

        # Unique per operation/member: two updates in the same second must never share a compose-backup directory.
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(self.clock()))
        bdir = s.backup_dir / f"{stamp}-{it.id}-{uuid.uuid4().hex[:8]}"
        files: list[str] = []
        for t in m.targets:
            for f in (*t.ctx.files, *t.env_files):
                if f not in files and os.path.isfile(f):
                    files.append(f)
        if dry:
            what = f"verified backup of '{it.backup_target}'" if it.stateful and it.backup_target else "no data backup"
            await say(f"[dry-run] would save {len(files)} compose/env file(s) to {bdir} and run: {what}")
            for ch in {(c["path"], c["line"]): c for t in m.targets for c in t.changes}.values():
                await say(f"[dry-run] would edit {os.path.basename(ch['path'])}:{ch['line'] + 1}  {ch['old'].strip()}  ->  {ch['new'].strip()}")
            for t in m.targets:
                await say(f"[dry-run] would run: docker compose -p {t.ctx.project} pull {t.ctx.service}")
                await say(f"[dry-run] would run: docker compose -p {t.ctx.project} up -d --no-deps {t.ctx.service}")
            return "dry_run"

        # 1. everything that must exist BEFORE anything is changed. The lock heartbeat runs through the backup.
        await self._journal(op_id, f"{it.id}:pre_backup", say)
        artifact_id, was_pinned = await self._pre_backup(actor, it, say)
        await say(f"{name}: saving compose/env files")
        try:
            fb = compose_edit.backup_files(files, bdir / "compose")
        except OSError as e:
            raise _Stop("failed", "backup", f"cannot back up the compose files, nothing was changed: {safe_exc(e)}") from e
        self._prune_compose_backups(keep_dir=bdir)
        prev = await self._previous_state(m)
        recovery = self._recovery_plan(m, prev, str(bdir), fb, artifact_id)
        # Recovery plan + per-member previous state are persisted BEFORE the compose edit/pull/recreate.
        await self._store_previous(op_id, prev, str(bdir), artifact_id, recovery=recovery, member_id=it.id,
                                   was_pinned=was_pinned, multi=multi)
        await self._journal(op_id, f"{it.id}:recovery_plan_persisted", say, recovery)

        # 2. edit (pinned only); until a container is recreated every failure restores the files
        edited = False
        if m.mode == "pinned":
            uniq = list({(c["path"], c["line"]): c for t in m.targets for c in t.changes}.values())
            for c in uniq:
                await say(f"edit {os.path.basename(c['path'])}:{c['line'] + 1}  {c['old'].strip()}  ->  {c['new'].strip()}")
            await self._journal(op_id, f"{it.id}:editing_compose", say, recovery)
            try:
                edited = bool(compose_edit.apply_changes(uniq))
            except EditError as e:
                raise _Stop("failed", "compose_edit", f"cannot edit compose files: {e}", recovery) from e

        async def undo() -> str | None:
            """Restore the compose/env files. Returns an error message if the restore itself failed (the stored
            recovery plan is kept and surfaced either way)."""
            if not edited:
                return None
            try:
                compose_edit.restore(fb)
            except (EditError, OSError) as e:
                return f"restoring the compose/.env files also failed ({e}); restore them manually from {bdir}"
            await say("compose/.env restored from backup (no container was touched)")
            return None

        def stop(status: str, error_class: str, message: str, undo_error: str | None) -> _Stop:
            if undo_error:
                return _Stop(status, error_class, f"{message}; {undo_error}", recovery)
            return _Stop(status, error_class, message)

        # 3. resolve what compose will really pull, per target (C-3): repo AND tag must match the confirmed plan
        await self._journal(op_id, f"{it.id}:resolving_compose", say, recovery)
        for t in m.targets:
            planned = t.resolved
            try:
                cfg = await self.docker.compose_config(t.ctx)
                t.resolved = str(cfg["services"][t.ctx.service].get("image", ""))
            except (DockerError, KeyError) as e:
                raise stop("failed", "compose", f"compose config invalid: {safe_exc(e)}", await undo()) from e
            if m.mode == "pinned" and (canon(t.resolved) != canon(t.container.image_ref)
                                       or split_ref(t.resolved)[2] != m.target):
                raise stop("failed", "compose",
                           f"compose resolves to {t.resolved}, expected tag {m.target} of {canon(t.container.image_ref)}",
                           await undo())
            if m.mode == "floating" and planned and canon(t.resolved) != canon(planned):
                raise stop("failed", "compose",
                           f"compose resolves to {t.resolved}, but the confirmed plan was for {planned}", await undo())

        # 4. pull (one per compose service)
        await self._journal(op_id, f"{it.id}:pulling", say, recovery)
        await say(f"pull {', '.join(sorted({t.resolved for t in m.targets}))}")
        pulled: set[tuple[str, str]] = set()
        for t in m.targets:
            if (t.ctx.project, t.ctx.service) in pulled:
                continue
            pulled.add((t.ctx.project, t.ctx.service))
            try:
                await self.docker.compose_pull(t.ctx, s.pull_timeout_seconds)
            except DockerError as e:
                raise stop("failed", "pull", f"pull failed, nothing was recreated: {safe_exc(e)}", await undo()) from e

        # 5. per-target expected image (C-3), digest verification, and "nothing new" detection (C-4)
        expect: dict[str, str] = {}
        for t in m.targets:
            new = await self.docker.image_info(t.resolved)
            if not new:
                raise stop("failed", "pull", f"image {t.resolved} is not present locally after the pull", await undo())
            err = self._check_pulled_digest(t.resolved, new, t.expected_digest or m.expected_digest)
            if err:
                raise stop("failed", "digest", err, await undo())
            expect[t.container.name] = new["id"]
        changed_services = {(t.ctx.project, t.ctx.service) for t in m.targets
                            if expect[t.container.name] != t.container.image_id}
        if not changed_services:
            undo_error = await undo()
            if undo_error:
                raise _Stop("failed", "compose_restore", undo_error, recovery)
            return "unchanged"
        # Every replica of a changed service is recreated by compose and must be verified, not just the first.
        changed = [t for t in m.targets if (t.ctx.project, t.ctx.service) in changed_services]
        await say("✔ new image(s): " + ", ".join(f"{t.container.name} {expect[t.container.name][7:19]}" for t in changed))

        # 6. recreate only the services whose image really changed (once per service)
        await self._journal(op_id, f"{it.id}:recreating", say, recovery)
        recreated: set[tuple[str, str]] = set()
        for t in changed:
            if (t.ctx.project, t.ctx.service) in recreated:
                continue
            recreated.add((t.ctx.project, t.ctx.service))
            await say(f"recreate {t.ctx.service} (--no-deps)")
            try:
                await self.docker.compose_up(t.ctx, s.up_timeout_seconds)
            except DockerError as e:
                raise _Stop("failed", "recreate", f"recreate failed: {safe_exc(e)}", recovery) from e

        # 7. verify every replica against ITS image
        await self._journal(op_id, f"{it.id}:verifying", say, recovery)
        for t in changed:
            ok, why = await self._verify(it, t, expect[t.container.name], say)
            if not ok:
                raise _Stop("failed", "verify", f"{t.ctx.service} ({t.container.name}): {why}", recovery)
        await self._journal(op_id, f"{it.id}:verified", say, recovery)
        return "success"

    def _prune_compose_backups(self, keep_dir: Path) -> None:
        """Bound the growth of compose-backup directories (they contain project secrets): keep the newest
        `compose_backup_keep`, never the one just created, only our own timestamped directories."""
        keep = self.settings.compose_backup_keep
        if keep <= 0:
            return
        try:
            dirs = [d for d in self.settings.backup_dir.iterdir()
                    if d.is_dir() and not d.is_symlink() and re.match(r"^\d{8}-\d{6}-", d.name)]
        except OSError:
            return
        dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        for old in dirs[keep:]:
            if old == keep_dir:
                continue
            with contextlib.suppress(OSError):
                shutil.rmtree(old)

    # ------------------------------------------------------------------ backup, previous state, recovery
    async def _pre_backup(self, actor: Actor, it: InventoryItem, say: Callable[[str], Awaitable[None]]) -> tuple[int | None, bool]:
        """(artifact_id, was_already_pinned). The lock heartbeat covers the whole backup; `say` fences afterwards."""
        if not it.stateful or it.backup_exempt:
            return None, False
        if self.backups is None or not it.backup_target:
            raise _Stop("failed", "backup", "no backup target is configured, nothing was changed")
        require(actor, Permission.BACKUP_RUN)
        require(actor, Permission.BACKUP_VERIFY)
        await say(f"{it.name}: pre-update backup of '{it.backup_target}'")
        try:
            job = await self.backups.run(actor, "pre_update", [it.backup_target], trigger="pre_update", force=True)
        except GnodeError as e:
            raise _Stop("failed", "backup", f"backup failed, nothing was changed: {safe_exc(e)}") from e
        res = job.results[0] if job.results else None
        if job.status != "success" or res is None or res.artifact_id is None:
            raise _Stop("failed", "backup", f"backup did not succeed ({res.error[:150] if res else job.status}); nothing was changed")
        ok, detail = await self.backups.verify_artifact(actor, res.artifact_id)
        if not ok:
            raise _Stop("failed", "backup", f"the pre-update backup failed verification ({detail[:150]}); nothing was changed")
        row = await self.db.fetchone("SELECT pinned FROM backup_artifacts WHERE id=?", (res.artifact_id,))
        was_pinned = bool(row and row["pinned"])     # a pre-existing/manual pin must survive pin release
        await self.backups.pin(res.artifact_id, True)
        await say(f"✔ backup artifact #{res.artifact_id} verified and pinned")
        return res.artifact_id, was_pinned

    async def _previous_state(self, m: MemberPlan) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for t in m.targets:
            info = await self.docker.image_info(t.container.image_id)
            digests = (info or {}).get("repo_digests") or []
            mine = self._pulled_digest(info, t.container.image_ref)
            out[t.container.name] = {"image_id": t.container.image_id, "image_ref": t.container.image_ref,
                                     "tag": split_ref(t.container.image_ref)[2] or "latest",
                                     "digest": mine or (digests[0] if digests else "")}
        return out

    # Per-member previous state lives in the existing text columns (no schema migration): previous_* are JSON dicts
    # keyed by container, and `compose_backup` holds a plain directory path for a single-member operation (the
    # historical format) or a JSON manifest {"members": {item_id: {dir, artifact, was_pinned, released}}} when an
    # operation has several members or pin bookkeeping is needed. `backup_artifact` keeps the first artifact id.
    @staticmethod
    def _manifest(compose_backup: str | None, backup_artifact: int | None) -> dict[str, dict[str, Any]]:
        if compose_backup and compose_backup.lstrip().startswith("{"):
            try:
                data = json.loads(compose_backup)
            except ValueError:
                data = {}
            if isinstance(data, dict) and isinstance(data.get("members"), dict):
                return {str(k): dict(v) for k, v in data["members"].items() if isinstance(v, dict)}
        if compose_backup or backup_artifact is not None:
            return {"_single": {"dir": compose_backup, "artifact": backup_artifact,
                                "was_pinned": False, "released": False}}
        return {}

    @staticmethod
    def _encode_manifest(members: dict[str, dict[str, Any]], multi: bool) -> str | None:
        if not members:
            return None
        if not multi and len(members) == 1:
            only = next(iter(members.values()))
            if only.get("dir") and not only.get("was_pinned") and not only.get("released"):
                return str(only["dir"])              # historical plain-path format
        return json.dumps({"members": members})

    async def _store_previous(self, op_id: int, prev: dict[str, dict[str, str]], bdir: str | None,
                              artifact_id: int | None, *, recovery: str | None = None, member_id: str = "",
                              was_pinned: bool = False, multi: bool = False) -> None:
        """Merge this member's previous state into the operation row and persist the recovery plan. Called BEFORE
        any compose edit/pull/recreate, so a crash always leaves a usable plan behind."""
        def fn(c: sqlite3.Connection) -> None:
            row = c.execute("SELECT previous_image_id, previous_digest, previous_tag, compose_backup, backup_artifact, "
                            "recovery_plan FROM update_operations WHERE operation_id=?", (op_id,)).fetchone()
            ids = json.loads(row["previous_image_id"] or "{}")
            digs = json.loads(row["previous_digest"] or "{}")
            tags = json.loads(row["previous_tag"] or "{}")
            for cname, p in prev.items():
                ids[cname], digs[cname], tags[cname] = p["image_id"], p["digest"], p["tag"]
            members = self._manifest(row["compose_backup"], row["backup_artifact"])
            key = member_id or "_single"
            entry = members.get(key, {})
            if bdir is not None:
                entry["dir"] = bdir
            if artifact_id is not None:
                entry["artifact"] = artifact_id
            entry["was_pinned"] = bool(entry.get("was_pinned") or was_pinned)
            entry.setdefault("released", False)
            if entry.get("dir") or entry.get("artifact") is not None:
                members[key] = entry
            stored_recovery = row["recovery_plan"]
            if recovery:
                base = re.sub(r"\nPhase journal:.*$", "", stored_recovery or "", flags=re.S)
                stored_recovery = f"{base}\n\n{recovery}" if base and recovery not in base else (base or recovery)
            c.execute("UPDATE update_operations SET previous_image_id=?, previous_digest=?, previous_tag=?, "
                      "compose_backup=?, backup_artifact=COALESCE(backup_artifact, ?), recovery_plan=? "
                      "WHERE operation_id=?",
                      (json.dumps(ids), json.dumps(digs), json.dumps(tags),
                       self._encode_manifest(members, multi), artifact_id,
                       redact(stored_recovery) if stored_recovery else None, op_id))
        await self.db.tx(fn)

    @staticmethod
    def _recovery_plan(m: MemberPlan, prev: dict[str, dict[str, str]], bdir: str, fb: list[tuple[str, str]], artifact_id: int | None) -> str:
        q = shlex.quote
        lines = [f"Recovery plan for {m.item.name}", f"Backups: {bdir}"]
        for t in m.targets:
            p = prev[t.container.name]
            lines.append(f"Container {t.container.name} ran image {p['image_id'][7:19] or '?'} (tag {p['tag']}"
                         + (f", digest {p['digest']}" if p["digest"] else "") + ")")
        if m.mode == "pinned" and fb:
            lines.append("The compose/.env files were edited. To restore them:")
            lines += [f"  cp -p {q(bak)} {q(orig)}" for orig, bak in fb]
        elif m.targets:
            first = m.targets[0]
            p = prev[first.container.name]
            lines.append("The previous image may still be in the local cache (unless it was pruned). Check with:")
            lines.append(f"  docker image inspect {q(p['image_id'])} --format '{{{{.Id}}}}'")
            lines.append(f"  to run it again: docker tag {q(p['image_id'])} {q(p['image_ref'])}   (then re-create the service)")
        for t in m.targets:
            lines.append(f"Inspect: docker logs --tail 100 {q(t.container.name)}")
            lines.append(f"Re-create after fixing or restoring: cd {q(t.ctx.workdir)} && docker compose up -d --no-deps {q(t.ctx.service)}")
        if artifact_id is not None:
            lines.append(f"A verified pre-update backup exists as artifact #{artifact_id} (pinned). Use the Backup menu -> restore plan.")
        lines.append("Databases and data were NOT restored automatically (live data may be newer than the backup). Restore only after checking the logs.")
        return "\n".join(lines)

    async def release_pins(self) -> int:
        """Unpin pre-update backups pinned by updates that were verified successful more than `pin_days` ago, so
        retention can manage them. Only artifacts pinned by that operation are unpinned (a pre-existing/manual pin,
        or an artifact another operation still relies on, stays pinned), and releasing is idempotent: a second call
        reports 0. Backups of failed updates stay pinned until someone looks at them."""
        if self.backups is None:
            return 0
        cutoff = self.clock() - self.settings.pin_days * 86400
        rows = await self.db.fetchall(
            "SELECT u.operation_id AS op, u.compose_backup, u.backup_artifact, o.status, o.dry_run, o.finished_at "
            "FROM update_operations u JOIN operations o ON o.id=u.operation_id "
            "WHERE u.compose_backup IS NOT NULL OR u.backup_artifact IS NOT NULL")
        manifests = {int(r["op"]): self._manifest(r["compose_backup"], r["backup_artifact"]) for r in rows}
        referenced_by: dict[int, set[int]] = {}
        for op_id, members in manifests.items():
            for entry in members.values():
                if entry.get("artifact") is not None:
                    referenced_by.setdefault(int(entry["artifact"]), set()).add(op_id)
        released = 0
        for r in rows:
            op_id = int(r["op"])
            if r["status"] != "success" or r["dry_run"] or not r["finished_at"] or r["finished_at"] >= cutoff:
                continue
            members = manifests[op_id]
            changed = False
            for entry in members.values():
                artifact = entry.get("artifact")
                if artifact is None or entry.get("released"):
                    continue
                entry["released"] = True
                changed = True
                if entry.get("was_pinned"):
                    continue                          # pinned before this update: not ours to unpin
                others = {o for o in referenced_by.get(int(artifact), set()) - {op_id}
                          if any(e.get("artifact") is not None and int(e["artifact"]) == int(artifact)
                                 and not e.get("released") for e in manifests[o].values())}
                if others:
                    continue                          # another operation still relies on this pin
                await self.backups.pin(int(artifact), False)
                released += 1
            if changed:
                await self.db.execute(
                    "UPDATE update_operations SET compose_backup=?, backup_artifact=NULL WHERE operation_id=?",
                    (self._encode_manifest(members, multi=True), op_id))
        return released

    # ------------------------------------------------------------------ verification
    async def _verify(self, it: InventoryItem, t: TargetPlan, expect_id: str, say: Callable[[str], Awaitable[None]]) -> tuple[bool, str]:
        """Verify THIS replica (by exact container name): running the new image, not restarting/crash-looping
        (restart count must not increase after it first looks healthy), then the configured application check."""
        ctx = t.ctx
        spec = it.verify_by_service.get(ctx.service) or it.verify or {"type": "health"}
        total, settle = self.settings.health_timeout_seconds, self.settings.settle_seconds
        deadline = self.clock() + total
        last, rc0, stable = "no container", None, 0
        c: ContainerInfo | None = None
        while self.clock() < deadline:
            c = await self.docker.get(t.container.name)
            if not c:
                last, stable = "container not found", 0
            elif c.image_id != expect_id:
                last, stable = "container is not running the new image", 0
            elif c.restarting or c.state in ("restarting", "exited", "dead") or not c.running:
                last, stable = f"container state: {c.state}", 0
                if rc0 is not None and c.restart_count > rc0:
                    last = f"container is crash-looping (restart count {rc0} -> {c.restart_count})"
            else:
                if rc0 is None:
                    rc0 = c.restart_count
                if c.restart_count > rc0:
                    # It looked fine and then restarted: never pass on the earlier healthy observation.
                    last, stable = f"restart loop detected (restart count {rc0} -> {c.restart_count})", 0
                    rc0 = c.restart_count
                elif c.health == "healthy":
                    stable += 1
                    if stable >= 2 or self.clock() + 3 >= deadline:
                        break                         # two consecutive healthy observations, same restart count
                    last = "healthy, confirming stability"
                elif c.health in ("starting", "unhealthy"):
                    last, stable = f"health: {c.health}", 0
                else:                                   # no healthcheck: running, no restarts, settled
                    age = self.clock() - parse_ts(c.started_at)
                    if age >= settle:
                        break
                    last = f"settling ({int(age)}s/{settle}s)"
            await self.sleep(3)
        else:
            return False, f"not healthy within {total}s ({last})"
        assert c is not None
        typ = spec.get("type", "health")
        if typ == "exec":
            rc, out = await self.docker.exec_check(c.name, list(spec["cmd"]), 20)
            if rc != 0 or (spec.get("expect") and spec["expect"] not in out):
                return False, f"application check failed: {out.strip()[:150]}"
        elif typ == "http":
            host = c.ips[0] if c.ips else "127.0.0.1"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"                    # IPv6 literal must be bracketed in a URL
            path = str(spec.get("path", "/"))
            if not path.startswith("/") or path.startswith("//") or any(ch.isspace() for ch in path):
                return False, f"invalid verify.path {path!r}"
            url = f"http://{host}:{spec['port']}{path}"
            expected = spec.get("expected_status")
            codes = {expected} if isinstance(expected, int) else set(expected or ())
            err = "no response"
            while True:
                try:
                    code = await self.http_status(url, 5)
                    # Only 2xx/3xx pass by default: 401/403/404 mean the app is not serving what we expect,
                    # unless the inventory explicitly configures that status as healthy.
                    if code in codes or (not codes and 200 <= code < 400):
                        break
                    err = f"HTTP {code}"
                except (aiohttp.ClientError, TimeoutError, OSError) as e:
                    err = type(e).__name__
                if self.clock() > deadline:
                    return False, f"{url} did not respond OK ({err})"
                await self.sleep(3)
        # Final fencing check: the container must still be up, on the new image, with no new restarts.
        final = await self.docker.get(t.container.name)
        if not final or not final.running or final.restarting or final.image_id != expect_id:
            return False, "container stopped or changed image during verification"
        if rc0 is not None and final.restart_count > rc0:
            return False, f"container restarted during verification (restart count {rc0} -> {final.restart_count})"
        await say(f"✔ {ctx.service} ({t.container.name}) verified ({typ} check)")
        return True, ""
