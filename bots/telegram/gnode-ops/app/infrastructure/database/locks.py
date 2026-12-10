"""Named, expiring, database-backed locks (job locking) plus the single-instance file lock.

A lock row is taken atomically; it expires after `ttl` seconds so a crashed holder cannot block forever, and long
operations keep it alive with a heartbeat. Locks live in SQLite (not memory) so that the rule "one backup / one update
at a time" also holds across restarts and across components.

Heartbeat (rc1 audit finding 5): `refresh()` returning False means the lock was lost (expired and taken over, or
released) and the holder must stop touching shared state. Nobody checked that return value, so use
`hold_with_heartbeat()` / `start_heartbeat()` instead of refreshing by hand: a background task refreshes at
`ttl/3` intervals and, on loss, sets `Heartbeat.lost` and cancels the task running the guarded body, surfacing
`LockLost` (distinct from `Busy`, which means the lock was never acquired).

Instance lock: `acquire_instance_lock(data_dir)` takes an `flock` on `<data_dir>/instance.lock` and raises `Busy`
if another process (or another open in this process) already holds it. Bootstrap should acquire it before
`recover()` so a duplicate instance cannot mark the first instance's in-flight work interrupted. The lock is
released by the OS if the process dies, so there is no stale-lock cleanup.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from sqlite3 import Connection
from typing import IO

from app.core.exceptions import Busy, GnodeError
from app.infrastructure.database.db import Database


class LockLost(GnodeError):
    """The lock expired / was taken over while the holder was still working. Abort the operation."""

    code = "lock_lost"


class Heartbeat:
    """Handle for a running lock heartbeat. `lost` is set when a refresh fails; `stop()` ends the task."""

    def __init__(self, task: asyncio.Task[None], lost: asyncio.Event) -> None:
        self._task = task
        self.lost = lost

    async def stop(self) -> None:
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task


class LockManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def acquire(self, name: str, ttl: float = 300.0, owner: str | None = None) -> str:
        owner = owner or uuid.uuid4().hex

        def fn(c: Connection) -> str:
            now = time.time()
            row = c.execute("SELECT owner, expires_at FROM locks WHERE name=?", (name,)).fetchone()
            if row and row["expires_at"] > now and row["owner"] != owner:
                raise Busy(f"'{name}' is already running")
            c.execute(
                "INSERT INTO locks(name, owner, acquired_at, expires_at) VALUES (?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner, acquired_at=excluded.acquired_at, "
                "expires_at=excluded.expires_at",
                (name, owner, now, now + ttl),
            )
            return owner

        return await self.db.tx(fn)

    async def refresh(self, name: str, owner: str, ttl: float = 300.0) -> bool:
        """Extend the lock. False = lock lost. An already-expired lock is NOT resurrected even if nobody
        took it over: between expiry and refresh another holder may have run, so fencing must fail."""
        now = time.time()
        n = await self.db.execute_rowcount(
            "UPDATE locks SET expires_at=? WHERE name=? AND owner=? AND expires_at>?",
            (now + ttl, name, owner, now),
        )
        return n == 1

    async def release(self, name: str, owner: str) -> None:
        await self.db.execute("DELETE FROM locks WHERE name=? AND owner=?", (name, owner))

    async def is_locked(self, name: str) -> bool:
        row = await self.db.fetchone("SELECT 1 AS x FROM locks WHERE name=? AND expires_at>?", (name, time.time()))
        return row is not None

    async def clear_expired(self) -> int:
        return await self.db.execute_rowcount("DELETE FROM locks WHERE expires_at<=?", (time.time(),))

    # ------------------------------------------------------------------ heartbeat
    def start_heartbeat(self, name: str, owner: str, ttl: float = 300.0, interval: float | None = None,
                        on_lost: Callable[[], None] | None = None) -> Heartbeat:
        """Start refreshing `name`/`owner` in the background. On refresh failure (or refresh error) the
        returned handle's `lost` event is set and `on_lost` (if given) is called. The caller must
        `await handle.stop()` when done. Prefer `hold_with_heartbeat` unless the guarded work is not
        a single async scope."""
        lost = asyncio.Event()
        every = interval if interval is not None else max(1.0, ttl / 3)

        async def beat() -> None:
            errors = 0
            while True:
                await asyncio.sleep(every)
                try:
                    ok = await self.refresh(name, owner, ttl)
                    errors = 0
                except Exception:
                    # A transient DB error is not proof the lock was lost; one retry still lands
                    # well inside the TTL (interval defaults to ttl/3). Two in a row = treat as lost.
                    errors += 1
                    ok = errors < 2
                if not ok:
                    lost.set()
                    if on_lost is not None:
                        on_lost()
                    return

        return Heartbeat(asyncio.create_task(beat()), lost)

    @asynccontextmanager
    async def heartbeat(self, name: str, owner: str, ttl: float = 300.0,
                        interval: float | None = None) -> AsyncIterator[Heartbeat]:
        """Heartbeat for an already-acquired lock; aborts the body with `LockLost` if the lock is lost."""
        body_task = asyncio.current_task()

        def _cancel_body() -> None:
            if body_task is not None:
                body_task.cancel()

        handle = self.start_heartbeat(name, owner, ttl, interval, on_lost=_cancel_body)
        try:
            yield handle
            if handle.lost.is_set():
                raise LockLost(f"lock '{name}' was lost while the operation was running; aborting")
        except asyncio.CancelledError:
            if handle.lost.is_set():
                raise LockLost(f"lock '{name}' was lost while the operation was running; aborting") from None
            raise
        finally:
            await handle.stop()

    @asynccontextmanager
    async def hold_with_heartbeat(self, name: str, ttl: float = 300.0,
                                  interval: float | None = None) -> AsyncIterator[str]:
        """Acquire + heartbeat + release. Long operations (backup/update/scheduler jobs) should use this
        with a modest `ttl` (e.g. 300s) instead of a multi-hour fixed TTL: a crash frees the lock in
        `ttl` seconds, and a lost lock aborts the body via `LockLost` instead of running concurrently
        with the new holder."""
        owner = await self.acquire(name, ttl)
        try:
            async with self.heartbeat(name, owner, ttl, interval):
                yield owner
        finally:
            with suppress(Exception):
                await self.release(name, owner)

    @asynccontextmanager
    async def hold(self, name: str, ttl: float = 300.0, *, heartbeat: bool = False,
                   interval: float | None = None) -> AsyncIterator[str]:
        if heartbeat:
            async with self.hold_with_heartbeat(name, ttl, interval) as owner:
                yield owner
            return
        owner = await self.acquire(name, ttl)
        try:
            yield owner
        finally:
            await self.release(name, owner)

    async def acquire_instance_lock(self) -> InstanceLock:
        """Single-instance lock for this database's data directory (see module docstring)."""
        return await acquire_instance_lock(self.db.path.parent)


class InstanceLock:
    """A held `flock`. Keep the object alive for the process lifetime; `release()` (or process exit) frees it."""

    def __init__(self, fh: IO[str], path: Path) -> None:
        self._fh: IO[str] | None = fh
        self.path = path

    async def release(self) -> None:
        if self._fh is not None:
            fh, self._fh = self._fh, None
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

    async def __aenter__(self) -> InstanceLock:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.release()


async def acquire_instance_lock(data_dir: Path | str) -> InstanceLock:
    """Take the single-instance lock in `data_dir` (a database file path is also accepted; its parent is used).

    Raises `Busy` if another instance holds it. Call before any startup recovery that mutates state.
    The lock file is deliberately never unlinked (unlinking would let a third process lock a fresh inode
    while the holder still holds the old one)."""
    directory = Path(data_dir)
    if directory.suffix in (".db", ".sqlite", ".sqlite3"):
        directory = directory.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "instance.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")  # kept open for the lock's lifetime
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        fh.close()
        raise Busy(f"another gnode-ops instance is already running (lock: {path})") from e
    with suppress(OSError):
        path.chmod(0o600)
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return InstanceLock(fh, path)
