from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.exceptions import DatabaseCorrupt, DatabaseError
from app.infrastructure.database.db import Database
from app.infrastructure.database.locks import LockManager


async def test_schema_has_required_tables_and_pragmas(db: Database) -> None:
    rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}
    required = {"users", "roles", "permissions", "role_permissions", "services", "containers", "backup_jobs",
                "backup_artifacts", "backup_destinations", "update_checks", "update_operations", "operations",
                "notifications", "user_settings", "system_settings", "audit_events", "confirmations", "schedules", "locks"}
    assert required <= names
    assert (await db.fetchone("PRAGMA journal_mode"))["journal_mode"] == "wal"  # type: ignore[index]
    assert (await db.fetchone("PRAGMA foreign_keys"))["foreign_keys"] == 1  # type: ignore[index]


async def test_foreign_keys_are_enforced(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute("INSERT INTO users(telegram_id, role, status, created_at) VALUES (1,'nonexistent','active',0)")


async def test_migrations_idempotent_across_restarts(tmp_path: Path) -> None:
    p = tmp_path / "d.db"
    d1 = Database(p)
    await d1.start()
    await d1.execute("INSERT INTO roles(name, rank) VALUES ('x', 1)")
    await d1.close()
    d2 = Database(p)
    await d2.start()
    assert (await d2.fetchone("SELECT COUNT(*) AS n FROM schema_migrations"))["n"] == 2  # type: ignore[index]  # 0001_init + 0002_audit_fixes
    assert (await d2.fetchone("SELECT COUNT(*) AS n FROM roles"))["n"] == 1  # type: ignore[index]
    await d2.close()


async def test_modified_applied_migration_is_rejected(tmp_path: Path) -> None:
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("CREATE TABLE a(x INTEGER);\n")
    d = Database(tmp_path / "d.db", migrations_dir=mig)
    await d.start()
    await d.close()
    (mig / "0001_a.sql").write_text("CREATE TABLE a(x INTEGER, y INTEGER);\n")
    with pytest.raises(DatabaseError, match="modified after"):
        await Database(tmp_path / "d.db", migrations_dir=mig).start()


async def test_failed_migration_rolls_back_and_snapshot_taken(tmp_path: Path) -> None:
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("CREATE TABLE a(x INTEGER);\nINSERT INTO a VALUES (1);\n")
    p = tmp_path / "d.db"
    d = Database(p, migrations_dir=mig)
    await d.start()
    await d.close()
    (mig / "0002_bad.sql").write_text("CREATE TABLE b(x INTEGER);\nINSERT INTO nonexistent VALUES (1);\n")
    with pytest.raises(sqlite3.OperationalError):
        await Database(p, migrations_dir=mig).start()
    d3 = Database(p, migrations_dir=mig)
    (mig / "0002_bad.sql").unlink()
    await d3.start()
    tables = {r["name"] for r in await d3.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "b" not in tables, "failed migration must roll back completely"
    assert list((tmp_path / "db-snapshots").glob("pre-migration-*.sqlite3")), "snapshot before pending migration"
    await d3.close()


async def test_unknown_future_migration_refused(tmp_path: Path) -> None:
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("CREATE TABLE a(x INTEGER);\n")
    (mig / "0002_b.sql").write_text("CREATE TABLE b(x INTEGER);\n")
    d = Database(tmp_path / "d.db", migrations_dir=mig)
    await d.start()
    await d.close()
    (mig / "0002_b.sql").unlink()
    with pytest.raises(DatabaseError, match="does not know"):
        await Database(tmp_path / "d.db", migrations_dir=mig).start()


async def test_corrupt_database_detected_not_deleted(tmp_path: Path) -> None:
    p = tmp_path / "bad.db"
    p.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(DatabaseCorrupt, match="Do NOT delete"):
        await Database(p).start()
    assert p.exists()


async def test_tx_rolls_back_on_error(db: Database) -> None:
    def fn(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO system_settings(key,value,updated_at) VALUES ('k','v',0)")
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        await db.tx(fn)
    assert await db.fetchone("SELECT 1 FROM system_settings WHERE key='k'") is None


async def test_locked_database_busy_timeout_is_set(db: Database) -> None:
    assert (await db.fetchone("PRAGMA busy_timeout"))["timeout"] == 5000  # type: ignore[index]


async def test_snapshot_is_consistent_copy(db: Database, tmp_path: Path) -> None:
    await db.execute("INSERT INTO system_settings(key,value,updated_at) VALUES ('a','1',0)")
    dest = tmp_path / "snap.db"
    await db.snapshot(dest)
    c = sqlite3.connect(dest)
    assert c.execute("SELECT value FROM system_settings WHERE key='a'").fetchone() == ("1",)
    assert c.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    c.close()


async def test_locks_exclusive_expiring_and_released(db: Database, clock: object) -> None:
    from app.core.exceptions import Busy
    lm = LockManager(db)
    owner = await lm.acquire("backup", ttl=60)
    with pytest.raises(Busy):
        await lm.acquire("backup", ttl=60)
    assert await lm.is_locked("backup")
    await lm.release("backup", owner)
    assert not await lm.is_locked("backup")
    await lm.acquire("x", ttl=0.01)
    import asyncio
    await asyncio.sleep(0.25)   # generous margin over the 10ms TTL
    await lm.acquire("x", ttl=60)  # expired lock can be taken over (crashed holder)
    async with lm.hold("y", ttl=60):
        assert await lm.is_locked("y")
    assert not await lm.is_locked("y")
