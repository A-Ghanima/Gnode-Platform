from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.core.exceptions import ValidationError
from app.infrastructure.database.db import Database
from app.services.migration import LegacyImporter, LegacyPaths
from tests.conftest import FakeClock

SECRET = "SuperSecretRootPw99"


@pytest.fixture
def legacy(tmp_path: Path) -> LegacyPaths:
    src = tmp_path / "legacy"
    src.mkdir()
    (src / "state.json").write_text(json.dumps({
        "restart_counts": {"devops-ui": 2},
        "first_seen": {"devops-ui": "20 Mar 2026  03:51:40", "bad name!": "x"},
        "users": {"111": {"role": "admin", "username": "@alice", "name": "Alice"},
                  "222": {"role": "blocked", "username": "", "name": "Eve"},
                  "333": {"role": "pending", "username": "bob", "name": "Bob"},
                  "444": {"role": "root", "username": "x", "name": "x"}, "abc": {"role": "admin"}},
    }))
    (src / "audit.log").write_text(
        "2026-03-20 04:00:44  uid=111    @alice       SSH: ls\n"
        f"2026-03-20 04:01:00  uid=111    @alice       SSH: echo 'root:{SECRET}' | chpasswd\n"
        "2026-03-20 04:01:00  uid=111    @alice       SSH: ls\n"
        f"2026-03-20 04:02:00  uid=111    @alice       SSH [/root/projects]: export API_PASSWORD={SECRET}\n"
        "2026-03-20 04:29:29  uid=999    @            setrole 333: pending -> admin\n"
        "garbage line\n")
    t = sqlite3.connect(src / "tracker.db")
    t.executescript("""
        CREATE TABLE operations(id INTEGER PRIMARY KEY AUTOINCREMENT, unit_id TEXT NOT NULL, name TEXT NOT NULL, from_version TEXT, to_version TEXT,
          started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL, dry_run INTEGER NOT NULL DEFAULT 0, user_id INTEGER, summary TEXT, log TEXT NOT NULL DEFAULT '');
        CREATE TABLE dismissed(group_id TEXT NOT NULL, version_key TEXT NOT NULL, dismissed_at REAL NOT NULL, PRIMARY KEY(group_id, version_key));
        CREATE TABLE notifications(key TEXT PRIMARY KEY, kind TEXT NOT NULL, group_id TEXT, version_key TEXT, sent_at REAL NOT NULL, message_id INTEGER);
        CREATE TABLE http_cache(key TEXT PRIMARY KEY, etag TEXT, body TEXT NOT NULL, fetched_at REAL NOT NULL);
        CREATE TABLE services(item_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, checked_at REAL NOT NULL);
        CREATE TABLE settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
    """)
    t.execute("INSERT INTO operations(unit_id,name,from_version,to_version,started_at,finished_at,status,dry_run,user_id,summary,log) VALUES "
              "('grafana','Grafana','1','2',100,110,'success',0,111,'ok',?)", ("pulling... token=abcdefghijklmnop1234",))
    t.execute("INSERT INTO operations(unit_id,name,started_at,status,dry_run,user_id,summary) VALUES ('mariadb','MariaDB',200,'unhealthy',0,111,'did not become healthy')")
    t.execute("INSERT INTO operations(unit_id,name,started_at,status,dry_run) VALUES ('x','X',300,'weird',0)")
    t.execute("INSERT INTO dismissed VALUES ('mariadb','34bcdaa6',150)")
    t.execute("INSERT INTO notifications VALUES ('upd:crowdsec:f1bf', 'update', 'crowdsec', 'f1bf', 90, 5)")
    t.execute("INSERT INTO http_cache VALUES ('k', NULL, 'body', 1)")
    t.execute("INSERT INTO services VALUES ('a','a','UP_TO_DATE','{}',1)")
    t.commit()
    t.close()
    return LegacyPaths(src / "tracker.db", src / "state.json", src / "audit.log")


def imp(db: Database, clock: FakeClock) -> LegacyImporter:
    return LegacyImporter(db, ZoneInfo("Africa/Cairo"), clock)


async def seed_roles(db: Database) -> None:
    from app.services.audit_manager.service import AuditManager
    from app.services.user_manager.service import UserManager
    await UserManager(db, AuditManager(db), [1]).sync_roles()


async def count(db: Database, table: str) -> int:
    return int((await db.fetchone(f"SELECT COUNT(*) AS n FROM {table}"))["n"])  # type: ignore[index]


async def test_dry_run_writes_nothing_and_reports_counts(db: Database, clock: FakeClock, legacy: LegacyPaths) -> None:
    await seed_roles(db)
    rep = await imp(db, clock).run(legacy, apply=False)
    assert not rep.applied and rep.backup_dir is None
    for table in ("users", "containers", "audit_events", "operations", "dismissed_updates", "notifications"):
        assert await count(db, table) == 0, table
    assert rep.counts["users"]["would_import"] == 3 and rep.counts["users"]["skipped_invalid"] == 2
    assert rep.counts["update_operations"]["would_import"] == 2 and rep.counts["update_operations"]["skipped_unknown_status"] == 1
    assert rep.counts["audit"]["ssh_lines_not_imported"] == 4 and rep.counts["audit"]["would_import"] == 1


async def test_apply_imports_and_is_idempotent(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    first = await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    assert first.applied and first.counts["users"]["imported"] == 3
    snapshot = {t: await count(db, t) for t in ("users", "containers", "audit_events", "operations", "update_operations", "dismissed_updates", "notifications")}
    assert snapshot == {"users": 3, "containers": 1, "audit_events": 1, "operations": 2, "update_operations": 2, "dismissed_updates": 1, "notifications": 1}
    second = await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk2")
    assert second.counts["users"].get("imported", 0) == 0 and second.counts["audit"].get("imported", 0) == 0
    assert {t: await count(db, t) for t in snapshot} == snapshot


async def test_roles_map_safely(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    rows = {r["telegram_id"]: (r["role"], r["status"]) for r in await db.fetchall("SELECT * FROM users")}
    assert rows == {111: ("admin", "active"), 222: ("read_only", "blocked"), 333: ("read_only", "pending")}


async def test_existing_users_are_never_downgraded(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    await db.execute("INSERT INTO users(telegram_id, role, status, is_bootstrap, created_at) VALUES (111,'super_admin','active',1,1)")
    await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    assert (await db.fetchone("SELECT role FROM users WHERE telegram_id=111"))["role"] == "super_admin"   # type: ignore[index]


async def test_ssh_history_is_not_imported_in_either_legacy_format(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    everything = json.dumps([await db.fetchall(f"SELECT * FROM {t}") for t in ("audit_events", "operations", "notifications", "users")], default=str)
    assert SECRET not in everything and "chpasswd" not in everything and "abcdefghijklmnop1234" not in everything
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM audit_events WHERE event_type LIKE '%ssh%' OR details LIKE '%SSH%'"))["n"] == 0   # type: ignore[index]
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM audit_events WHERE event_type='legacy.setrole'"))["n"] == 1   # type: ignore[index]


async def test_unhealthy_is_kept_visible_and_timestamps_use_the_configured_zone(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    op = await db.fetchone("SELECT status, summary FROM operations WHERE target='mariadb'")
    assert op and op["status"] == "failed" and op["summary"].startswith("[legacy status: unhealthy]")
    first = await db.fetchone("SELECT ts FROM audit_events ORDER BY ts LIMIT 1")
    expected = datetime(2026, 3, 20, 2, 29, 29, tzinfo=UTC).timestamp()      # 04:29:29 Africa/Cairo = UTC+2 on that date
    assert first and first["ts"] == expected


async def test_sources_are_backed_up_and_left_untouched(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    await seed_roles(db)
    before = {p: p.read_bytes() for p in (legacy.dashboard_state, legacy.dashboard_audit) if p}
    rep = await imp(db, clock).run(legacy, apply=True, backup_root=tmp_path / "bk")
    assert rep.backup_dir
    bk = Path(rep.backup_dir)
    assert {p.name for p in bk.iterdir()} == {"tracker.db", "state.json", "audit.log"}
    assert oct(bk.stat().st_mode & 0o777) == "0o700" and all(oct(p.stat().st_mode & 0o777) == "0o600" for p in bk.iterdir())
    assert all(p.read_bytes() == data for p, data in before.items())
    assert sqlite3.connect(bk / "tracker.db").execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 3


async def test_apply_without_backup_root_and_missing_source_are_refused(db: Database, clock: FakeClock, legacy: LegacyPaths, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="backup_root"):
        await imp(db, clock).run(legacy, apply=True)
    with pytest.raises(ValidationError, match="does not exist"):
        await imp(db, clock).run(LegacyPaths(tracker_db=tmp_path / "nope.db"), apply=False)


async def test_caches_are_reported_not_imported(db: Database, clock: FakeClock, legacy: LegacyPaths) -> None:
    rep = await imp(db, clock).run(legacy, apply=False)
    assert rep.counts["not_imported_regenerated_by_first_scan"]["http_cache"] == 1
