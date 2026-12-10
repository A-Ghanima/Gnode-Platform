"""SQLite access.

Design (see docs/ARCHITECTURE.md, ADR-2):

* One connection, owned by one dedicated worker thread. Every call is `await db.run(fn)`; the event loop never blocks
  on SQLite and the connection is never used from two threads.
* WAL, foreign keys, busy timeout, `synchronous=FULL`. FULL (not NORMAL) fsyncs the WAL on every commit: this bot's
  write volume is tiny (a handful of rows per operation), so the cost is negligible, and in exchange a power loss
  cannot silently drop the last committed transaction (confirmations, lock rows, audit events) while keeping earlier
  ones. Revisit only if a future high-write feature profiles badly.
* Versioned, checksummed migrations (`NNNN_name.sql`), applied in a single transaction each. A migration whose recorded
  checksum no longer matches its file aborts start-up. A consistent, uniquely-named copy of an existing database is
  taken before pending migrations run (including a database that has tables/data but an empty `schema_migrations`),
  and snapshots are pruned to the newest `SNAPSHOT_KEEP`.
* `integrity_check` + `foreign_key_check` at start (the database is small; a full check is cheap and catches what
  `quick_check` misses); corruption raises `DatabaseCorrupt` (no silent auto-repair, no silent data loss).
* Permissions: the data directory is 0700 and the database / WAL / SHM / snapshot files are 0600 — the DB holds
  confirmation tokens and audit text, so default-umask world-readable files are not acceptable.
* Cancellation: cancelling the awaiting task does NOT cancel SQL already queued/running on the database thread
  (SQLite calls cannot be interrupted safely from here). `run()` therefore waits for the statement to finish before
  re-raising `CancelledError`, so a caller never proceeds (e.g. to `close()`) while its write is still in flight,
  and never observes a half-applied transaction. The write may still have committed despite the cancellation.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar

from app.core.exceptions import DatabaseCorrupt, DatabaseError
from app.core.redaction import ev

log = logging.getLogger("db")
T = TypeVar("T")
MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
SNAPSHOT_KEEP = 5

Row = dict[str, Any]


def _dict_factory(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> Row:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: Path | str, migrations_dir: Path | None = None, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path)
        self.migrations_dir = migrations_dir or MIGRATIONS_DIR
        self.busy_timeout_ms = busy_timeout_ms
        self._executor: ThreadPoolExecutor | None = None
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._executor is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._secure_dir(self.path.parent)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        try:
            await self._raw(self._open)
            await self._raw(self._check_integrity)
            await self._raw(self._migrate)
            await self._raw(self._secure_files)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._executor is None:
            return
        executor, self._executor = self._executor, None
        try:
            # _raw needs self._executor; run the close on the same single thread directly.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(executor, self._close_conn)
        finally:
            executor.shutdown(wait=True)

    async def _submit(self, fn: Callable[[], T]) -> T:
        if self._executor is None:
            raise DatabaseError("database is not started")
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._executor, fn)
        cancelled = False
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled = True       # keep waiting: the SQL still runs to completion (see module docstring)
            except BaseException:
                break                  # the function's own exception; handled by future.result() below
        if cancelled:
            with suppress(BaseException):
                future.result()
            raise asyncio.CancelledError
        return future.result()

    async def _raw(self, fn: Callable[[], T]) -> T:
        """Run a no-argument function on the database thread (used before the connection exists)."""
        return await self._submit(fn)

    def _open(self) -> None:
        # Create the file 0600 from the start rather than chmod-ing after SQLite creates it world-readable.
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=True)
        conn.row_factory = _dict_factory
        try:
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.DatabaseError as e:
            conn.close()
            raise DatabaseCorrupt(
                f"{self.path} is not a usable SQLite database ({e}). Do NOT delete it: restore the latest "
                f"'gnode-ops-db' backup artifact (see docs/BACKUP.md, 'Recovering the bot database')."
            ) from e
        self._conn = conn
        self._secure_files()

    def _reset_conn(self) -> None:
        """Drop and reopen the connection. Used when a COMMIT/ROLLBACK failure leaves it wedged in a
        transaction; without this every later BEGIN fails until process restart."""
        if self._conn is not None:
            with suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None
        self._open()

    @staticmethod
    def _secure_dir(directory: Path) -> None:
        # The data directory holds tokens/audit text. Do not chmod obviously-shared locations if an
        # operator pointed the DB straight at $HOME or /.
        with suppress(OSError):
            if directory.resolve() not in (Path.home().resolve(), Path("/")):
                directory.chmod(0o700)

    def _secure_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            with suppress(OSError):
                Path(f"{self.path}{suffix}").chmod(0o600)

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None
            self._secure_files()

    def _check_integrity(self) -> None:
        conn = self._require()
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.DatabaseError as e:
            raise DatabaseCorrupt(
                f"{self.path} is not a usable SQLite database ({e}). Do NOT delete it: restore the latest "
                f"'gnode-ops-db' backup artifact (see docs/BACKUP.md, 'Recovering the bot database')."
            ) from e
        result = [next(iter(r.values())) for r in rows]
        if result != ["ok"]:
            raise DatabaseCorrupt(
                f"integrity_check failed for {self.path}: {result[:3]}. Restore the latest 'gnode-ops-db' backup "
                f"(docs/BACKUP.md) instead of deleting this file."
            )
        if fk_rows:
            raise DatabaseCorrupt(
                f"foreign_key_check failed for {self.path}: {len(fk_rows)} violation(s), first {fk_rows[0]}. "
                f"Restore the latest 'gnode-ops-db' backup (docs/BACKUP.md) instead of deleting this file."
            )

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DatabaseError("database is not open")
        return self._conn

    # ------------------------------------------------------------------ access
    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn(conn)` on the database thread. See the module docstring for cancellation semantics."""
        def call() -> T:
            return fn(self._require())

        return await self._submit(call)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run one write statement (autocommit). Returns lastrowid."""
        def fn(c: sqlite3.Connection) -> int:
            cur = c.execute(sql, params)
            return int(cur.lastrowid or 0)
        return await self.run(fn)

    async def execute_rowcount(self, sql: str, params: Sequence[Any] = ()) -> int:
        def fn(c: sqlite3.Connection) -> int:
            return c.execute(sql, params).rowcount
        return await self.run(fn)

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        def fn(c: sqlite3.Connection) -> list[Row]:
            return list(c.execute(sql, params).fetchall())
        return await self.run(fn)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Row | None:
        def fn(c: sqlite3.Connection) -> Row | None:
            return c.execute(sql, params).fetchone()  # type: ignore[no-any-return]
        return await self.run(fn)

    async def tx(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn(conn)` inside BEGIN IMMEDIATE ... COMMIT; roll back on any exception.

        A COMMIT failure (e.g. deferred FK violation, disk full) also rolls back, and if the connection is
        still in a transaction afterwards it is reset (closed and reopened) so it cannot stay wedged."""
        def wrapped(c: sqlite3.Connection) -> T:
            c.execute("BEGIN IMMEDIATE")
            try:
                out = fn(c)
            except BaseException:
                self._rollback_or_reset(c)
                raise
            try:
                c.execute("COMMIT")
            except BaseException:
                self._rollback_or_reset(c)
                raise
            return out
        return await self.run(wrapped)

    def _rollback_or_reset(self, c: sqlite3.Connection) -> None:
        try:
            if c.in_transaction:
                c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if c.in_transaction:
            ev(log, "db.connection_reset", logging.WARNING, reason="transaction still open after rollback")
            self._reset_conn()

    async def executemany_tx(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        data = list(rows)

        def fn(c: sqlite3.Connection) -> None:
            c.executemany(sql, data)
        await self.tx(fn)

    # ------------------------------------------------------------------ migrations
    def _migration_files(self) -> list[tuple[int, str, Path]]:
        out: list[tuple[int, str, Path]] = []
        for p in sorted(self.migrations_dir.glob("*.sql")):
            m = _MIGRATION_RE.match(p.name)
            if not m:
                raise DatabaseError(f"bad migration file name: {p.name} (expected NNNN_name.sql)")
            out.append((int(m.group(1)), m.group(2), p))
        versions = [v for v, _, _ in out]
        if len(set(versions)) != len(versions):
            raise DatabaseError("duplicate migration version numbers")
        return out

    def _migrate(self) -> None:
        conn = self._require()
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at REAL NOT NULL)"
        )
        applied = {r["version"]: r for r in conn.execute("SELECT * FROM schema_migrations").fetchall()}
        files = self._migration_files()
        for version, _name, path in files:
            if version in applied:
                sql = path.read_text(encoding="utf-8")
                if applied[version]["checksum"] != sha256_text(sql):
                    raise DatabaseError(
                        f"migration {path.name} was modified after it was applied (checksum mismatch). "
                        f"Never edit applied migrations; add a new one."
                    )
        known = {v for v, _, _ in files}
        unknown = sorted(set(applied) - known)
        if unknown:
            raise DatabaseError(f"database has migrations {unknown} that this version of the bot does not know; refusing to run")
        pending = [(v, n, p) for v, n, p in files if v not in applied]
        if not pending:
            return
        # Snapshot if there is anything to lose: applied migrations OR any other table (a database restored
        # from elsewhere / created by hand can hold data with an empty schema_migrations). A brand-new file
        # has only schema_migrations and needs no snapshot.
        other_tables = conn.execute(
            "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name NOT IN ('schema_migrations', 'sqlite_sequence')"
        ).fetchone()["n"]
        if (applied or other_tables) and self.path.exists() and self.path.stat().st_size > 0:
            self._snapshot_before_migration(conn)
        for version, name, path in pending:
            sql = path.read_text(encoding="utf-8")
            started = time.time()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in _split_statements(sql):
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations(version, name, checksum, applied_at) VALUES (?,?,?,?)",
                    (version, name, sha256_text(sql), time.time()),
                )
                conn.execute("COMMIT")
            except BaseException:
                self._rollback_or_reset(conn)
                raise
            ev(log, "db.migrated", version=version, name=name, seconds=round(time.time() - started, 3))

    def _snapshot_dir(self) -> Path:
        return self.path.parent / "db-snapshots"

    def _snapshot_before_migration(self, conn: sqlite3.Connection) -> None:
        dest_dir = self._snapshot_dir()
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._secure_dir(dest_dir)
        # Unique name: second resolution alone collided on rapid restarts / repeated failed migrations.
        dest = dest_dir / f"pre-migration-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.sqlite3"
        target = sqlite3.connect(dest)
        try:
            conn.backup(target)
        finally:
            target.close()
        dest.chmod(0o600)
        ev(log, "db.snapshot", path=str(dest))
        self._prune_snapshots(SNAPSHOT_KEEP)

    def _prune_snapshots(self, keep: int) -> int:
        dest_dir = self._snapshot_dir()
        if not dest_dir.is_dir():
            return 0
        snaps = sorted(dest_dir.glob("pre-migration-*.sqlite3"), key=lambda p: (p.stat().st_mtime, p.name))
        removed = 0
        for p in snaps[: max(0, len(snaps) - keep)]:
            with suppress(OSError):
                p.unlink()
                removed += 1
        return removed

    async def snapshot(self, dest: Path) -> None:
        """Consistent online copy of the live database (used by the backup engine for the bot's own DB)."""
        def fn(conn: sqlite3.Connection) -> None:
            target = sqlite3.connect(dest)
            try:
                conn.backup(target)
            finally:
                target.close()
            with suppress(OSError):
                dest.chmod(0o600)
        await self.run(fn)

    # ------------------------------------------------------------------ housekeeping / pruning
    # Unbounded-growth tables. Bootstrap's housekeeping job should call `housekeeping()` (plus the
    # notification/audit/scheduler prunes); each prune is also callable on its own. Retention defaults:
    # operations/dismissed 365d (audit horizon / re-announce horizon), job_runs 90d, http_cache 30d,
    # snapshots newest 5. Running operations/job_runs are never pruned.
    async def prune_operations(self, keep_days: int = 365, now: float | None = None) -> int:
        """Delete finished operations older than `keep_days`. Cascades to update_operations and nulls
        audit_events.operation_id (both by schema design)."""
        cutoff = (time.time() if now is None else now) - keep_days * 86400
        return await self.execute_rowcount(
            "DELETE FROM operations WHERE status != 'running' AND COALESCE(finished_at, started_at) < ?", (cutoff,))

    async def prune_dismissed_updates(self, keep_days: int = 365, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - keep_days * 86400
        return await self.execute_rowcount("DELETE FROM dismissed_updates WHERE dismissed_at < ?", (cutoff,))

    async def prune_http_cache(self, max_age_days: int = 30, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - max_age_days * 86400
        return await self.execute_rowcount("DELETE FROM http_cache WHERE fetched_at < ?", (cutoff,))

    async def prune_job_runs(self, keep_days: int = 90, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - keep_days * 86400
        return await self.execute_rowcount(
            "DELETE FROM job_runs WHERE status != 'running' AND COALESCE(finished_at, started_at) < ?", (cutoff,))

    async def prune_db_snapshots(self, keep: int = SNAPSHOT_KEEP) -> int:
        return await self._raw(lambda: self._prune_snapshots(keep))

    async def housekeeping(self, now: float | None = None) -> dict[str, int]:
        """All database-owned prunes in one call, for the scheduler housekeeping job."""
        return {
            "operations": await self.prune_operations(now=now),
            "dismissed_updates": await self.prune_dismissed_updates(now=now),
            "http_cache": await self.prune_http_cache(now=now),
            "job_runs": await self.prune_job_runs(now=now),
            "db_snapshots": await self.prune_db_snapshots(),
        }


def _split_statements(sql: str) -> list[str]:
    """Split a migration into complete statements using sqlite3's own parser (handles semicolons in literals)."""
    stmts: list[str] = []
    buf = ""
    for line in sql.splitlines(keepends=True):
        if not buf and (not line.strip() or line.lstrip().startswith("--")):
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            stmts.append(buf.strip())
            buf = ""
    if buf.strip():
        raise DatabaseError("migration ends with an incomplete statement")
    return stmts
