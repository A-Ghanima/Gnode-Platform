"""Composition root: builds every service from Settings and wires schedules. No business logic lives here.

`build_runtime(settings, check_only=True)` is what `python -m app.main --check` runs: it validates config,
migrations (against a throw-away copy of the database), target/inventory files and required backup
destinations without contacting Telegram, without writing to the production database, and without creating
or chmod-ing the backup root. Problems that would silently disable backups/updates are collected in
`Runtime.errors` (and mirrored in `warnings` for compatibility) so `--check` can exit non-zero.
"""

from __future__ import annotations

import inspect
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from app.bot.context import Services
from app.core.config import Settings
from app.core.exceptions import ConfigError, GnodeError
from app.core.permissions import Actor
from app.core.redaction import ev, safe_exc
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.infrastructure.docker import DockerClient
from app.infrastructure.storage.local import LocalStorage, MountedDirChannel
from app.infrastructure.telegram.delivery import TelegramDocumentChannel
from app.infrastructure.telegram.sender import TelegramMessageSender
from app.scheduler import ScheduleDef, Scheduler
from app.services.audit_manager.service import AuditManager
from app.services.backup_manager.engine import BackupEngine
from app.services.backup_manager.models import Target, load_targets
from app.services.confirmation import ConfirmationService
from app.services.docker_manager import DockerManager
from app.services.notification_manager import NotificationManager
from app.services.system_monitor import SystemMonitor
from app.services.update_manager.checker import Checker
from app.services.update_manager.engine import UpdateEngine
from app.services.update_manager.github import GitHubClient
from app.services.update_manager.inventory import load_inventory
from app.services.update_manager.models import InventoryItem, UpdateSettings
from app.services.update_manager.notifier import UpdateNotifier
from app.services.update_manager.registry import RegistryClient
from app.services.user_manager.service import UserManager

log = logging.getLogger("bootstrap")


class Events:
    """Adapts NotificationManager to the small EventSink protocol used by the engines (which ignore return values)."""

    def __init__(self, nm: NotificationManager) -> None:
        self.nm = nm

    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None:
        await self.nm.emit(category, key, severity, title, body, group)

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None:
        await self.nm.resolve(category, key, title, body)


@dataclass
class Runtime:
    services: Services
    sender: TelegramMessageSender
    http: aiohttp.ClientSession | None
    scheduler: Scheduler
    warnings: list[str] = field(default_factory=list)
    # Problems that silently disable a safety feature (no backup targets, broken inventory, a required
    # destination that does not exist). `--check` fails on these; a normal start logs them loudly and
    # continues degraded rather than refusing to run at all.
    errors: list[str] = field(default_factory=list)
    check_only: bool = False
    _scratch: tempfile.TemporaryDirectory[str] | None = field(default=None, repr=False)
    _instance_lock: Any = field(default=None, repr=False)

    async def close(self) -> None:
        await self.sender.close()
        if self.http is not None:
            await self.http.close()
        await self.services.db.close()
        if self._instance_lock is not None:
            lock, self._instance_lock = self._instance_lock, None
            try:
                await lock.release()
            except Exception as e:                       # close must not fail on lock release
                ev(log, "instance_lock.release_failed", logging.WARNING, error=safe_exc(e))
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None


def _paths(settings: Settings) -> tuple[Path, Path]:
    env = settings.environ
    base = Path(env.get("CONFIG_DIR", "config"))
    return Path(env.get("INVENTORY_FILE", str(base / "inventory.json"))), settings.backup.targets_file


def _construct(factory: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call `factory`, passing only the keyword arguments its signature accepts.

    Lets bootstrap offer newer wiring (gnode_root, self_container_name, ...) to components that support
    it without breaking ones that do not yet.
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):                      # pragma: no cover - builtins
        return factory(*args, **kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return factory(*args, **kwargs)
    return factory(*args, **{k: v for k, v in kwargs.items() if k in params})


def critical_predicate(items: list[InventoryItem], extra: frozenset[str], checker: Checker | None = None,
                       *, fail_closed: bool = False) -> Callable[[Any], bool]:
    """A container is critical iff named in CRITICAL_CONTAINERS, or it is exactly a container a critical
    inventory item names (`containers: ["name"]` or `["project/service"]`).

    Deliberately NOT the checker's update matching: matching by image or bare service name across projects
    attached the critical flag to stray same-image containers and to another project's `db`.
    `fail_closed=True` (inventory present but unloadable) treats every container as critical: docker
    control then needs the second approver until the inventory is fixed, instead of silently dropping
    protection in exactly the configuration that looks safest.
    """
    crit_names: set[str] = set()
    crit_project_service: set[tuple[str, str]] = set()
    for it in items:
        if not it.critical:
            continue
        for entry in it.containers:
            if "/" in entry:
                project, _, service = entry.partition("/")
                crit_project_service.add((project, service))
            else:
                crit_names.add(entry)

    def is_critical(c: Any) -> bool:
        if fail_closed or c.name in extra or c.name in crit_names:
            return True
        return (getattr(c, "project", None), getattr(c, "service", None)) in crit_project_service
    return is_critical


def acquire_instance_lock(data_dir: Path) -> int:
    """Exclusive non-blocking flock on `<data_dir>/instance.lock`; returns the held fd.

    Prevents a duplicate bot instance (or a migrate --apply) from running recover() against the same
    database/backup root and corrupting the first instance's in-flight work. Raises GnodeError if held.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(data_dir / "instance.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as e:
        os.close(fd)
        raise GnodeError("another gnode-ops instance is already running against this data directory") from e
    except ImportError:                                  # pragma: no cover - non-POSIX fallback: no lock available
        pass
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


async def build_runtime(settings: Settings, *, check_only: bool = False) -> Runtime:
    scratch: tempfile.TemporaryDirectory[str] | None = None
    db_path = settings.db_path
    if check_only:
        # Validate migrations/config against a copy: --check must not write to the production database.
        scratch = tempfile.TemporaryDirectory(prefix="gnode-check-")
        db_path = Path(scratch.name) / "gnode-ops.db"
        if settings.db_path.exists():
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(settings.db_path) + suffix)
                if src.exists():
                    shutil.copy2(src, Path(str(db_path) + suffix))
    db = Database(db_path)
    try:
        await db.start()
    except BaseException:
        if scratch is not None:
            scratch.cleanup()
        raise
    resources: list[aiohttp.ClientSession] = []
    try:
        rt = await _assemble(settings, db, resources, check_only=check_only)
    except BaseException:
        for r in resources:
            await r.close()
        await db.close()
        if scratch is not None:
            scratch.cleanup()
        raise
    rt._scratch = scratch
    rt.check_only = check_only
    return rt


async def _assemble(settings: Settings, db: Database, resources: list[aiohttp.ClientSession],
                    *, check_only: bool = False) -> Runtime:
    warnings: list[str] = []
    errors: list[str] = []

    def problem(msg: str) -> None:
        """A safety feature is disabled by this: visible in warnings AND fatal for --check."""
        warnings.append(msg)
        errors.append(msg)

    audit = AuditManager(db)
    users = UserManager(db, audit, settings.super_admin_ids)
    await users.sync_roles()
    await users.ensure_bootstrap()
    locks = LockManager(db)
    async def _role_of(uid: int) -> Any:  # approver role re-check at consume time
        row = await users.get(uid)
        if row is None or row["status"] != "active":
            return None
        from app.core.permissions import Role as _Role
        return _Role(row["role"])
    confirmations = ConfirmationService(db, settings.confirmation_ttl_seconds, role_of=_role_of)
    sender = TelegramMessageSender(settings.telegram_token)
    notifications = NotificationManager(db, sender)
    events = Events(notifications)

    # ---- backup engine
    storage = LocalStorage(settings.backup_root)
    if check_only:
        if not settings.backup_root.exists():
            warnings.append(f"backup root {settings.backup_root} does not exist yet (created on first start)")
        elif not os.access(settings.backup_root, os.W_OK):
            problem(f"backup root {settings.backup_root} is not writable by uid {os.getuid()}")
    else:
        storage.ensure()
    targets: list[Target] = []
    try:
        targets = load_targets(settings.backup.targets_file, settings.environ)
        if not targets:
            problem("backup: no backup targets configured; scheduled backups will fail until targets are added")
    except ConfigError as e:
        problem(f"backup: {e}")
    channels: list[Any] = []
    if settings.backup.telegram_delivery:
        channels.append(TelegramDocumentChannel(settings.telegram_token, list(settings.super_admin_ids), settings.backup.telegram_max_bytes))
    mounted_dir = settings.environ.get("BACKUP_MOUNTED_DIR", "").strip()
    mounted_name = settings.environ.get("BACKUP_MOUNTED_NAME", "mounted").strip() or "mounted"
    if mounted_dir:
        channels.append(MountedDirChannel(mounted_name, Path(mounted_dir)))
    # Required destinations: retention must not delete the last local copy until a verified copy exists
    # at each of these. BACKUP_REQUIRED_DESTINATIONS=telegram,mounted. A configured mounted dir is
    # required by default (it is a deliberate off-host destination); Telegram is not auto-required
    # because oversize artifacts are legitimately skipped there.
    required_env = settings.environ.get("BACKUP_REQUIRED_DESTINATIONS")
    if required_env is not None:
        required = [x.strip() for x in required_env.split(",") if x.strip()]
    elif mounted_dir:
        required = [mounted_name]
    else:
        required = []
    known = {c.name for c in channels}
    for dest in required:
        if dest not in known:
            problem(f"backup: required destination {dest!r} is not a configured channel (configured: {sorted(known) or 'none'}); "
                    "retention protection for it would be vacuous")
    backups = BackupEngine(db=db, locks=locks, audit=audit, storage=storage, settings=settings.backup, targets=targets,
                           channels=channels, required_destinations=required, events=events)
    await backups.sync_targets()

    # ---- inventory: ALWAYS loaded (critical-container protection must not depend on updates being on)
    inventory_path, _ = _paths(settings)
    items: list[InventoryItem] = []
    inventory_broken = False
    if inventory_path.exists() or settings.updates_enabled:
        try:
            items, inv_warnings = load_inventory(inventory_path)
            warnings += [f"inventory: {w}" for w in inv_warnings]
        except ConfigError as e:
            inventory_broken = True
            if settings.updates_enabled:
                problem(f"updates disabled: {e}")
            else:
                problem(f"inventory unreadable, critical-container protection failing closed: {e}")
    for it in items:
        if it.critical and not it.containers:
            warnings.append(f"inventory {it.id}: critical=true but no containers named; critical protection "
                            "cannot identify its container (add containers: [\"name\"] or [\"project/service\"])")

    # ---- docker + updates
    docker_client = _construct(DockerClient, settings.docker_host, gnode_root=settings.gnode_root)
    http: aiohttp.ClientSession | None = None
    checker: Checker | None = None
    updates: UpdateEngine | None = None
    if settings.updates_enabled and items:
        http = aiohttp.ClientSession()
        resources.append(http)
        creds = {"docker.io": (settings.dockerhub_user, settings.dockerhub_token)} if settings.dockerhub_user and settings.dockerhub_token else {}
        registry = RegistryClient(http, credentials=creds)
        checker = _construct(Checker, db, docker_client, items, GitHubClient(http, db, token=settings.github_token),
                             registry, gnode_root=settings.gnode_root,
                             self_container_name=settings.environ.get("SELF_CONTAINER_NAME", "gnode-ops"))
        await checker.load()
        try:
            for unit_id, item_id, prob in await checker.validate():
                warnings.append(f"inventory {unit_id}/{item_id}: {prob}")
        except GnodeError as e:                       # Docker down at start must not stop the bot (it reports Docker status itself)
            warnings.append(f"inventory not validated: {safe_exc(e)}")
        own_name = settings.environ.get("SELF_CONTAINER_NAME", "gnode-ops")
        updates = _construct(UpdateEngine, db=db, locks=locks, audit=audit, docker=docker_client, units=checker,
                             confirmations=confirmations,
                             settings=UpdateSettings(dry_run=settings.dry_run, backup_dir=settings.data_dir / "update-backups",
                                                     min_free_bytes=settings.backup.min_free_bytes),
                             backups=backups, events=events, registry=registry,
                             gnode_root=settings.gnode_root, self_container_name=own_name,
                             protected_containers=frozenset({own_name}))
    elif settings.updates_enabled and not inventory_broken:
        problem("updates enabled but inventory is empty; updates disabled")
    extra = frozenset(x.strip() for x in settings.environ.get("CRITICAL_CONTAINERS", "").split(",") if x.strip())
    own = settings.environ.get("SELF_CONTAINER_NAME", "gnode-ops")
    docker = DockerManager(docker=docker_client, db=db, locks=locks, audit=audit, confirmations=confirmations,
                           is_critical=critical_predicate(items, extra, checker, fail_closed=inventory_broken),
                           protected=frozenset({own}))
    monitor = _construct(SystemMonitor, disk_paths=sorted({str(settings.data_dir), str(settings.backup_root), "/"}),
                         thresholds=settings.alerts, events=events, db=db)
    scheduler = Scheduler(db, locks, settings.tz, events)
    svc = Services(settings=settings, db=db, locks=locks, users=users, audit=audit, confirmations=confirmations, notifications=notifications,
                   backups=backups, docker=docker, monitor=monitor, scheduler=scheduler, updates=updates, checker=checker)
    register_jobs(svc, events)
    await scheduler.sync(schedule_defs(settings, updates is not None))
    return Runtime(svc, sender, http, scheduler, warnings, errors)


def schedule_defs(settings: Settings, updates: bool) -> list[ScheduleDef]:
    defs = [
        ScheduleDef("backup.daily", "backup.full", {"type": "daily", "at": settings.backup.daily_at}, enabled=settings.backup.schedule_enabled),
        ScheduleDef("backup.retention", "backup.retention", {"type": "daily", "at": "04:30"}),
        ScheduleDef("backup.verify", "backup.verify", {"type": "weekly", "at": "05:00", "days": ["sun"]}),
        ScheduleDef("backup.redeliver", "backup.redeliver", {"type": "interval", "minutes": 60}),
        ScheduleDef("monitor.sample", "monitor.sample", {"type": "interval", "minutes": 5}),
        ScheduleDef("housekeeping", "housekeeping", {"type": "daily", "at": "03:30"}),
    ]
    if updates:
        defs += [ScheduleDef("updates.scan", "updates.scan", {"type": "interval", "minutes": max(15, settings.scan_interval_minutes)}),
                 ScheduleDef("updates.pins", "updates.pins", {"type": "daily", "at": "04:00"})]
    return defs


async def _maybe_call(obj: Any, names: tuple[str, ...], *args: Any) -> int | None:
    """Call the first existing housekeeping/prune method among `names`; None if the component has none."""
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            out = fn(*args)
            if inspect.isawaitable(out):
                out = await out
            if isinstance(out, dict):
                return int(sum(v for v in out.values() if isinstance(v, (int, float))))
            return int(out) if isinstance(out, (int, float)) else 0
    return None


def register_jobs(svc: Services, events: Events) -> None:
    """Scheduled handlers RAISE on failure: returning a 'failed: ...' string used to be recorded as a
    successful run (and sent a 'recovered' notification)."""
    sch = svc.scheduler
    assert sch is not None
    system = Actor.system("scheduler")

    async def backup_full(_: dict[str, Any]) -> str | None:
        res = await svc.backups.run(system, "full", trigger="schedule")
        summary = f"{res.status}: " + ", ".join(f"{r.target_id}={r.status}" for r in res.results)
        if res.status != "success":
            raise GnodeError(f"scheduled backup {summary}")
        return summary

    async def retention(_: dict[str, Any]) -> str | None:
        decisions = await svc.backups.apply_retention(system)
        deleted = sum(1 for d in decisions if d.get("action") == "delete")
        kept = sum(1 for d in decisions if d.get("action") == "keep")
        failed = [d for d in decisions if d.get("action") == "error"]
        if failed:
            raise GnodeError(f"retention deleted {deleted}, kept {kept}, {len(failed)} error(s): "
                             + "; ".join(str(d.get("reason", "")) for d in failed[:3]))
        return f"deleted {deleted} artifact(s), kept {kept}"

    async def verify(_: dict[str, Any]) -> str | None:
        if not svc.backups.targets:
            await events.emit("backup", "verify:no-targets", "error", "Backup verification impossible",
                              "no backup targets are configured")
            raise GnodeError("backup verification: no backup targets configured")
        out = await svc.backups.verify_latest(system)
        missing = sorted(set(svc.backups.targets) - set(out))
        bad = sorted([t for t, (ok, _) in out.items() if not ok] + missing)
        if bad:
            await events.emit("backup", "verify:" + ",".join(bad), "error", "Backup verification failed",
                              ", ".join(bad) + (" (no artifact to verify)" if missing else ""))
            raise GnodeError(f"backup verification failed for: {', '.join(bad)}")
        return f"{len(out)} ok, 0 failed"

    async def redeliver(_: dict[str, Any]) -> str | None:
        fn = getattr(svc.backups, "redeliver_failed", None) or getattr(svc.backups, "redeliver", None)
        if fn is None:                                   # pragma: no cover - engine provides it
            raise GnodeError("backup redelivery sweep is not available in this build")
        out = fn(system) if len(inspect.signature(fn).parameters) else fn()
        if inspect.isawaitable(out):
            out = await out
        if isinstance(out, dict):
            failed = int(out.get("failed", 0))
            summary = ", ".join(f"{k}={v}" for k, v in sorted(out.items()))
        else:
            failed, summary = 0, f"redelivered {out}"
        if failed:
            raise GnodeError(f"backup redelivery still failing: {summary}")
        return summary

    async def sample(_: dict[str, Any]) -> str | None:
        await svc.monitor.evaluate()
        await svc.monitor.evaluate_power()
        return None

    async def power(_: dict[str, Any]) -> str | None:
        await svc.monitor.evaluate_power()
        return None

    async def housekeeping(_: dict[str, Any]) -> str | None:
        parts = [f"notifications={await svc.notifications.purge()}",
                 f"confirmations={await svc.confirmations.purge_expired()}",
                 f"audit={await svc.audit.prune()}",
                 f"locks={await svc.locks.clear_expired()}"]
        # Prune unbounded growth wherever the owning component exposes it.
        for label, obj, names in (
            ("db", svc.db, ("housekeeping", "prune_old", "prune")),
            ("scheduler", sch, ("housekeeping", "prune_job_runs")),
            ("backups", svc.backups, ("prune_orphans", "housekeeping")),
            ("updates", svc.updates, ("prune_compose_backups", "housekeeping")),
            ("checker", svc.checker, ("prune", "housekeeping")),
        ):
            if obj is None:
                continue
            n = await _maybe_call(obj, names)
            if n is not None:
                parts.append(f"{label}={n}")
        return "purged " + " ".join(parts)

    sch.register("backup.full", backup_full)
    sch.register("backup.retention", retention)
    sch.register("backup.verify", verify)
    sch.register("backup.redeliver", redeliver)
    sch.register("monitor.sample", sample)
    sch.register("monitor.power", power)
    sch.register("housekeeping", housekeeping)
    if svc.checker is not None and svc.updates is not None:
        checker, engine = svc.checker, svc.updates
        notifier = UpdateNotifier(svc.db, checker, events)

        async def scan(_: dict[str, Any]) -> str | None:
            res = await checker.scan(trigger="schedule")
            announced = await notifier.announce_new()
            summary = (f"{res.get('count', 0)} checked, {res.get('updates', 0)} updates, "
                       f"{res.get('errors', 0)} errors, {announced} announced")
            if res.get("count") and res.get("errors", 0) >= res.get("count", 0):
                raise GnodeError(f"update scan failed for every service: {summary}")
            return summary

        async def pins(_: dict[str, Any]) -> str | None:
            return f"released {await engine.release_pins()} pin(s)"

        sch.register("updates.scan", scan)
        sch.register("updates.pins", pins)


async def recover(rt: Runtime) -> dict[str, Any]:
    """Run once at start-up, before polling: nothing from a previous process is left looking 'running'.

    Takes the single-instance lock first (held for the process lifetime, released by Runtime.close):
    a duplicate instance must not recover() over the first instance's in-flight backups/updates.
    """
    if rt._instance_lock is None and not rt.check_only:
        # LockManager's flock (Busy if another instance holds it); held until Runtime.close().
        rt._instance_lock = await rt.services.locks.acquire_instance_lock()
    svc = rt.services
    out: dict[str, Any] = {"backup": await svc.backups.recover(), "scheduler": await rt.scheduler.mark_interrupted()}
    if svc.updates is not None:
        out["updates"] = await svc.updates.recover()
    out["locks"] = await svc.locks.clear_expired()
    ev(log, "startup.recovered", logging.INFO, **{k: str(v) for k, v in out.items()})
    return out


def write_heartbeat(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(str(os.getpid()))
        os.replace(tmp, path)
    except OSError as e:
        ev(log, "heartbeat.failed", logging.WARNING, error=safe_exc(e))


async def heartbeat_loop(path: Path, stop: Any, interval: float = 30.0) -> None:
    import asyncio
    while not stop.is_set():
        write_heartbeat(path)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def power_loop(monitor: Any, stop: Any, interval: float = 10.0) -> None:
    """Charger/battery check every few seconds (scheduler granularity is 1 minute, too slow
    for 'the charger was unplugged'). Cheap sysfs reads; dedup/resolve live in the monitor."""
    import asyncio
    while not stop.is_set():
        try:
            await monitor.evaluate_power()
        except Exception as e:  # never let the loop die on a transient sysfs/DB error
            ev(log, "monitor.power_failed", logging.WARNING, error=safe_exc(e))
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
