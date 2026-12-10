"""Backup engine.

Invariants (each has a test in tests/test_backup_*.py):

 1. An artifact only exists under its final name after: dump succeeded -> fsync -> verification passed -> atomic rename.
    A *pending* DB row (status='missing', verify_status='unverified') is inserted before the rename, so a crash in
    the publish window leaves a reconcilable row, never an uncatalogued orphan file; `recover()` promotes or
    quarantines whatever it finds. Artifact names carry a random suffix: two runs can never overwrite each other.
 2. Delivery (Telegram, mounted disk, ...) NEVER deletes or moves the local artifact. Only `apply_retention` deletes.
 3. Retention never deletes: pinned restore points, the newest `keep_last` *real* (file-present) artifacts, the newest
    `keep_last` verified ones, or an artifact whose required destination has not confirmed a *verified* delivery.
    Deletion is claim-first: a conditional UPDATE (pinned=0 AND status IN (...)) wins the artifact before any file
    is touched, so a pin landing mid-retention is honoured. Phantom rows (DB says present, file gone) never count
    as protection for deleting a real copy.
 4. A failed target never stops other targets; the job reports `partial`. A *delivery* failure also makes the job
    `partial` (never silent success), keeps the failure alert open, and is retried by `redeliver_failed()`.
 5. At most one backup job runs at a time (database lock, survives restarts). The lock TTL covers one target's
    worst case -- dump_attempts*job_timeout + backoffs + verify timeout + per-channel delivery attempts -- and a
    heartbeat refreshes it during dump/verify/delivery; if a refresh reports the lock lost, the job aborts
    (fencing) instead of racing the new holder. Scheduled runs are skipped if the target was backed up recently
    *and that file still exists*; manual runs are quota-limited per target per hour (force bypasses).
 6. "Success" notifications are emitted only after verification (and, for delivery, after the destination's
    confirmation). Audit/notify failures after the outcome is recorded never overwrite that outcome.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import shlex
import socket
import sqlite3
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from app.core.config import BackupSettings
from app.core.exceptions import (
    BackupError,
    BackupIntegrityError,
    Busy,
    ErrorClass,
    NotFound,
    RateLimited,
    ValidationError,
    classify,
)
from app.core.permissions import Actor, Permission, require
from app.core.redaction import ev, safe_exc
from app.infrastructure.database.db import Database, Row
from app.infrastructure.database.locks import LockManager
from app.infrastructure.storage.base import DeliveryChannel
from app.infrastructure.storage.local import LocalStorage
from app.services.audit_manager.service import AuditManager
from app.services.backup_manager import verify as verifier
from app.services.backup_manager.dumpers import Dumper, default_dumpers
from app.services.backup_manager.models import (
    JobResult,
    RestorePlan,
    RestoreTestResult,
    Target,
    TargetResult,
)

log = logging.getLogger("backup")
LOCK_NAME = "backup:global"
_ARTIFACT_EXTS = (".sql.gz", ".dump", ".sqlite3.gz", ".tar.gz")


class _LockLost(Busy):
    """The backup lock was taken over / expired: abort immediately, do not race the new holder."""


class EventSink(Protocol):
    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None: ...
    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None: ...


class NullSink:
    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None:
        return None

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None:
        return None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _manifest_type(art: Row) -> str:
    try:
        doc = json.loads(art["manifest"] or "{}")
    except (ValueError, TypeError):
        return ""
    return str(doc.get("type", "")) if isinstance(doc, dict) else ""


class BackupEngine:
    def __init__(
        self,
        *,
        db: Database,
        locks: LockManager,
        audit: AuditManager,
        storage: LocalStorage,
        settings: BackupSettings,
        targets: Sequence[Target],
        channels: Sequence[DeliveryChannel] = (),
        required_destinations: Sequence[str] = (),
        dumpers: dict[str, Dumper] | None = None,
        events: EventSink | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff_base: float = 5.0,
        max_artifact_bytes: int = 64 * 1024**3,
        manual_max_per_hour: int = 6,
        heartbeat_interval_seconds: float = 30.0,
        verify_timeout_seconds: float = 600.0,
        delivery_attempt_timeout_seconds: float = 600.0,
    ) -> None:
        self.db, self.locks, self.audit, self.storage = db, locks, audit, storage
        self.settings = settings
        self.targets = {t.id: t for t in targets}
        self.channels = list(channels)
        self.required = set(required_destinations)
        unknown_required = self.required - {c.name for c in self.channels}
        if unknown_required:
            # Not fatal here (bootstrap reports it as a config problem), but never silent: retention will keep
            # artifacts for these destinations and every job will report the missing delivery as partial.
            ev(log, "backup.required_destination_unknown", level=logging.ERROR, destinations=sorted(unknown_required))
        self.dumpers = dumpers or default_dumpers()
        self.events: EventSink = events or NullSink()
        self.clock, self.sleep, self.backoff_base = clock, sleep, backoff_base
        self.max_artifact_bytes = max(1, int(max_artifact_bytes))
        self.manual_max_per_hour = max(0, int(manual_max_per_hour))
        self.heartbeat_interval = max(0.05, float(heartbeat_interval_seconds))
        self.verify_timeout = max(1.0, float(verify_timeout_seconds))
        self.delivery_attempt_timeout = max(1.0, float(delivery_attempt_timeout_seconds))

    # ================================================================== lock heartbeat / fencing
    def _lock_ttl(self) -> float:
        """Worst case for ONE target (the heartbeat covers multi-target jobs):
        dump_attempts*job_timeout + retry backoffs + verify + 3 delivery attempts per channel + margin."""
        s = self.settings
        backoffs = sum(self.backoff_base * 2 ** i for i in range(max(0, s.dump_attempts - 1)))
        delivery = sum(3 * (float(getattr(c, "timeout_seconds", self.delivery_attempt_timeout)) + 120.0)
                       for c in self.channels)
        return float(s.dump_attempts * s.job_timeout_seconds + backoffs + self.verify_timeout + delivery + 120.0)

    async def _refresh_or_raise(self, owner: str, ttl: float) -> None:
        if not await self.locks.refresh(LOCK_NAME, owner, ttl):
            raise _LockLost("backup lock lost (expired or taken over); aborting instead of racing another job")

    @contextlib.asynccontextmanager
    async def _heartbeat(self, owner: str, ttl: float) -> Any:
        """Refresh the lock in the background; on refresh=False cancel the holder task (fencing)."""
        lost = asyncio.Event()
        holder = asyncio.current_task()

        async def beat() -> None:
            interval = min(self.heartbeat_interval, max(0.05, ttl / 3))
            while True:
                await asyncio.sleep(interval)
                try:
                    ok = await self.locks.refresh(LOCK_NAME, owner, ttl)
                except Exception:
                    ok = False
                if not ok:
                    lost.set()
                    if holder is not None and not holder.done():
                        holder.cancel()
                    return

        task = asyncio.create_task(beat())
        try:
            yield lost
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ================================================================== lifecycle
    async def sync_targets(self) -> None:
        """Mirror the inventory into the database (non-secret parameters only)."""
        def fn(c: sqlite3.Connection) -> None:
            for t in self.targets.values():
                params = {k: v for k, v in t.params.items() if k != "password_env"}
                c.execute(
                    "INSERT INTO backup_targets(id,type,kind,description,config,critical,enabled) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET type=excluded.type, kind=excluded.kind, description=excluded.description, "
                    "config=excluded.config, critical=excluded.critical, enabled=excluded.enabled",
                    (t.id, t.type, t.kind, t.description, json.dumps(params), int(t.critical), int(t.enabled)),
                )
            c.execute("INSERT OR IGNORE INTO backup_destinations(id,type,role,config) VALUES ('local','local','primary','{}')")
            for ch in self.channels:
                kind = "telegram" if ch.name == "telegram" else "remote"
                role = "notify" if kind == "telegram" else "replica"
                c.execute("INSERT OR IGNORE INTO backup_destinations(id,type,role,config) VALUES (?,?,?,'{}')", (ch.name, kind, role))
        await self.db.tx(fn)

    async def recover(self) -> dict[str, int]:
        """Start-up reconciliation. Call only under the single-instance lock (bootstrap does).

        Jobs left 'running' become 'interrupted'; partials are removed; pending artifact rows (crash in the
        publish window) are promoted if the file+checksum are good, marked corrupt/deleted otherwise; artifact
        files with no DB row are catalogued when their manifest verifies, quarantined (renamed `.orphan`, never
        silently deleted) when it does not; old quarantines are pruned.
        """
        now = self.clock()
        jobs = await self.db.execute_rowcount(
            "UPDATE backup_jobs SET status='interrupted', finished_at=?, summary='process stopped during the job' WHERE status='running'", (now,))
        await self.db.execute_rowcount(
            "UPDATE operations SET status='interrupted', finished_at=?, summary='process stopped during the operation' "
            "WHERE kind='backup' AND status='running'", (now,))
        partials = 0
        if self.storage.root.exists():
            for p in [*self.storage.root.rglob("*.partial"), *self.storage.root.rglob(".sqlite-*"), *self.storage.root.rglob(".verify-*")]:
                with contextlib.suppress(OSError):
                    if p.is_dir() and not p.is_symlink():
                        import shutil
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink()
                    partials += 1
        promoted = quarantined = catalogued = pruned = 0
        # 1. pending rows from the publish window
        for art in await self.db.fetchall(
                "SELECT * FROM backup_artifacts WHERE verify_status='unverified' AND status!='deleted'"):
            path = Path(art["path"])
            if path.is_file() and not path.is_symlink() and \
                    await asyncio.to_thread(verifier.sha256_file, path) == art["sha256"]:
                await self.db.execute(
                    "UPDATE backup_artifacts SET status='present', verify_status='ok', verified_at=? WHERE id=? AND verify_status='unverified'",
                    (now, art["id"]))
                promoted += 1
            elif path.exists():
                await self.db.execute(
                    "UPDATE backup_artifacts SET status='corrupt', verify_status='failed' WHERE id=? AND verify_status='unverified'",
                    (art["id"],))
            else:
                await self.db.execute(
                    "UPDATE backup_artifacts SET status='deleted', deleted_at=?, delete_reason='orphan-reconciled' "
                    "WHERE id=? AND verify_status='unverified'", (now, art["id"]))
                pruned += 1
        # 2. files with no row (pre-pending-row builds, manual copies into the root)
        if self.storage.root.exists():
            known = {r["path"] for r in await self.db.fetchall("SELECT path FROM backup_artifacts")}
            for p in sorted(self.storage.root.rglob("*")):
                if not p.is_file() or p.is_symlink() or str(p) in known:
                    continue
                if p.name.endswith((".manifest.json", ".partial", ".orphan")) or not p.name.endswith(_ARTIFACT_EXTS):
                    continue
                outcome = await self._catalogue_orphan(p, now)
                if outcome is True:
                    catalogued += 1
                elif outcome is None:
                    pass        # valid manifest+checksum but target no longer configured: leave the file alone
                else:
                    with contextlib.suppress(OSError):
                        p.replace(p.with_name(p.name + ".orphan"))
                        manifest = p.with_name(p.name + ".manifest.json")
                        if manifest.exists():
                            manifest.replace(manifest.with_name(manifest.name + ".orphan"))
                        quarantined += 1
            # 3. prune quarantines older than 30 days (bounded growth)
            for p in self.storage.root.rglob("*.orphan"):
                with contextlib.suppress(OSError):
                    if p.is_file() and now - p.stat().st_mtime > 30 * 86400:
                        p.unlink()
                        pruned += 1
        cleared = await self.locks.clear_expired()
        ev(log, "backup.recover", interrupted_jobs=jobs, partials_removed=partials, locks_cleared=cleared,
           promoted=promoted, catalogued=catalogued, quarantined=quarantined, pruned=pruned)
        return {"interrupted": jobs, "partials": partials, "locks": cleared, "promoted": promoted,
                "catalogued": catalogued, "quarantined": quarantined, "pruned": pruned}

    async def _catalogue_orphan(self, path: Path, now: float) -> bool | None:
        manifest_path = path.with_name(path.name + ".manifest.json")
        if not manifest_path.is_file():
            return False
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(manifest, dict):
            return False
        target_id = manifest.get("target")
        digest = manifest.get("sha256")
        size = manifest.get("size_bytes")
        if not isinstance(digest, str) or size != path.stat().st_size:
            return False
        if await asyncio.to_thread(verifier.sha256_file, path) != digest:
            return False
        if target_id not in self.targets:
            return None
        job_id = await self.db.execute(
            "INSERT INTO backup_jobs(kind,trigger,requested_by,status,started_at,finished_at,summary) "
            "VALUES ('full','api',0,'success',?,?, 'recovered orphan artifact')", (now, now))
        await self.db.execute(
            "INSERT INTO backup_artifacts(job_id,target_id,path,size_bytes,sha256,created_at,consistency,tool,"
            "verify_status,verified_at,manifest) VALUES (?,?,?,?,?,?,?,?, 'ok',?,?)",
            (job_id, target_id, str(path), size, digest, path.stat().st_mtime,
             str(manifest.get("consistency", "recovered")), str(manifest.get("tool", "")), now, json.dumps(manifest)))
        return True

    async def prune_orphans(self) -> int:
        """Housekeeping hook (bootstrap): prune old quarantines and long-deleted artifact rows. 0 if a job runs."""
        now = self.clock()
        pruned = 0
        if self.storage.root.exists():
            for p in self.storage.root.rglob("*.orphan"):
                with contextlib.suppress(OSError):
                    if p.is_file() and now - p.stat().st_mtime > 30 * 86400:
                        p.unlink()
                        pruned += 1
        cutoff = now - 365 * 86400
        stale = await self.db.fetchall(
            "SELECT id FROM backup_artifacts WHERE status='deleted' AND deleted_at IS NOT NULL AND deleted_at<?", (cutoff,))
        for row in stale:
            await self.db.execute("DELETE FROM backup_deliveries WHERE artifact_id=?", (row["id"],))
            pruned += await self.db.execute_rowcount(
                "DELETE FROM backup_artifacts WHERE id=? AND status='deleted' AND pinned=0", (row["id"],))
        return pruned

    # ================================================================== running
    def _select(self, kind: str, target_ids: Sequence[str] | None) -> list[Target]:
        enabled = [t for t in self.targets.values() if t.enabled]
        if kind == "full":
            return enabled
        if kind == "database":
            return [t for t in enabled if t.kind == "database"]
        if kind == "application":
            return [t for t in enabled if t.kind in ("application", "config")]
        if kind in ("single", "pre_update"):
            if not target_ids:
                raise ValidationError("choose at least one backup target")
            unique = list(dict.fromkeys(target_ids))          # duplicates would overwrite/corrupt one artifact
            unknown = [i for i in unique if i not in self.targets]
            if unknown:
                raise NotFound(f"unknown backup target(s): {', '.join(unknown)}")
            disabled = [i for i in unique if not self.targets[i].enabled]
            if disabled:
                raise ValidationError(f"backup target(s) disabled in the inventory: {', '.join(disabled)}")
            return [self.targets[i] for i in unique]
        raise ValidationError(f"unknown backup kind {kind!r}")

    async def run(self, actor: Actor, kind: str = "full", target_ids: Sequence[str] | None = None, *,
                  trigger: str = "manual", force: bool = False, operation_id: int | None = None,
                  progress: Any = None) -> JobResult:
        require(actor, Permission.BACKUP_RUN)
        selected = self._select(kind, target_ids)
        if not selected:
            raise ValidationError("no backup targets are configured for this kind of backup")
        ttl = self._lock_ttl()
        owner = await self.locks.acquire(LOCK_NAME, ttl)       # raises Busy if another job runs
        started = self.clock()
        job_id = 0
        op_id = operation_id or 0
        try:
            async with self._heartbeat(owner, ttl) as lost:
                try:
                    if operation_id is None:
                        op_id = await self.db.execute(
                            "INSERT INTO operations(kind,target,status,requested_by,role,started_at,heartbeat_at,requested_state) "
                            "VALUES ('backup',?,'running',?,?,?,?,?)",
                            (",".join(t.id for t in selected)[:300], actor.user_id, actor.role.value, started, started, f"{kind}/{trigger}"))
                    job_id = await self.db.execute(
                        "INSERT INTO backup_jobs(operation_id,kind,trigger,requested_by,status,started_at) VALUES (?,?,?,?,'running',?)",
                        (op_id, kind, trigger, actor.user_id, started))
                    ev(log, "backup.job.start", job_id=job_id, kind=kind, trigger=trigger, targets=[t.id for t in selected])
                    results: list[TargetResult] = []
                    for t in selected:
                        await self._refresh_or_raise(owner, ttl)
                        if progress is not None:
                            with contextlib.suppress(Exception):
                                await progress(f"{t.id}: running")
                        results.append(await self._run_target(job_id, t, trigger, force, owner, ttl))
                        if progress is not None:
                            with contextlib.suppress(Exception):
                                await progress(f"{t.id}: {results[-1].status}")
                    await self._refresh_or_raise(owner, ttl)
                    return await self._finish(actor, job_id, op_id, kind, trigger, started, results)
                except asyncio.CancelledError:
                    if lost.is_set():
                        await self._mark(job_id, op_id, "failed", "backup lock lost; job aborted (fencing)")
                        raise _LockLost("backup lock lost during the job; aborted instead of racing another job") from None
                    await self._mark(job_id, op_id, "cancelled", "cancelled (shutdown or user request)")
                    raise
                except BaseException as e:
                    if job_id:
                        await self._mark(job_id, op_id, "failed", safe_exc(e))
                    raise
        finally:
            await self.locks.release(LOCK_NAME, owner)

    async def _mark(self, job_id: int, op_id: int, status: str, summary: str) -> None:
        now = self.clock()
        if job_id:
            await self.db.execute("UPDATE backup_jobs SET status=?, finished_at=?, summary=? WHERE id=?", (status, now, summary, job_id))
        if op_id:
            await self.db.execute("UPDATE operations SET status=?, finished_at=?, summary=? WHERE id=?",
                                  ("cancelled" if status == "cancelled" else "failed", now, summary, op_id))

    def _delivery_bad(self, r: TargetResult) -> bool:
        return any(v == "failed" or (v == "skipped" and dest in self.required) for dest, v in r.delivery.items())

    async def _finish(self, actor: Actor, job_id: int, op_id: int, kind: str, trigger: str, started: float,
                      results: list[TargetResult]) -> JobResult:
        ok = [r for r in results if r.status == "success"]
        bad = [r for r in results if r.status == "failed"]
        delivery_bad = [r for r in ok if self._delivery_bad(r)]
        status = "failed" if bad and not ok else "partial" if bad or delivery_bad else "success"
        summary = f"{len(ok)} ok, {len(bad)} failed, {len(results) - len(ok) - len(bad)} skipped"
        if delivery_bad:
            dests = sorted({d for r in delivery_bad for d, v in r.delivery.items()
                            if v == "failed" or (v == "skipped" and d in self.required)})
            summary += f"; delivery failed: {','.join(dests)}"
        now = self.clock()
        # Record the outcome first; audit/notify are best-effort after this and must never overwrite it.
        await self.db.execute("UPDATE backup_jobs SET status=?, finished_at=?, summary=? WHERE id=?", (status, now, summary, job_id))
        await self.db.execute("UPDATE operations SET status=?, finished_at=?, summary=?, log=? WHERE id=?",
                              (status, now, summary, json.dumps([r.__dict__ for r in results], default=str)[:20000], op_id))
        try:
            await self.audit.record(actor, "backup.run", f"{kind}", requested=trigger, result="ok" if status == "success" else "failed",
                                    duration_ms=int((now - started) * 1000), failure_reason=None if status == "success" else summary,
                                    operation_id=op_id, details={"job_id": job_id, "results": [
                                        {"target": r.target_id, "status": r.status, "size": r.size_bytes, "error": r.error,
                                         "delivery": r.delivery} for r in results]})
        except Exception as e:
            ev(log, "backup.audit.failed", level=logging.ERROR, job_id=job_id, error=safe_exc(e))
        try:
            for r in bad:
                t = self.targets[r.target_id]
                await self.events.emit("backup.failure", r.target_id, "critical" if t.critical else "error",
                                       f"Backup failed: {r.target_id}", r.error, group="backup")
            for r in ok:
                if not self._delivery_bad(r):      # a delivery failure keeps the alert open
                    await self.events.resolve("backup.failure", r.target_id, f"Backup recovered: {r.target_id}",
                                              f"{r.size_bytes / 2**20:.1f} MiB, verified")
            if trigger != "schedule" or status != "success":
                lines = [f"{'✅' if r.status == 'success' and not self._delivery_bad(r) else '⚠️' if r.status == 'success' else '⏭' if r.status == 'skipped' else '❌'} {r.target_id}"
                         f"{f' {r.size_bytes / 2**20:.1f} MiB' if r.size_bytes else ''}"
                         f"{f' — delivery: {r.delivery}' if self._delivery_bad(r) else ''}"
                         f"{f' — {r.error}' if r.error else ''}" for r in results]
                if ok or bad:
                    await self.events.emit("backup.job", str(job_id), "info" if status == "success" else "warning",
                                           f"Backup {status}: {summary}", "\n".join(lines), group="backup")
        except Exception as e:
            ev(log, "backup.notify.failed", level=logging.ERROR, job_id=job_id, error=safe_exc(e))
        return JobResult(job_id, op_id, status, tuple(results))

    # ------------------------------------------------------------------ one target
    async def _run_target(self, job_id: int, t: Target, trigger: str, force: bool,
                          owner: str = "", ttl: float = 0.0) -> TargetResult:
        t0 = time.monotonic()
        try:
            if trigger == "schedule" and not force and self.settings.min_interval_minutes > 0:
                last = await self.db.fetchone(
                    "SELECT created_at, path FROM backup_artifacts WHERE target_id=? AND status='present' AND verify_status='ok' "
                    "ORDER BY created_at DESC LIMIT 1", (t.id,))
                if last and self.clock() - last["created_at"] < self.settings.min_interval_minutes * 60 \
                        and Path(last["path"]).is_file():
                    return TargetResult(t.id, "skipped", error="backed up recently", seconds=0)
            if trigger in ("manual", "api") and not force and self.manual_max_per_hour > 0:
                row = await self.db.fetchone(
                    "SELECT COUNT(*) AS n FROM backup_artifacts a JOIN backup_jobs j ON j.id=a.job_id "
                    "WHERE a.target_id=? AND j.trigger IN ('manual','api') AND a.created_at>?", (t.id, self.clock() - 3600))
                if row and row["n"] >= self.manual_max_per_hour:
                    return TargetResult(t.id, "skipped", seconds=0,
                                        error=f"manual backup quota reached ({self.manual_max_per_hour}/hour for {t.id}); "
                                              "wait or use force")
            art = await self._create_artifact(job_id, t, owner, ttl)
            if owner:
                await self._refresh_or_raise(owner, ttl)
            deliveries = await self._deliver(art, t, owner=owner, ttl=ttl)
            return TargetResult(t.id, "success", art["id"], art["size_bytes"], seconds=time.monotonic() - t0, delivery=deliveries)
        except (asyncio.CancelledError, _LockLost):
            raise
        except Exception as e:
            ev(log, "backup.target.failed", level=logging.ERROR, target=t.id, error=safe_exc(e), error_class=str(classify(e)))
            return TargetResult(t.id, "failed", error=safe_exc(e), seconds=time.monotonic() - t0)

    async def _create_artifact(self, job_id: int, t: Target, owner: str = "", ttl: float = 0.0) -> Row:
        last = await self.db.fetchone("SELECT size_bytes FROM backup_artifacts WHERE target_id=? AND status='present' "
                                      "ORDER BY created_at DESC LIMIT 1", (t.id,))
        self.storage.check_space(self.settings.min_free_bytes, int((last["size_bytes"] if last else 0) * 1.5))
        cap = min(self.max_artifact_bytes, max(1, self.storage.free_bytes() - self.settings.min_free_bytes))
        d = self.storage.target_dir(t.id)
        stamp = datetime.fromtimestamp(self.clock(), UTC).strftime("%Y%m%dT%H%M%SZ")
        final = d / f"{t.id}-{stamp}-j{job_id}-{uuid.uuid4().hex[:8]}{t.ext}"
        partial = d / (final.name + ".partial")
        dumper = self.dumpers[t.type]
        aid: int | None = None
        published = False
        try:
            res = None
            for attempt in range(1, self.settings.dump_attempts + 1):
                if owner:
                    await self._refresh_or_raise(owner, ttl)
                partial.unlink(missing_ok=True)
                try:
                    res = await self._call_dumper(dumper, t, partial, cap)
                    break
                except (asyncio.CancelledError, _LockLost):
                    raise
                except Exception as e:
                    if attempt >= self.settings.dump_attempts or classify(e) is not ErrorClass.TRANSIENT:
                        raise
                    ev(log, "backup.dump.retry", level=logging.WARNING, target=t.id, attempt=attempt, error=safe_exc(e))
                    await self.sleep(self.backoff_base * 2 ** (attempt - 1))
            assert res is not None
            if partial.stat().st_size > cap:
                raise BackupError(f"artifact exceeds the size cap ({cap // 2**20} MiB); refusing to publish")
            os.chmod(partial, 0o600)
            self.storage.fsync_file(partial)
            if owner:
                await self._refresh_or_raise(owner, ttl)
            digest = await asyncio.to_thread(verifier.sha256_file, partial)
            detail = await verifier.verify_file(partial, t.type, digest, timeout=self.verify_timeout,
                                                max_decompressed_bytes=self.max_artifact_bytes)
            size = partial.stat().st_size
            created = self.clock()
            manifest = {
                "manifest_version": 1, "artifact": final.name, "target": t.id, "type": t.type, "kind": t.kind,
                "created_at": _iso(created), "size_bytes": size, "sha256": digest,
                "compression": "none" if t.type == "postgres" else "gzip", "encrypted": False,
                "consistency": res.consistency, "tool": res.tool, "host": socket.gethostname(), "job_id": job_id,
                "verification": detail,
                "restore": f"see docs/BACKUP.md; verify with: echo '{digest}  {final.name}' | sha256sum -c",
            }
            mtmp = final.with_name(final.name + ".manifest.json.partial")
            fd = os.open(mtmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(manifest, indent=2))
            self.storage.fsync_file(mtmp)
            # Pending row BEFORE the rename closes the publish/DB-insert orphan gap.
            aid = await self.db.execute(
                "INSERT INTO backup_artifacts(job_id,target_id,path,size_bytes,sha256,created_at,consistency,tool,"
                "status,verify_status,manifest) VALUES (?,?,?,?,?,?,?,?,'missing','unverified',?)",
                (job_id, t.id, str(final), size, digest, created, res.consistency, res.tool, json.dumps(manifest)))
            if owner:
                await self._refresh_or_raise(owner, ttl)
            partial.replace(final)                                              # atomic publish
            published = True
            mtmp.replace(final.with_name(final.name + ".manifest.json"))
            os.chmod(final, 0o600)
            os.chmod(final.with_name(final.name + ".manifest.json"), 0o600)
            self.storage.fsync_dir(d)
            await self.db.execute(
                "UPDATE backup_artifacts SET status='present', verify_status='ok', verified_at=? WHERE id=?",
                (created, aid))
        except BaseException:
            partial.unlink(missing_ok=True)
            for extra in d.glob(final.name + ".manifest.json.partial"):
                extra.unlink(missing_ok=True)
            if aid is not None and not published:
                with contextlib.suppress(Exception):
                    await self.db.execute("DELETE FROM backup_artifacts WHERE id=? AND verify_status='unverified'", (aid,))
            # If published but a later step failed, the pending row + file are reconciled by recover().
            raise
        ev(log, "backup.artifact", target=t.id, artifact_id=aid, size=size, sha256=digest[:12])
        row = await self.db.fetchone("SELECT * FROM backup_artifacts WHERE id=?", (aid,))
        assert row is not None
        return row

    async def _call_dumper(self, dumper: Dumper, t: Target, partial: Path, cap: int) -> Any:
        """Pass size/space caps to dumpers that accept them; legacy fakes keep the old signature."""
        kwargs: dict[str, Any] = {}
        try:
            params: dict[str, inspect.Parameter] = dict(inspect.signature(dumper.dump).parameters)
        except (TypeError, ValueError):
            params = {}
        if "max_bytes" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["max_bytes"] = cap
        if "min_free_bytes" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["min_free_bytes"] = self.settings.min_free_bytes
        return await dumper.dump(t, partial, float(self.settings.job_timeout_seconds), **kwargs)

    # ------------------------------------------------------------------ delivery (never deletes anything)
    async def _deliver(self, art: Row, t: Target, *, channels: Sequence[DeliveryChannel] | None = None,
                       owner: str = "", ttl: float = 0.0) -> dict[str, str]:
        out: dict[str, str] = {}
        use = list(channels) if channels is not None else list(self.channels)
        for dest in sorted(self.required - {c.name for c in self.channels}):
            await self._record_delivery(art["id"], dest, "skipped", 0, "required destination is not configured")
            out[dest] = "skipped"
            await self._emit_best_effort("backup.delivery", f"{t.id}:{dest}", "warning",
                                         f"Not delivered to {dest}: {t.id}",
                                         "required destination is not a configured channel")
        for ch in use:
            if owner:
                await self._refresh_or_raise(owner, ttl)
            reason = ch.accepts(art["size_bytes"])
            if reason:
                await self._record_delivery(art["id"], ch.name, "skipped", 0, reason)
                out[ch.name] = "skipped"
                if ch.name in self.required:
                    await self._emit_best_effort("backup.delivery", f"{t.id}:{ch.name}", "warning",
                                                 f"Not delivered to {ch.name}: {t.id}", reason)
                continue
            if not Path(art["path"]).is_file():
                await self._record_delivery(art["id"], ch.name, "failed", 0, "local artifact file is missing")
                out[ch.name] = "failed"
                continue
            already = await self._already_delivered(art["id"], ch)
            attempts = 0
            last_err = ""
            status = "failed"
            ref = ""
            verified = 0
            for attempt in range(1, 4):
                attempts = attempt
                if owner:
                    await self._refresh_or_raise(owner, ttl)
                try:
                    rec = await self._call_channel(ch, art, t, already)
                    status, ref, verified, last_err = "delivered", rec.remote_ref, int(rec.verified), ""
                    break
                except (asyncio.CancelledError, _LockLost):
                    raise
                except Exception as e:
                    last_err = safe_exc(e)
                    delivered = getattr(e, "delivered", None)
                    if isinstance(delivered, dict) and delivered:
                        ref = ",".join(str(v) for v in delivered.values())
                        already = {int(k): str(v) for k, v in delivered.items()}
                    if classify(e) not in (ErrorClass.TRANSIENT, ErrorClass.RATE_LIMIT) or attempt == 3:
                        break
                    await self.sleep(min(max(e.retry_after, 1.0), 120.0) if isinstance(e, RateLimited)
                                     else self.backoff_base * 2 ** (attempt - 1))
            await self._record_delivery(art["id"], ch.name, status, attempts, last_err, ref, verified)
            out[ch.name] = status
            if status == "failed":
                ev(log, "backup.delivery.failed", level=logging.WARNING, target=t.id, channel=ch.name, error=last_err)
                await self._emit_best_effort("backup.delivery", f"{t.id}:{ch.name}", "warning",
                                             f"Delivery to {ch.name} failed: {t.id}",
                                             f"{last_err}\nThe local copy is kept and redelivery will retry.")
            else:
                with contextlib.suppress(Exception):
                    await self.events.resolve("backup.delivery", f"{t.id}:{ch.name}",
                                              f"Delivered to {ch.name}: {t.id}", "verified copy confirmed")
        return out

    async def _already_delivered(self, artifact_id: int, ch: DeliveryChannel) -> dict[int, str]:
        """Per-chat refs persisted from an earlier partial delivery (restart-safe idempotency)."""
        row = await self.db.fetchone(
            "SELECT remote_ref FROM backup_deliveries WHERE artifact_id=? AND destination=?", (artifact_id, ch.name))
        out: dict[int, str] = {}
        if row and row["remote_ref"]:
            for part in str(row["remote_ref"]).split(","):
                chat, _, _msg = part.partition(":")
                if chat.lstrip("-").isdigit():
                    out[int(chat)] = part
        return out

    async def _call_channel(self, ch: DeliveryChannel, art: Row, t: Target, already: dict[int, str]) -> Any:
        kwargs: dict[str, Any] = {}
        try:
            params: dict[str, inspect.Parameter] = dict(inspect.signature(ch.deliver).parameters)
        except (TypeError, ValueError):
            params = {}
        if already and ("already_delivered" in params
                        or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())):
            kwargs["already_delivered"] = already
        return await ch.deliver(Path(art["path"]), key=f"{t.id}/{Path(art['path']).name}", sha256=art["sha256"],
                                size=art["size_bytes"],
                                caption=f"{t.id} • {_iso(art['created_at'])} • sha256 {art['sha256'][:12]}", **kwargs)

    async def _emit_best_effort(self, category: str, key: str, severity: str, title: str, body: str) -> None:
        with contextlib.suppress(Exception):
            await self.events.emit(category, key, severity, title, body, group="backup")

    async def _record_delivery(self, artifact_id: int, dest: str, status: str, attempts: int, err: str, ref: str = "",
                               verified: int = 0) -> None:
        await self.db.execute(
            "INSERT INTO backup_deliveries(artifact_id,destination,status,attempts,last_error,remote_ref,verified,delivered_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(artifact_id,destination) DO UPDATE SET status=excluded.status, "
            "attempts=backup_deliveries.attempts+excluded.attempts, last_error=excluded.last_error, "
            "remote_ref=CASE WHEN excluded.remote_ref IS NOT NULL AND excluded.remote_ref!='' "
            "THEN excluded.remote_ref ELSE backup_deliveries.remote_ref END, "
            "verified=excluded.verified, delivered_at=excluded.delivered_at",
            (artifact_id, dest, status, attempts, err or None, ref or None, verified, self.clock() if status == "delivered" else None))

    async def redeliver_failed(self, actor: Actor | None = None, *, limit: int = 50,
                               max_age_days: float = 30.0) -> dict[str, int]:
        """Sweep: retry delivery for present, verified artifacts a configured channel has not confirmed.

        Bootstrap schedules this; without it an artifact that missed its off-host copy during an outage would
        never get one and retention would eventually delete the only copy. Returns counts; `failed` > 0 means
        some artifacts still lack a confirmed copy.
        """
        actor = actor or Actor.system("redelivery")
        require(actor, Permission.BACKUP_RUN)
        counts = {"considered": 0, "delivered": 0, "failed": 0, "skipped": 0}
        if not self.channels:
            return counts
        ttl = self._lock_ttl()
        owner = await self.locks.acquire(LOCK_NAME, ttl)       # Busy if a backup/retention is running
        try:
            async with self._heartbeat(owner, ttl) as lost:
                try:
                    # Only artifacts some configured channel has not confirmed (SQL-side, so a long run of
                    # already-delivered newest artifacts cannot starve older failures out of the sweep).
                    lacking = " OR ".join(
                        "NOT EXISTS (SELECT 1 FROM backup_deliveries d WHERE d.artifact_id=backup_artifacts.id "
                        "AND d.destination=? AND d.status='delivered' AND d.verified=1)" for _ in self.channels)
                    rows = await self.db.fetchall(
                        "SELECT * FROM backup_artifacts WHERE status='present' AND verify_status='ok' AND created_at>? "
                        f"AND ({lacking}) ORDER BY created_at DESC LIMIT ?",  # nosec B608 - fixed fragment, values are ? params
                        (self.clock() - max_age_days * 86400, *[c.name for c in self.channels], max(1, limit)))
                    for art in rows:
                        if counts["considered"] >= limit:
                            break
                        t = self.targets.get(art["target_id"])
                        if t is None:
                            continue
                        need: list[DeliveryChannel] = []
                        for ch in self.channels:
                            d = await self.db.fetchone(
                                "SELECT status, verified FROM backup_deliveries WHERE artifact_id=? AND destination=?",
                                (art["id"], ch.name))
                            if not d or d["status"] != "delivered" or not d["verified"]:
                                need.append(ch)
                        if not need:
                            continue
                        counts["considered"] += 1
                        if not Path(art["path"]).is_file():
                            await self.db.execute(
                                "UPDATE backup_artifacts SET status='missing' WHERE id=? AND status='present'", (art["id"],))
                            counts["failed"] += 1
                            continue
                        await self._refresh_or_raise(owner, ttl)
                        out = await self._deliver(art, t, channels=need, owner=owner, ttl=ttl)
                        if all(v == "delivered" for v in out.values()):
                            counts["delivered"] += 1
                        elif any(v == "failed" for v in out.values()):
                            counts["failed"] += 1
                        else:
                            counts["skipped"] += 1
                except asyncio.CancelledError:
                    if lost.is_set():
                        raise _LockLost("backup lock lost during redelivery; aborted") from None
                    raise
        finally:
            await self.locks.release(LOCK_NAME, owner)
        with contextlib.suppress(Exception):
            await self.audit.record(actor, "backup.redeliver", "all",
                                    result="ok" if counts["failed"] == 0 else "failed", details=dict(counts))
        ev(log, "backup.redeliver", **counts)
        return counts

    # ================================================================== verification
    async def verify_artifact(self, actor: Actor, artifact_id: int) -> tuple[bool, str]:
        require(actor, Permission.BACKUP_VERIFY)
        art = await self._artifact(artifact_id)
        if art["status"] == "deleted":
            return False, "artifact was deleted by retention; verification does not resurrect it"
        t = self.targets.get(art["target_id"])
        ttype = t.type if t else _manifest_type(art)
        try:
            detail = await verifier.verify_file(Path(art["path"]), ttype, art["sha256"],
                                                timeout=self.verify_timeout,
                                                max_decompressed_bytes=self.max_artifact_bytes)
            ok = True
        except BackupIntegrityError as e:
            detail, ok = str(e), False
        now = self.clock()
        missing = not Path(art["path"]).exists()
        changed = await self.db.execute_rowcount(
            "UPDATE backup_artifacts SET verify_status=?, verified_at=?, status=? WHERE id=? AND status!='deleted'",
            ("ok" if ok else "failed", now, "present" if ok else ("missing" if missing else "corrupt"), artifact_id))
        if not changed:
            return False, "artifact was deleted by retention; verification does not resurrect it"
        with contextlib.suppress(Exception):
            await self.audit.record(actor, "backup.verify", art["target_id"], requested=f"artifact {artifact_id}",
                                    result="ok" if ok else "failed", failure_reason=None if ok else detail)
        if not ok:
            await self._emit_best_effort("backup.verification", f"{art['target_id']}:{artifact_id}", "critical",
                                         f"Backup verification FAILED: {art['target_id']}", detail)
        return ok, detail

    async def verify_latest(self, actor: Actor) -> dict[str, tuple[bool, str]]:
        out: dict[str, tuple[bool, str]] = {}
        for tid in self.targets:
            row = await self.db.fetchone("SELECT id FROM backup_artifacts WHERE target_id=? AND status='present' "
                                         "ORDER BY created_at DESC LIMIT 1", (tid,))
            if row:
                out[tid] = await self.verify_artifact(actor, row["id"])
        return out

    # ================================================================== retention (the ONLY deleter)
    async def apply_retention(self, actor: Actor, *, dry_run: bool = False) -> list[dict[str, Any]]:
        require(actor, Permission.BACKUP_CONFIG)
        if dry_run:
            return await self._retention(actor, dry_run=True)
        ttl = max(300.0, self._lock_ttl())
        owner = await self.locks.acquire(LOCK_NAME, ttl)       # never delete under a running backup/delivery
        try:
            async with self._heartbeat(owner, ttl) as lost:
                try:
                    return await self._retention(actor, dry_run=False)
                except asyncio.CancelledError:
                    if lost.is_set():
                        raise _LockLost("backup lock lost during retention; aborted") from None
                    raise
        finally:
            await self.locks.release(LOCK_NAME, owner)

    async def _retention(self, actor: Actor, *, dry_run: bool) -> list[dict[str, Any]]:
        now = self.clock()
        keep_last = max(1, self.settings.keep_last)
        cutoff = now - max(0, self.settings.keep_days) * 86400
        decisions: list[dict[str, Any]] = []
        target_ids = {r["target_id"] for r in await self.db.fetchall("SELECT DISTINCT target_id FROM backup_artifacts")}
        for tid in sorted(target_ids):
            present = await self.db.fetchall(
                "SELECT * FROM backup_artifacts WHERE target_id=? AND status IN ('present','corrupt','missing') "
                "ORDER BY created_at DESC", (tid,))
            real = [a for a in present if Path(a["path"]).is_file() and not Path(a["path"]).is_symlink()]
            protected = {a["id"] for a in real[:keep_last]}                       # newest N real copies
            protected |= {a["id"] for a in [x for x in real if x["verify_status"] == "ok"][:keep_last]}
            for a in present:
                if a["id"] in protected or a["pinned"] or a["created_at"] >= cutoff:
                    continue
                missing_req = []
                for dest in sorted(self.required):
                    d = await self.db.fetchone(
                        "SELECT status, verified FROM backup_deliveries WHERE artifact_id=? AND destination=?",
                        (a["id"], dest))
                    if not d or d["status"] != "delivered" or not d["verified"]:
                        missing_req.append(dest)
                if missing_req:
                    decisions.append({"artifact": a["id"], "target": tid, "action": "keep",
                                      "reason": f"not confirmed at required destination(s): {','.join(missing_req)}"})
                    continue
                decisions.append({"artifact": a["id"], "target": tid, "action": "delete",
                                  "reason": f"older than {self.settings.keep_days} days and newer verified copies exist"})
                if dry_run:
                    continue
                # Claim first: only delete files for an artifact we atomically won against a concurrent pin.
                claimed = await self.db.execute_rowcount(
                    "UPDATE backup_artifacts SET status='deleted', deleted_at=?, delete_reason='retention' "
                    "WHERE id=? AND pinned=0 AND status IN ('present','corrupt','missing')", (now, a["id"]))
                if not claimed:
                    decisions[-1].update(action="keep", reason="pinned or already deleted (claim lost)")
                    continue
                try:
                    self.storage.delete_artifact_files(Path(a["path"]))
                except OSError as e:
                    decisions[-1].update(action="error", reason=safe_exc(e))
                    if Path(a["path"]).exists():
                        # File survived: hand the claim back so the row matches reality.
                        await self.db.execute(
                            "UPDATE backup_artifacts SET status=?, deleted_at=NULL, delete_reason=NULL "
                            "WHERE id=? AND status='deleted' AND delete_reason='retention'", (a["status"], a["id"]))
                    continue
        if not dry_run:
            await self.prune_orphans()
            if any(d["action"] == "delete" for d in decisions):
                with contextlib.suppress(Exception):
                    await self.audit.record(actor, "backup.retention", "all", result="ok",
                                            details={"deleted": [d["artifact"] for d in decisions if d["action"] == "delete"]})
        return decisions

    async def pin(self, artifact_id: int, pinned: bool = True) -> bool:
        """Pin/unpin; returns False when the artifact is gone/deleted (pinning must not resurrect it)."""
        n = await self.db.execute_rowcount(
            "UPDATE backup_artifacts SET pinned=? WHERE id=? AND status!='deleted'", (int(pinned), artifact_id))
        return n == 1

    # ================================================================== restore planning & isolated tests
    async def _artifact(self, artifact_id: int) -> Row:
        row = await self.db.fetchone("SELECT * FROM backup_artifacts WHERE id=?", (artifact_id,))
        if not row:
            raise NotFound(f"artifact {artifact_id} not found")
        return row

    async def restore_plan(self, actor: Actor, artifact_id: int) -> RestorePlan:
        """Integrity check + exact manual procedure. This engine never writes to production data.

        Every interpolated value is shlex-quoted: the plan is meant to be pasted into a shell.
        """
        require(actor, Permission.BACKUP_RESTORE_PLAN)
        art = await self._artifact(artifact_id)
        t = self.targets.get(art["target_id"])
        if not t:
            raise NotFound(f"target {art['target_id']} is no longer configured")
        try:
            detail = await verifier.verify_file(Path(art["path"]), t.type, art["sha256"],
                                                timeout=self.verify_timeout,
                                                max_decompressed_bytes=self.max_artifact_bytes)
            ok = True
        except BackupIntegrityError as e:
            detail, ok = str(e), False
        q = shlex.quote
        f, p = art["path"], t.params
        steps: list[str] = []
        if t.dependents:
            steps.append(f"Stop the applications that use this data: docker stop {' '.join(q(d) for d in t.dependents)}")
        steps.append(f"Verify the file: sha256sum {q(f)}   (expected {art['sha256']})")
        if t.type in ("mariadb", "mysql"):
            restore_db = f"{p['database']}_restore"
            steps += [f"Create an EMPTY database for the restore: mariadb -h {q(str(p['host']))} -u {q(str(p['user']))} -p "
                      f"-e {q('CREATE DATABASE ' + restore_db)}",
                      f"Load the dump: gunzip -c {q(f)} | mariadb -h {q(str(p['host']))} -u {q(str(p['user']))} -p {q(restore_db)}",
                      f"Check the data, then switch the application to {restore_db} (or drop the old database and rename) once you are sure."]
        elif t.type == "postgres":
            restore_db = f"{p['database']}_restore"
            steps += [f"Create an empty database: createdb -h {q(str(p['host']))} -U {q(str(p['user']))} {q(restore_db)}",
                      f"Restore: pg_restore -h {q(str(p['host']))} -U {q(str(p['user']))} -d {q(restore_db)} --no-owner {q(f)}",
                      "Check the data, then switch the application over."]
        elif t.type == "sqlite":
            steps += [f"Decompress to a NEW file: gunzip -c {q(f)} > /tmp/restored.sqlite3",
                      "Check it: sqlite3 /tmp/restored.sqlite3 'PRAGMA integrity_check;'",
                      f"With the application stopped, keep the current file as {q(str(p['path']) + '.bad')} and copy the "
                      f"restored file into place ({q(str(p['path']))}); fix ownership."]
        else:
            steps += [f"Extract into a staging directory first: mkdir /tmp/restore && tar -xzf {q(f)} -C /tmp/restore",
                      "Compare, then copy the needed files back with the application stopped."]
        steps.append("Start the application and check it works. Record what you did.")
        warnings = ["This bot never restores into production by itself. Production restore is a deliberate manual action.",
                    f"Consistency of this backup: {art['consistency']}."]
        if not ok:
            warnings.insert(0, f"INTEGRITY CHECK FAILED: {detail}. Do not restore from this artifact; use an older one.")
        with contextlib.suppress(Exception):
            await self.audit.record(actor, "backup.restore_plan", art["target_id"], requested=f"artifact {artifact_id}",
                                    result="ok" if ok else "failed", failure_reason=None if ok else detail)
        return RestorePlan(artifact_id, t.id, ok, detail, tuple(steps), tuple(warnings))

    async def restore_test(self, actor: Actor, artifact_id: int) -> RestoreTestResult:
        """Restore into a throw-away directory and check the result. Never touches production data."""
        require(actor, Permission.BACKUP_VERIFY)
        art = await self._artifact(artifact_id)
        if art["status"] == "deleted":
            return RestoreTestResult(artifact_id, "structural", False, "artifact was deleted by retention")
        t = self.targets.get(art["target_id"])
        ttype = t.type if t else _manifest_type(art)
        path = Path(art["path"])
        level = "full" if ttype in ("sqlite", "files") else "structural"
        try:
            detail = await verifier.verify_file(path, ttype, art["sha256"], timeout=self.verify_timeout,
                                                max_decompressed_bytes=self.max_artifact_bytes)
            if level == "full":
                with tempfile.TemporaryDirectory(prefix="restore-test-", dir=self.storage.root) as td:
                    out = await asyncio.to_thread(verifier.restore_into, path, ttype, Path(td) / "r",
                                                  max_decompressed_bytes=self.max_artifact_bytes)
                    detail += f"; restored to a temporary location ({Path(out).name}) and removed it"
            ok = True
        except (BackupIntegrityError, BackupError, OSError, sqlite3.Error) as e:
            ok, detail = False, safe_exc(e)
        with contextlib.suppress(Exception):
            await self.audit.record(actor, "backup.restore_test", art["target_id"],
                                    requested=f"artifact {artifact_id} ({level})",
                                    result="ok" if ok else "failed", failure_reason=None if ok else detail)
        if not ok:
            await self._emit_best_effort("backup.verification", f"{art['target_id']}:{artifact_id}", "critical",
                                         f"Restore test FAILED: {art['target_id']}", detail)
        return RestoreTestResult(artifact_id, level, ok, detail)

    # ================================================================== read models for the UI
    async def list_jobs(self, limit: int = 10, offset: int = 0, status: str | None = None) -> list[Row]:
        limit, offset = min(max(1, limit), 500), max(0, offset)
        if status:
            return await self.db.fetchall("SELECT * FROM backup_jobs WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", (status, limit, offset))
        return await self.db.fetchall("SELECT * FROM backup_jobs ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))

    async def list_artifacts(self, target_id: str | None = None, limit: int = 10, offset: int = 0) -> list[Row]:
        limit, offset = min(max(1, limit), 500), max(0, offset)
        sql = "SELECT * FROM backup_artifacts WHERE status != 'deleted'"
        args: list[Any] = []
        if target_id:
            sql += " AND target_id=?"
            args.append(target_id)
        return await self.db.fetchall(sql + " ORDER BY created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset))

    async def status_summary(self) -> list[dict[str, Any]]:
        out = []
        now = self.clock()
        for t in self.targets.values():
            rows = await self.db.fetchall(
                "SELECT * FROM backup_artifacts WHERE target_id=? AND status='present' ORDER BY created_at DESC", (t.id,))
            real = [r for r in rows if Path(r["path"]).is_file()]     # phantom rows do not count as backups
            last = real[0] if real else None
            deliveries = {}
            if last:
                for d in await self.db.fetchall("SELECT destination,status FROM backup_deliveries WHERE artifact_id=?", (last["id"],)):
                    deliveries[d["destination"]] = d["status"]
            out.append({"target": t.id, "type": t.type, "critical": t.critical, "enabled": t.enabled,
                        "last_artifact": last["id"] if last else None, "last_at": last["created_at"] if last else None,
                        "age_hours": round((now - last["created_at"]) / 3600, 1) if last else None,
                        "last_size": last["size_bytes"] if last else 0, "verify": last["verify_status"] if last else None,
                        "count": len(real), "total_bytes": sum(r["size_bytes"] for r in real), "deliveries": deliveries})
        return out

