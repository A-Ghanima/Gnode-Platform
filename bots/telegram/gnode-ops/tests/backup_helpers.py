from __future__ import annotations

import sqlite3
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.config import BackupSettings
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager
from app.infrastructure.storage.base import DeliveryChannel, DeliveryReceipt
from app.infrastructure.storage.local import LocalStorage
from app.services.audit_manager.service import AuditManager
from app.services.backup_manager.dumpers import DumpResult
from app.services.backup_manager.engine import BackupEngine
from app.services.backup_manager.models import Target, parse_targets


class Sink:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, str, str, str]] = []
        self.resolved: list[tuple[str, str]] = []

    async def emit(self, category: str, key: str, severity: str, title: str, body: str = "", group: str | None = None) -> None:
        self.emitted.append((category, key, severity, title))

    async def resolve(self, category: str, key: str, title: str, body: str = "") -> None:
        self.resolved.append((category, key))


class FakeChannel:
    def __init__(self, name: str = "telegram", fail: Exception | None = None, limit: int | None = None, fail_times: int = 10**9) -> None:
        self.name, self.fail, self.limit, self.calls, self.fail_times = name, fail, limit, 0, fail_times

    def accepts(self, size: int) -> str | None:
        return "too large" if self.limit is not None and size > self.limit else None

    async def deliver(self, path: Path, *, key: str, sha256: str, size: int, caption: str) -> DeliveryReceipt:
        self.calls += 1
        assert path.exists(), "local file must exist while delivering"
        if self.fail and self.calls <= self.fail_times:
            raise self.fail
        return DeliveryReceipt(f"fake:{key}", True)


class ScriptedDumper:
    """Writes real, verifiable content, or fails on demand."""

    def __init__(self, fail_times: int = 0, exc: Exception | None = None, delay: float = 0) -> None:
        self.fail_times, self.exc, self.delay, self.calls = fail_times, exc, delay, 0

    async def dump(self, target: Target, out: Path, timeout: float) -> DumpResult:
        import asyncio
        import gzip
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        out.write_bytes(b"partial")
        if self.exc and self.calls <= (self.fail_times or 10**9):
            raise self.exc
        with gzip.open(out, "wb") as f:
            f.write(b"-- MariaDB dump\nCREATE TABLE t (id int);\n" + b"INSERT INTO t VALUES (1);\n" * 20 + b"-- Dump completed on 2026\n")
        return DumpResult("scripted", "test")


def sql_target(tid: str = "db1", critical: bool = False, kind: str = "database") -> Target:
    return Target(id=tid, type="mariadb", kind=kind, critical=critical,
                  params={"host": "h", "port": 3306, "user": "u", "database": "d", "tls": "disabled"})


def make_sqlite(path: Path, rows: int = 50, wal: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")     # keep recent writes ONLY in the -wal file
    conn.execute("CREATE TABLE IF NOT EXISTS vault(id INTEGER PRIMARY KEY, secret TEXT)")
    conn.executemany("INSERT INTO vault(secret) VALUES (?)", [(f"item{i}",) for i in range(rows)])
    conn.commit()
    return conn


def settings(**kw: Any) -> BackupSettings:
    base: dict[str, Any] = dict(targets_file=Path("x"), min_free_bytes=0, min_interval_minutes=60, keep_last=2, keep_days=7,
                                job_timeout_seconds=60, dump_attempts=2)
    base.update(kw)
    return BackupSettings(**base)


def make_engine(db: Database, root: Path, targets: list[Target], *, dumpers: dict[str, Any] | None = None,
                channels: list[DeliveryChannel] | None = None, clock: Callable[[], float] = time.time, sink: Sink | None = None,
                required: list[str] | None = None, **settings_kw: Any) -> BackupEngine:
    storage = LocalStorage(root)
    storage.ensure()

    async def no_sleep(_: float) -> None:
        return None

    return BackupEngine(db=db, locks=LockManager(db), audit=AuditManager(db), storage=storage, settings=settings(**settings_kw),
                        targets=targets, channels=channels or [], dumpers=dumpers, events=sink or Sink(), clock=clock,
                        sleep=no_sleep, required_destinations=required or [])


def fake_binary(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


def targets_doc(**extra: Any) -> dict[str, Any]:
    return {"allowed_roots": ["/srv/data", "/vw"], "targets": [
        {"id": "nc-db", "type": "mariadb", "host": "nextcloud_database", "user_env": "NC_U", "password_env": "NC_PW", "database_env": "NC_DB"},
        {"id": "vw", "type": "sqlite", "path": "/vw/db.sqlite3"}, *extra.get("more", [])]}


__all__ = ["FakeChannel", "ScriptedDumper", "Sink", "fake_binary", "make_engine", "make_sqlite", "parse_targets", "settings",
           "sql_target", "targets_doc"]
